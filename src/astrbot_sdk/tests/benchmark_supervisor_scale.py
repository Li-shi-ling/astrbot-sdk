from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import psutil

from astrbot_sdk.api.basic.conversation_mgr import BaseConversationManager
from astrbot_sdk.api.event import AstrMessageEvent
from astrbot_sdk.api.event.astrbot_message import AstrBotMessage, MessageMember
from astrbot_sdk.api.event.message_type import MessageType
from astrbot_sdk.api.platform.platform_metadata import PlatformMetadata
from astrbot_sdk.api.star.context import Context
from astrbot_sdk.runtime.galaxy import Galaxy


DEPENDENCY_CATALOG: list[dict[str, Any]] = [
    {"dist": "click", "versions": ["8.1.7", "8.1.8"]},
    {"dist": "packaging", "versions": ["23.2", "24.1"]},
    {"dist": "rich", "versions": ["13.7.1", "13.8.1"]},
    {"dist": "urllib3", "versions": ["2.2.1", "2.2.2"]},
    {"dist": "pydantic", "versions": ["2.7.1", "2.8.2"]},
    {"dist": "msgpack", "versions": ["1.0.8", "1.1.0"]},
    {"dist": "blinker", "versions": ["1.7.0", "1.8.2"]},
    {"dist": "idna", "versions": ["3.6", "3.7"]},
    {"dist": "sniffio", "versions": ["1.3.0", "1.3.1"]},
    {"dist": "attrs", "versions": ["23.2.0", "24.2.0"]},
    {"dist": "typing-extensions", "versions": ["4.11.0", "4.12.2"]},
    {"dist": "python-dotenv", "versions": ["1.0.0", "1.0.1"]},
]


@dataclass(slots=True)
class PluginBenchmarkSpec:
    index: int
    plugin_name: str
    command_name: str
    python_version: str
    requirements: list[str]


@dataclass(slots=True)
class DispatchMeasurement:
    command_name: str
    latency_ms: float
    event_count: int
    matched_handlers: list[str]
    items: list[dict[str, Any]]


class ConversationManager(BaseConversationManager):
    async def new_conversation(
        self,
        unified_msg_origin: str,
        platform_id: str | None = None,
        content: list[dict] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
    ) -> str:
        return f"bench-{unified_msg_origin}"


class BenchmarkContext(Context):
    def __init__(self) -> None:
        super().__init__()
        self.conversation_manager = ConversationManager()
        self._register_component(self.conversation_manager)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate many isolated plugins and benchmark supervisor startup/resource usage."
    )
    parser.add_argument("--plugin-count", type=int, default=30)
    parser.add_argument(
        "--plugins-dir",
        type=Path,
        default=None,
        help="Directory where generated plugins will be written. Defaults to a temp dir.",
    )
    parser.add_argument(
        "--dependency-mode",
        choices=["catalog", "empty"],
        default="catalog",
        help="Whether to generate varied dependency requirements or empty requirements.",
    )
    parser.add_argument(
        "--packages-per-plugin",
        type=int,
        default=3,
        help="How many requirement lines to generate per plugin in catalog mode.",
    )
    parser.add_argument(
        "--python-versions",
        type=str,
        default="auto",
        help="Comma-separated Python major.minor versions, or 'auto' to detect local interpreters.",
    )
    parser.add_argument(
        "--dispatch-count",
        type=int,
        default=10,
        help="How many generated commands to dispatch after startup.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the benchmark report JSON.",
    )
    parser.add_argument(
        "--keep-plugins-dir",
        action="store_true",
        help="Keep the generated plugins directory instead of deleting temp output.",
    )
    parser.add_argument(
        "--shutdown-mode",
        choices=["terminate", "graceful"],
        default="terminate",
        help="How to stop the benchmarked supervisor after measurement.",
    )
    return parser.parse_args()


def discover_local_python_versions(repo_root: Path) -> list[str]:
    env = os.environ.copy()
    env["UV_CACHE_DIR"] = str(repo_root / ".uv-cache")
    process = subprocess.run(
        ["uv", "python", "list"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if process.returncode != 0:
        raise RuntimeError(f"Failed to inspect local Python versions: {process.stderr}")

    versions: list[str] = []
    pattern = re.compile(r"cpython-(\d+\.\d+)\.\d+")
    for line in process.stdout.splitlines():
        if "<download available>" in line:
            continue
        match = pattern.search(line)
        if not match:
            continue
        version = match.group(1)
        if version not in versions:
            versions.append(version)

    preferred = [
        version for version in versions if version in {"3.10", "3.11", "3.12", "3.13"}
    ]
    return preferred or versions


def build_plugin_specs(
    plugin_count: int,
    python_versions: list[str],
    dependency_mode: str,
    packages_per_plugin: int,
) -> list[PluginBenchmarkSpec]:
    specs: list[PluginBenchmarkSpec] = []
    if not python_versions:
        raise ValueError("No local Python versions available for benchmarking")

    for index in range(plugin_count):
        plugin_name = f"astrbot_bench_plugin_{index:03d}"
        command_name = f"bench_{index:03d}"
        python_version = python_versions[index % len(python_versions)]
        requirements: list[str] = []

        if dependency_mode == "catalog":
            selected_requirements: list[str] = []
            for offset in range(packages_per_plugin):
                catalog_entry = DEPENDENCY_CATALOG[
                    (index + offset * 5) % len(DEPENDENCY_CATALOG)
                ]
                version = catalog_entry["versions"][
                    (index + offset) % len(catalog_entry["versions"])
                ]
                selected_requirements.append(f"{catalog_entry['dist']}=={version}")
            requirements = selected_requirements

        specs.append(
            PluginBenchmarkSpec(
                index=index,
                plugin_name=plugin_name,
                command_name=command_name,
                python_version=python_version,
                requirements=requirements,
            )
        )

    return specs


def write_plugin(plugin_root: Path, spec: PluginBenchmarkSpec) -> None:
    plugin_dir = plugin_root / spec.plugin_name
    commands_dir = plugin_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    (commands_dir / "__init__.py").write_text("", encoding="utf-8")

    manifest = {
        "_schema_version": 2,
        "name": spec.plugin_name,
        "display_name": spec.plugin_name,
        "desc": f"Benchmark plugin {spec.index}",
        "author": "codex",
        "version": "0.1.0",
        "runtime": {"python": spec.python_version},
        "components": [
            {
                "class": f"commands.plugin_{spec.index:03d}:BenchmarkCommand{spec.index:03d}",
                "type": "command",
                "name": spec.command_name,
                "description": f"Benchmark command {spec.command_name}",
            }
        ],
    }
    (plugin_dir / "plugin.yaml").write_text(
        json.dumps(manifest, ensure_ascii=True, indent=2),
        encoding="utf-8",
    )
    (plugin_dir / "requirements.txt").write_text(
        "\n".join(spec.requirements) + ("\n" if spec.requirements else ""),
        encoding="utf-8",
    )

    dependency_names = [req.split("==", 1)[0] for req in spec.requirements]
    dependency_names_json = json.dumps(dependency_names, ensure_ascii=True)
    command_module = f"""
import importlib.metadata
import json
import sys

from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class BenchmarkCommand{spec.index:03d}(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("{spec.command_name}")
    async def handle(self, event: AstrMessageEvent):
        conversation_id = await self.context.conversation_manager.new_conversation("{spec.command_name}")
        dependency_versions = {{}}
        for dist_name in {dependency_names_json}:
            try:
                dependency_versions[dist_name] = importlib.metadata.version(dist_name)
            except importlib.metadata.PackageNotFoundError:
                dependency_versions[dist_name] = "missing"

        payload = {{
            "plugin_name": "{spec.plugin_name}",
            "command_name": "{spec.command_name}",
            "python_version": sys.version.split()[0],
            "conversation_id": conversation_id,
            "dependency_versions": dependency_versions,
        }}
        yield event.plain_result(json.dumps(payload, ensure_ascii=True))
""".strip()
    (commands_dir / f"plugin_{spec.index:03d}.py").write_text(
        command_module + "\n",
        encoding="utf-8",
    )


def make_event(command_name: str) -> AstrMessageEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "astrbot_bench"
    message.session_id = "bench-session"
    message.message_id = f"msg-{command_name}"
    message.message_str = command_name
    message.sender = MessageMember(user_id="bench-user", nickname="Bench User")
    message.group = None
    message.message = []
    message.raw_message = {}
    return AstrMessageEvent(
        message_str=command_name,
        message_obj=message,
        platform_meta=PlatformMetadata(
            name="fake",
            description="Fake Platform",
            id="fake_1",
        ),
        session_id="bench-session",
        is_at_or_wake_command=True,
    )


def collect_process_tree_metrics(root_pid: int) -> dict[str, Any]:
    root_process = psutil.Process(root_pid)
    processes = [root_process] + root_process.children(recursive=True)
    process_entries: list[dict[str, Any]] = []
    total_rss = 0

    for process in processes:
        try:
            memory_info = process.memory_info()
            rss = memory_info.rss
            total_rss += rss
            process_entries.append(
                {
                    "pid": process.pid,
                    "name": process.name(),
                    "rss_mb": round(rss / 1024 / 1024, 2),
                    "cmdline": process.cmdline(),
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    return {
        "process_count": len(process_entries),
        "total_rss_mb": round(total_rss / 1024 / 1024, 2),
        "processes": process_entries,
    }


def summarize_loaded_plugins(
    metadata: dict[str, Any],
) -> tuple[list[str], dict[str, list[str]]]:
    loaded_plugins: list[str] = []
    handlers_by_plugin: dict[str, list[str]] = {}
    for _, plugin_meta in metadata.items():
        plugin_name = plugin_meta.name or "unknown"
        loaded_plugins.append(plugin_name)
        handlers_by_plugin[plugin_name] = list(plugin_meta.star_handler_full_names)
    return loaded_plugins, handlers_by_plugin


async def run_benchmark(
    repo_root: Path,
    plugins_dir: Path,
    specs: list[PluginBenchmarkSpec],
    dispatch_count: int,
    shutdown_mode: str,
) -> dict[str, Any]:
    galaxy = Galaxy()
    context = BenchmarkContext()

    connect_started_at = time.perf_counter()
    star = await asyncio.wait_for(
        galaxy.connect_to_stdio_star(
            context=context,
            star_name="bench-supervisor",
            config={
                "plugins_dir": str(plugins_dir),
                "python_executable": shutil.which("python") or "python",
            },
        ),
        timeout=30.0,
    )
    connected_at = time.perf_counter()
    metadata = await asyncio.wait_for(star.handshake(), timeout=120.0)
    handshaken_at = time.perf_counter()

    client_process = getattr(star._client, "_process", None)
    supervisor_pid = client_process.pid if client_process else None
    startup_metrics = (
        collect_process_tree_metrics(supervisor_pid) if supervisor_pid else {}
    )

    loaded_plugins, handlers_by_plugin = summarize_loaded_plugins(metadata)
    generated_plugin_names = [spec.plugin_name for spec in specs]
    failed_plugins = sorted(set(generated_plugin_names) - set(loaded_plugins))

    dispatch_measurements: list[DispatchMeasurement] = []
    for spec in specs[:dispatch_count]:
        dispatch_started_at = time.perf_counter()
        items: list[dict[str, Any]] = []
        matched_handlers: list[str] = []
        async for item in star.dispatch_event(make_event(spec.command_name)):
            items.append(item)
            if item.get("phase") == "end":
                matched_handlers.append(item["handler_full_name"])
        dispatch_measurements.append(
            DispatchMeasurement(
                command_name=spec.command_name,
                latency_ms=round((time.perf_counter() - dispatch_started_at) * 1000, 2),
                event_count=len(items),
                matched_handlers=matched_handlers,
                items=items,
            )
        )

    post_dispatch_metrics = (
        collect_process_tree_metrics(supervisor_pid) if supervisor_pid else {}
    )
    stop_error: str | None = None
    try:
        if shutdown_mode == "terminate" and client_process is not None:
            client_process.terminate()
            await asyncio.to_thread(client_process.wait, 5.0)
        await asyncio.wait_for(star.stop(), timeout=15.0)
    except Exception as exc:
        stop_error = str(exc)

    return {
        "generated_plugin_count": len(specs),
        "loaded_plugin_count": len(loaded_plugins),
        "loaded_plugins": loaded_plugins,
        "failed_plugins": failed_plugins,
        "handlers_by_plugin": handlers_by_plugin,
        "connect_duration_ms": round((connected_at - connect_started_at) * 1000, 2),
        "handshake_duration_ms": round((handshaken_at - connected_at) * 1000, 2),
        "startup_total_duration_ms": round(
            (handshaken_at - connect_started_at) * 1000, 2
        ),
        "startup_metrics": startup_metrics,
        "post_dispatch_metrics": post_dispatch_metrics,
        "dispatch_measurements": [asdict(item) for item in dispatch_measurements],
        "stop_error": stop_error,
    }


def main() -> None:
    args = parse_args()
    repo_root = Path(__file__).resolve().parents[3]

    if args.python_versions == "auto":
        python_versions = discover_local_python_versions(repo_root)
    else:
        python_versions = [
            value.strip() for value in args.python_versions.split(",") if value.strip()
        ]

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    plugins_dir = args.plugins_dir
    if plugins_dir is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="astrbot-bench-plugins-")
        plugins_dir = Path(temp_dir.name)
    else:
        plugins_dir.mkdir(parents=True, exist_ok=True)

    specs = build_plugin_specs(
        plugin_count=args.plugin_count,
        python_versions=python_versions,
        dependency_mode=args.dependency_mode,
        packages_per_plugin=args.packages_per_plugin,
    )

    for spec in specs:
        write_plugin(plugins_dir, spec)

    try:
        report = asyncio.run(
            run_benchmark(
                repo_root=repo_root,
                plugins_dir=plugins_dir,
                specs=specs,
                dispatch_count=min(args.dispatch_count, len(specs)),
                shutdown_mode=args.shutdown_mode,
            )
        )
    finally:
        if temp_dir is not None and not args.keep_plugins_dir:
            temp_dir.cleanup()

    report["plugins_dir"] = str(plugins_dir)
    report["python_versions"] = python_versions
    report["dependency_mode"] = args.dependency_mode
    report["packages_per_plugin"] = args.packages_per_plugin
    report["generated_specs"] = [asdict(spec) for spec in specs]
    report["psutil_version"] = importlib.metadata.version("psutil")

    if args.output_json is not None:
        args.output_json.write_text(
            json.dumps(report, ensure_ascii=True, indent=2),
            encoding="utf-8",
        )

    print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
