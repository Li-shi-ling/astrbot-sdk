from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from .api.context import Context
from .rpc.server.base import JSONRPCServer
from .star_runner import StarRunner
from .stars.star_manager import StarManager

TARGET_PLUGIN_PYTHON = "3.13"
STATE_FILE_NAME = ".astrbot-plugin-env-state.json"
PACKAGE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9*_.!+-]+$")


def _venv_python_path(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _normalize_package_name(package_name: str) -> str:
    return re.sub(r"[-_.]+", "-", package_name).lower()


@dataclass(slots=True)
class RequirementSpec:
    package_name: str
    normalized_name: str
    version: str | None
    raw_line: str

    @property
    def locked_requirement(self) -> str:
        if self.version:
            return f"{self.package_name}=={self.version}"
        return self.package_name


@dataclass(slots=True)
class PluginSpec:
    name: str
    plugin_dir: Path
    manifest_path: Path
    requirements_path: Path
    dependency_priority: int = 0
    manifest_data: dict[str, Any] = field(default_factory=dict)
    requirements: list[RequirementSpec] = field(default_factory=list)


@dataclass(slots=True)
class PluginDiscoveryResult:
    plugins: list[PluginSpec]
    skipped_plugins: dict[str, str]


@dataclass(slots=True)
class PluginResolutionResult:
    accepted_plugins: list[PluginSpec]
    skipped_plugins: dict[str, str]
    selected_requirements: list[str]
    fingerprint: str
    sdk_fingerprint: str
    target_python: str = TARGET_PLUGIN_PYTHON


class SharedEnvironmentReexec(RuntimeError):
    """Raised internally during tests when re-exec is intercepted."""


def parse_requirements(
    requirements_path: Path,
) -> tuple[list[RequirementSpec], str | None]:
    requirements: list[RequirementSpec] = []
    seen_requirements: dict[str, RequirementSpec] = {}

    try:
        content = requirements_path.read_text(encoding="utf-8")
    except OSError as exc:
        return [], str(exc)

    for line_number, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue

        if "==" in line:
            package_name, version = line.split("==", 1)
            package_name = package_name.strip()
            version = version.strip()
            if not package_name or not version:
                return [], (
                    f"invalid requirement at line {line_number}: {raw_line!r}; "
                    "only bare package names or pkg==version are supported"
                )
            if not PACKAGE_NAME_PATTERN.fullmatch(package_name):
                return [], (
                    f"invalid package name at line {line_number}: {package_name!r}"
                )
            if not VERSION_PATTERN.fullmatch(version):
                return [], (f"invalid exact version at line {line_number}: {version!r}")
            spec = RequirementSpec(
                package_name=package_name,
                normalized_name=_normalize_package_name(package_name),
                version=version,
                raw_line=line,
            )
        else:
            if not PACKAGE_NAME_PATTERN.fullmatch(line):
                return [], (
                    f"invalid requirement at line {line_number}: {raw_line!r}; "
                    "only bare package names or pkg==version are supported"
                )
            spec = RequirementSpec(
                package_name=line,
                normalized_name=_normalize_package_name(line),
                version=None,
                raw_line=line,
            )

        existing = seen_requirements.get(spec.normalized_name)
        if existing is None:
            seen_requirements[spec.normalized_name] = spec
            requirements.append(spec)
            continue

        if existing.version == spec.version:
            continue

        return [], (
            f"conflicting requirements inside {requirements_path.name}: "
            f"{existing.raw_line!r} vs {spec.raw_line!r}"
        )

    return requirements, None


def discover_plugins(plugins_dir: Path) -> PluginDiscoveryResult:
    plugins_root = plugins_dir.resolve()
    skipped_plugins: dict[str, str] = {}
    discovered: list[PluginSpec] = []

    if not plugins_root.exists():
        logger.warning(f"Plugins directory does not exist: {plugins_root}")
        return PluginDiscoveryResult(plugins=[], skipped_plugins=skipped_plugins)
    if not plugins_root.is_dir():
        logger.warning(f"Plugins path is not a directory: {plugins_root}")
        return PluginDiscoveryResult(plugins=[], skipped_plugins=skipped_plugins)

    seen_names: set[str] = set()

    for entry in sorted(plugins_root.iterdir()):
        if not entry.is_dir():
            continue
        if entry.name.startswith("."):
            logger.debug(f"Ignoring hidden directory in plugins root: {entry}")
            continue

        manifest_path = entry / "plugin.yaml"
        requirements_path = entry / "requirements.txt"
        if not manifest_path.exists():
            logger.warning(f"Skipping {entry}: missing plugin.yaml")
            continue
        if not requirements_path.exists():
            logger.warning(f"Skipping {entry}: missing requirements.txt")
            continue

        try:
            manifest_data = (
                yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            )
        except Exception as exc:
            skipped_plugins[entry.name] = f"failed to read plugin.yaml: {exc}"
            logger.error(f"Failed to read plugin manifest {manifest_path}: {exc}")
            continue

        plugin_name = manifest_data.get("name")
        components = manifest_data.get("components")
        dependency_priority = manifest_data.get("dependency_priority", 0)

        if not isinstance(plugin_name, str) or not plugin_name:
            skipped_plugins[entry.name] = "plugin name is required"
            logger.warning(f"Skipping {entry}: plugin name is required")
            continue
        if plugin_name in seen_names:
            skipped_plugins[plugin_name] = "duplicate plugin name"
            logger.warning(f"Skipping {entry}: duplicate plugin name {plugin_name}")
            continue
        if not isinstance(components, list) or not components:
            skipped_plugins[plugin_name] = "components must be a non-empty list"
            logger.warning(f"Skipping {entry}: components must be a non-empty list")
            continue
        if not isinstance(dependency_priority, int):
            skipped_plugins[plugin_name] = "dependency_priority must be an integer"
            logger.warning(f"Skipping {entry}: dependency_priority must be an integer")
            continue

        requirements, error = parse_requirements(requirements_path)
        if error:
            skipped_plugins[plugin_name] = error
            logger.warning(f"Skipping {entry}: {error}")
            continue

        seen_names.add(plugin_name)
        discovered.append(
            PluginSpec(
                name=plugin_name,
                plugin_dir=entry.resolve(),
                manifest_path=manifest_path.resolve(),
                requirements_path=requirements_path.resolve(),
                dependency_priority=dependency_priority,
                manifest_data=manifest_data,
                requirements=requirements,
            )
        )

    return PluginDiscoveryResult(
        plugins=discovered,
        skipped_plugins=skipped_plugins,
    )


def _format_conflict_reason(
    normalized_name: str,
    plugin_names: list[str],
    versions: list[str],
    priority: int,
) -> str:
    version_text = ", ".join(sorted(set(versions)))
    plugin_text = ", ".join(sorted(plugin_names))
    return (
        f"dependency conflict on {normalized_name}: same priority {priority} requires "
        f"multiple versions ({version_text}) across [{plugin_text}]"
    )


def _format_rejected_reason(
    normalized_name: str,
    chosen_version: str,
    chosen_priority: int,
    plugin_name: str,
    rejected_version: str,
) -> str:
    return (
        f"dependency conflict on {normalized_name}: {plugin_name} requires "
        f"{normalized_name}=={rejected_version}, but priority {chosen_priority} "
        f"selected {normalized_name}=={chosen_version}"
    )


def resolve_plugin_requirements(
    discovery: PluginDiscoveryResult,
    repo_root: Path,
    *,
    target_python: str = TARGET_PLUGIN_PYTHON,
) -> PluginResolutionResult:
    active_plugins: dict[str, PluginSpec] = {
        plugin.name: plugin for plugin in discovery.plugins
    }
    skipped_plugins = dict(discovery.skipped_plugins)

    while True:
        rejected_plugins: dict[str, list[str]] = {}
        requirements_by_package: dict[
            str, list[tuple[PluginSpec, RequirementSpec]]
        ] = {}

        for plugin in active_plugins.values():
            for requirement in plugin.requirements:
                requirements_by_package.setdefault(
                    requirement.normalized_name, []
                ).append((plugin, requirement))

        for normalized_name, package_requirements in requirements_by_package.items():
            exact_claims = [
                (plugin, requirement)
                for plugin, requirement in package_requirements
                if requirement.version is not None
            ]
            if not exact_claims:
                continue

            priorities = sorted(
                {plugin.dependency_priority for plugin, _ in exact_claims},
                reverse=True,
            )

            for priority in priorities:
                claims_at_priority = [
                    (plugin, requirement)
                    for plugin, requirement in exact_claims
                    if plugin.dependency_priority == priority
                ]
                versions_at_priority = {
                    requirement.version for _, requirement in claims_at_priority
                }
                assert None not in versions_at_priority

                if len(versions_at_priority) == 1:
                    chosen_version = next(iter(versions_at_priority))
                    for plugin, requirement in exact_claims:
                        if requirement.version == chosen_version:
                            continue
                        rejected_plugins.setdefault(plugin.name, []).append(
                            _format_rejected_reason(
                                normalized_name,
                                chosen_version,
                                priority,
                                plugin.name,
                                requirement.version or "",
                            )
                        )
                    break

                conflicting_plugins = [plugin.name for plugin, _ in claims_at_priority]
                conflicting_versions = [
                    requirement.version or "" for _, requirement in claims_at_priority
                ]
                reason = _format_conflict_reason(
                    normalized_name,
                    conflicting_plugins,
                    conflicting_versions,
                    priority,
                )
                for plugin_name in conflicting_plugins:
                    rejected_plugins.setdefault(plugin_name, []).append(reason)
                break

        if not rejected_plugins:
            break

        for plugin_name, reasons in rejected_plugins.items():
            plugin = active_plugins.pop(plugin_name, None)
            if plugin is None:
                continue
            skipped_plugins[plugin_name] = "; ".join(sorted(set(reasons)))

    selected_requirements_map: dict[str, RequirementSpec] = {}
    for plugin in sorted(
        active_plugins.values(),
        key=lambda item: (-item.dependency_priority, item.name),
    ):
        for requirement in plugin.requirements:
            existing = selected_requirements_map.get(requirement.normalized_name)
            if existing is None:
                selected_requirements_map[requirement.normalized_name] = requirement
                continue
            if existing.version is None and requirement.version is not None:
                selected_requirements_map[requirement.normalized_name] = requirement

    selected_requirements = [
        selected_requirements_map[package_name].locked_requirement
        for package_name in sorted(selected_requirements_map)
    ]
    accepted_plugins = sorted(active_plugins.values(), key=lambda plugin: plugin.name)
    sdk_fingerprint = hashlib.sha256(
        (repo_root / "pyproject.toml").read_bytes()
    ).hexdigest()
    fingerprint_source = {
        "target_python": target_python,
        "sdk_fingerprint": sdk_fingerprint,
        "accepted_plugins": [
            {
                "name": plugin.name,
                "dependency_priority": plugin.dependency_priority,
                "requirements": [
                    requirement.locked_requirement
                    for requirement in plugin.requirements
                ],
            }
            for plugin in accepted_plugins
        ],
        "skipped_plugins": skipped_plugins,
        "selected_requirements": selected_requirements,
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_source, ensure_ascii=True, sort_keys=True).encode(
            "utf-8"
        )
    ).hexdigest()
    return PluginResolutionResult(
        accepted_plugins=accepted_plugins,
        skipped_plugins=skipped_plugins,
        selected_requirements=selected_requirements,
        fingerprint=fingerprint,
        sdk_fingerprint=sdk_fingerprint,
        target_python=target_python,
    )


def _state_file_path(plugins_dir: Path) -> Path:
    return plugins_dir.resolve() / STATE_FILE_NAME


def load_plugin_env_state(state_path: Path) -> dict[str, Any] | None:
    if not state_path.exists():
        return None

    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(f"Failed to read plugin env state {state_path}: {exc}")
        return None

    if not isinstance(data, dict):
        return None
    return data


def write_plugin_env_state(
    state_path: Path,
    resolution: PluginResolutionResult,
    *,
    loaded_plugins: list[str] | None = None,
    skipped_plugins: dict[str, str] | None = None,
) -> None:
    payload = {
        "python_version": resolution.target_python,
        "fingerprint": resolution.fingerprint,
        "sdk_fingerprint": resolution.sdk_fingerprint,
        "selected_requirements": resolution.selected_requirements,
        "accepted_plugins": [plugin.name for plugin in resolution.accepted_plugins],
        "loaded_plugins": sorted(loaded_plugins or []),
        "skipped_plugins": skipped_plugins or resolution.skipped_plugins,
    }
    state_path.write_text(
        json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True),
        encoding="utf-8",
    )


class SharedPluginEnvironmentBootstrapper:
    def __init__(
        self,
        repo_root: Path,
        *,
        uv_binary: str | None = None,
        target_python: str = TARGET_PLUGIN_PYTHON,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.uv_binary = uv_binary or shutil.which("uv")
        self.target_python = target_python
        self.cache_dir = self.repo_root / ".uv-cache"

    def prepare(
        self,
        plugins_dir: Path,
        *,
        plugin_env_initialized: bool,
        verbose: bool = False,
    ) -> PluginResolutionResult:
        plugins_root = plugins_dir.resolve()
        discovery = discover_plugins(plugins_root)
        resolution = resolve_plugin_requirements(
            discovery, self.repo_root, target_python=self.target_python
        )
        state_path = _state_file_path(plugins_root)
        shared_venv_dir = plugins_root / ".venv"
        shared_python = _venv_python_path(shared_venv_dir)
        state = load_plugin_env_state(state_path)

        needs_rebuild = (
            not shared_python.exists()
            or not self._shared_env_matches_target_python(shared_venv_dir)
            or state is None
            or state.get("fingerprint") != resolution.fingerprint
        )

        current_executable = Path(sys.executable).resolve()
        shared_python_resolved = (
            shared_python.resolve() if shared_python.exists() else None
        )
        running_inside_shared_env = (
            shared_python_resolved is not None
            and current_executable == shared_python_resolved
        )

        if needs_rebuild:
            if running_inside_shared_env:
                raise RuntimeError(
                    "The shared plugin environment is stale and cannot rebuild itself "
                    "while running inside plugins/.venv. Restart astr run from the core "
                    "environment."
                )
            self._rebuild_environment(shared_venv_dir, resolution.selected_requirements)
            write_plugin_env_state(state_path, resolution)

        elif state is None:
            write_plugin_env_state(state_path, resolution)

        if not plugin_env_initialized or not running_inside_shared_env:
            self._reexec_into_shared_env(
                shared_python,
                plugins_root,
                verbose=verbose,
            )

        return resolution

    def _shared_env_matches_target_python(self, shared_venv_dir: Path) -> bool:
        pyvenv_cfg = shared_venv_dir / "pyvenv.cfg"
        if not pyvenv_cfg.exists():
            return False

        try:
            content = pyvenv_cfg.read_text(encoding="utf-8")
        except OSError:
            return False

        match = re.search(
            r"^(?:version|version_info)\s*=\s*(\d+\.\d+)(?:\.\d+)?",
            content,
            re.IGNORECASE | re.MULTILINE,
        )
        if match is None:
            return False
        return match.group(1) == self.target_python

    def _rebuild_environment(
        self,
        shared_venv_dir: Path,
        selected_requirements: list[str],
    ) -> None:
        if not self.uv_binary:
            raise RuntimeError("uv executable not found")

        if shared_venv_dir.exists():
            shutil.rmtree(shared_venv_dir)

        shared_venv_dir.parent.mkdir(parents=True, exist_ok=True)
        self._run_command(
            [
                self.uv_binary,
                "venv",
                "--python",
                self.target_python,
                "--no-python-downloads",
                "--no-managed-python",
                str(shared_venv_dir),
            ],
            cwd=self.repo_root,
            command_name="create shared plugin environment",
        )

        shared_python = _venv_python_path(shared_venv_dir)
        self._run_command(
            [
                self.uv_binary,
                "pip",
                "install",
                "--python",
                str(shared_python),
                "-e",
                str(self.repo_root),
            ],
            cwd=self.repo_root,
            command_name="install astrbot_sdk into shared plugin environment",
        )

        if not selected_requirements:
            return

        requirements_file = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".txt",
                delete=False,
            ) as file:
                file.write("\n".join(selected_requirements) + "\n")
                requirements_file = Path(file.name)

            self._run_command(
                [
                    self.uv_binary,
                    "pip",
                    "install",
                    "--python",
                    str(shared_python),
                    "-r",
                    str(requirements_file),
                ],
                cwd=self.repo_root,
                command_name="install shared plugin requirements",
            )
        finally:
            if requirements_file is not None and requirements_file.exists():
                requirements_file.unlink()

    def _run_command(
        self,
        command: list[str],
        *,
        cwd: Path,
        command_name: str,
    ) -> None:
        logger.info(f"{command_name}: {' '.join(command)}")
        process = subprocess.run(
            command,
            cwd=str(cwd),
            env={
                **os.environ,
                "UV_CACHE_DIR": str(self.cache_dir),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        if process.stdout.strip():
            logger.debug(process.stdout.strip())
        if process.stderr.strip():
            logger.debug(process.stderr.strip())

        if process.returncode != 0:
            raise RuntimeError(
                f"{command_name} failed with exit code {process.returncode}: "
                f"{process.stderr.strip() or process.stdout.strip()}"
            )

    def _reexec_into_shared_env(
        self,
        shared_python: Path,
        plugins_dir: Path,
        *,
        verbose: bool,
    ) -> None:
        if not shared_python.exists():
            raise RuntimeError(
                f"Shared plugin python was not created successfully: {shared_python}"
            )

        command = [str(shared_python), "-m", "astrbot_sdk"]
        if verbose:
            command.append("--verbose")
        command.extend(
            [
                "run",
                "--plugins-dir",
                str(plugins_dir),
                "--plugin-env-initialized",
            ]
        )
        logger.info(
            f"Re-executing astr run inside shared plugin environment: {' '.join(command)}"
        )
        os.execve(str(shared_python), command, os.environ.copy())


class SupervisorRuntime:
    """Single-process plugin manager runtime backed by a shared plugin environment."""

    def __init__(
        self,
        server: JSONRPCServer,
        plugins_dir: Path,
        *,
        resolution: PluginResolutionResult | None = None,
    ) -> None:
        self.server = server
        self.plugins_dir = plugins_dir.resolve()
        self.repo_root = Path(__file__).resolve().parents[3]
        self.state_path = _state_file_path(self.plugins_dir)
        self._resolution = resolution
        self.runner = StarRunner(server)
        self.context = Context.default_context(runner=self.runner)
        self.star_manager = StarManager(context=self.context)
        self.loaded_plugins: list[str] = []
        self.skipped_plugins: dict[str, str] = {}

    async def start(self) -> None:
        if self._resolution is None:
            discovery = discover_plugins(self.plugins_dir)
            self._resolution = resolve_plugin_requirements(
                discovery,
                self.repo_root,
            )

        metadata, load_skipped = self.star_manager.discover_stars(
            [plugin.plugin_dir for plugin in self._resolution.accepted_plugins]
        )
        self.loaded_plugins = sorted(
            [metadata_item.name for metadata_item in metadata if metadata_item.name]
        )
        self.skipped_plugins = {
            **self._resolution.skipped_plugins,
            **load_skipped,
        }
        write_plugin_env_state(
            self.state_path,
            self._resolution,
            loaded_plugins=self.loaded_plugins,
            skipped_plugins=self.skipped_plugins,
        )
        self._log_startup_summary()
        await self.runner.run()

    async def stop(self) -> None:
        await self.runner.stop()

    def _log_startup_summary(self) -> None:
        loaded = ", ".join(self.loaded_plugins) if self.loaded_plugins else "none"
        logger.info(f"Loaded plugins: {loaded}")
        if not self.skipped_plugins:
            logger.info("Skipped plugins: none")
            return

        for plugin_name, reason in sorted(self.skipped_plugins.items()):
            logger.warning(f"Skipped plugin {plugin_name}: {reason}")