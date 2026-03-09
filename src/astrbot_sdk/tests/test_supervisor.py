from __future__ import annotations

import asyncio
import inspect
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from astrbot_sdk.api.basic.conversation_mgr import BaseConversationManager
from astrbot_sdk.api.event.astr_message_event import AstrMessageEventModel
from astrbot_sdk.api.event.astrbot_message import AstrBotMessage, MessageMember
from astrbot_sdk.api.event.message_type import MessageType
from astrbot_sdk.api.platform.platform_metadata import PlatformMetadata
from astrbot_sdk.api.star.context import Context as BaseContext
from astrbot_sdk.runtime.rpc.client.base import JSONRPCClient
from astrbot_sdk.runtime.rpc.jsonrpc import (
    JSONRPCErrorResponse,
    JSONRPCRequest,
    JSONRPCSuccessResponse,
)
from astrbot_sdk.runtime.stars.new_star import NewStar
from astrbot_sdk.runtime.stars.registry import EventType
from astrbot_sdk.runtime.supervisor import (
    SharedEnvironmentReexec,
    SharedPluginEnvironmentBootstrapper,
    SupervisorRuntime,
    TARGET_PLUGIN_PYTHON,
    _state_file_path,
    discover_plugins,
    load_plugin_env_state,
    resolve_plugin_requirements,
)
from astrbot_sdk.runtime.types import DispatchEventRequest


def make_event_model(
    message: str = "hello", *, is_at_or_wake_command: bool = True
) -> AstrMessageEventModel:
    return AstrMessageEventModel(
        message_str=message,
        message_obj=AstrBotMessage(
            type=MessageType.FRIEND_MESSAGE,
            self_id="bot",
            session_id="session",
            message_id="message-id",
            sender=MessageMember(user_id="user-1", nickname="User 1"),
            message=[],
            message_str=message,
            raw_message={},
        ),
        platform_meta=PlatformMetadata(
            name="fake",
            description="fake platform",
            id="fake-1",
        ),
        session_id="session",
        is_at_or_wake_command=is_at_or_wake_command,
    )


def write_plugin(
    root: Path,
    folder_name: str,
    *,
    plugin_name: str | None = None,
    dependency_priority: int = 0,
    component_class: str,
    command_name: str,
    handler_name: str,
    requirements: list[str] | None = None,
    include_requirements: bool = True,
    module_body: str | None = None,
) -> Path:
    plugin_dir = root / folder_name
    commands_dir = plugin_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    (commands_dir / "__init__.py").write_text("", encoding="utf-8")

    manifest = {
        "_schema_version": 2,
        "name": plugin_name or folder_name,
        "display_name": folder_name,
        "desc": "test plugin",
        "author": "tester",
        "version": "0.1.0",
        "dependency_priority": dependency_priority,
        "components": [
            {
                "class": component_class,
                "type": "command",
                "name": command_name,
                "description": command_name,
            }
        ],
    }
    (plugin_dir / "plugin.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=False),
        encoding="utf-8",
    )
    if include_requirements:
        (plugin_dir / "requirements.txt").write_text(
            "\n".join(requirements or []) + ("\n" if requirements else ""),
            encoding="utf-8",
        )

    module_path, class_name = component_class.split(":")
    module_file = plugin_dir / Path(*module_path.split("."))
    module_file = module_file.with_suffix(".py")
    module_file.parent.mkdir(parents=True, exist_ok=True)
    module_source = (
        module_body
        or f"""
from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class {class_name}(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("{command_name}")
    async def {handler_name}(self, event: AstrMessageEvent):
        yield event.plain_result("{folder_name}:{command_name}")
""".strip()
    )
    module_file.write_text(module_source + "\n", encoding="utf-8")
    return plugin_dir


class FakeServer:
    def __init__(self) -> None:
        self.handler = None
        self.sent_messages: list[Any] = []
        self.started = False
        self.stopped = False

    def set_message_handler(self, handler) -> None:
        self.handler = handler

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_message(self, message) -> None:
        self.sent_messages.append(message)


class FakeClient(JSONRPCClient):
    def __init__(self) -> None:
        super().__init__()
        self.sent_messages: list[Any] = []
        self.started = False
        self.stopped = False
        self.responder = None

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_message(self, message) -> None:
        self.sent_messages.append(message)
        if self.responder is not None:
            await self.responder(message)

    async def receive_message(self, message) -> None:
        await self._handle_message(message)


class TestConversationManager(BaseConversationManager):
    async def new_conversation(
        self,
        unified_msg_origin: str,
        platform_id: str | None = None,
        content: list[dict] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
    ) -> str:
        return f"conv:{unified_msg_origin}"


class TestContext(BaseContext):
    def __init__(self) -> None:
        super().__init__()
        self.conversation_manager = TestConversationManager()
        self._register_component(self.conversation_manager)


class RecordingBootstrapper(SharedPluginEnvironmentBootstrapper):
    def __init__(self, repo_root: Path) -> None:
        super().__init__(repo_root=repo_root)
        self.rebuild_calls: list[list[str]] = []
        self.reexec_calls: list[tuple[Path, Path, bool]] = []

    def _rebuild_environment(
        self,
        shared_venv_dir: Path,
        selected_requirements: list[str],
    ) -> None:
        self.rebuild_calls.append(selected_requirements)
        shared_python = shared_venv_dir / "bin" / "python"
        shared_python.parent.mkdir(parents=True, exist_ok=True)
        shared_python.write_text("", encoding="utf-8")
        (shared_venv_dir / "pyvenv.cfg").write_text(
            f"version = {TARGET_PLUGIN_PYTHON}.0\n",
            encoding="utf-8",
        )

    def _reexec_into_shared_env(
        self,
        shared_python: Path,
        plugins_dir: Path,
        *,
        verbose: bool,
    ) -> None:
        self.reexec_calls.append((shared_python, plugins_dir, verbose))
        raise SharedEnvironmentReexec("reexec intercepted for test")


class DiscoverPluginsTest(unittest.TestCase):
    def test_discover_plugins_filters_invalid_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_plugin(
                root,
                "plugin_one",
                component_class="commands.sample:PluginOneCommand",
                command_name="one",
                handler_name="handle",
            )
            write_plugin(
                root,
                "plugin_two",
                plugin_name="plugin_one",
                component_class="commands.sample:PluginTwoCommand",
                command_name="two",
                handler_name="handle",
            )
            write_plugin(
                root,
                "plugin_three",
                component_class="commands.sample:PluginThreeCommand",
                command_name="three",
                handler_name="handle",
                include_requirements=False,
            )
            write_plugin(
                root,
                "plugin_four",
                component_class="commands.sample:PluginFourCommand",
                command_name="four",
                handler_name="handle",
                requirements=["requests>=2.0"],
            )
            (root / ".venv").mkdir()

            discovery = discover_plugins(root)

        self.assertEqual([plugin.name for plugin in discovery.plugins], ["plugin_one"])
        self.assertIn("plugin_one", discovery.skipped_plugins)
        self.assertIn("plugin_four", discovery.skipped_plugins)
        self.assertNotIn(".venv", discovery.skipped_plugins)


class ResolvePluginRequirementsTest(unittest.TestCase):
    def test_same_exact_version_can_coexist(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_plugin(
                root,
                "plugin_one",
                component_class="commands.sample:PluginOneCommand",
                command_name="one",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )
            write_plugin(
                root,
                "plugin_two",
                component_class="commands.sample:PluginTwoCommand",
                command_name="two",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )

            resolution = resolve_plugin_requirements(
                discover_plugins(root),
                Path(__file__).resolve().parents[3],
            )

        self.assertEqual(
            [plugin.name for plugin in resolution.accepted_plugins],
            ["plugin_one", "plugin_two"],
        )
        self.assertEqual(resolution.selected_requirements, ["requests==2.31.0"])

    def test_higher_priority_plugin_wins_version_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_plugin(
                root,
                "plugin_one",
                dependency_priority=10,
                component_class="commands.sample:PluginOneCommand",
                command_name="one",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )
            write_plugin(
                root,
                "plugin_two",
                dependency_priority=1,
                component_class="commands.sample:PluginTwoCommand",
                command_name="two",
                handler_name="handle",
                requirements=["requests==2.30.0"],
            )

            resolution = resolve_plugin_requirements(
                discover_plugins(root),
                Path(__file__).resolve().parents[3],
            )

        self.assertEqual(
            [plugin.name for plugin in resolution.accepted_plugins], ["plugin_one"]
        )
        self.assertEqual(resolution.selected_requirements, ["requests==2.31.0"])
        self.assertIn("plugin_two", resolution.skipped_plugins)

    def test_same_priority_conflict_skips_conflicting_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_plugin(
                root,
                "plugin_one",
                dependency_priority=5,
                component_class="commands.sample:PluginOneCommand",
                command_name="one",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )
            write_plugin(
                root,
                "plugin_two",
                dependency_priority=5,
                component_class="commands.sample:PluginTwoCommand",
                command_name="two",
                handler_name="handle",
                requirements=["requests==2.30.0"],
            )
            write_plugin(
                root,
                "plugin_three",
                dependency_priority=1,
                component_class="commands.sample:PluginThreeCommand",
                command_name="three",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )

            resolution = resolve_plugin_requirements(
                discover_plugins(root),
                Path(__file__).resolve().parents[3],
            )

        self.assertEqual(
            [plugin.name for plugin in resolution.accepted_plugins], ["plugin_three"]
        )
        self.assertEqual(resolution.selected_requirements, ["requests==2.31.0"])
        self.assertIn("plugin_one", resolution.skipped_plugins)
        self.assertIn("plugin_two", resolution.skipped_plugins)

    def test_bare_requirement_accepts_selected_exact_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_plugin(
                root,
                "plugin_one",
                component_class="commands.sample:PluginOneCommand",
                command_name="one",
                handler_name="handle",
                requirements=["requests"],
            )
            write_plugin(
                root,
                "plugin_two",
                component_class="commands.sample:PluginTwoCommand",
                command_name="two",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )

            resolution = resolve_plugin_requirements(
                discover_plugins(root),
                Path(__file__).resolve().parents[3],
            )

        self.assertEqual(
            [plugin.name for plugin in resolution.accepted_plugins],
            ["plugin_one", "plugin_two"],
        )
        self.assertEqual(resolution.selected_requirements, ["requests==2.31.0"])


class SharedEnvironmentBootstrapperTest(unittest.TestCase):
    def test_prepare_rebuilds_shared_environment_and_requests_reexec(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            write_plugin(
                root,
                "plugin_one",
                component_class="commands.sample:PluginOneCommand",
                command_name="one",
                handler_name="handle",
                requirements=["requests==2.31.0"],
            )

            bootstrapper = RecordingBootstrapper(
                repo_root=Path(__file__).resolve().parents[3],
            )

            with self.assertRaises(SharedEnvironmentReexec):
                bootstrapper.prepare(
                    root,
                    plugin_env_initialized=False,
                    verbose=True,
                )

            self.assertEqual(bootstrapper.rebuild_calls, [["requests==2.31.0"]])
            self.assertEqual(len(bootstrapper.reexec_calls), 1)
            state = load_plugin_env_state(_state_file_path(root))
            assert state is not None
            self.assertEqual(state["python_version"], TARGET_PLUGIN_PYTHON)
            self.assertEqual(state["selected_requirements"], ["requests==2.31.0"])


class SupervisorRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.plugins_dir = Path(self.temp_dir.name)
        self.server = FakeServer()

        hello_body = """
from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class HelloCommand(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("hello")
    async def hello(self, event: AstrMessageEvent):
        conversation_id = await self.context.conversation_manager.new_conversation("hello")
        yield event.plain_result(f"hello:{conversation_id}")
""".strip()
        goodbye_body = """
from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class GoodbyeCommand(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("goodbye")
    async def goodbye(self, event: AstrMessageEvent):
        yield event.plain_result("goodbye")
""".strip()

        write_plugin(
            self.plugins_dir,
            "plugin_one",
            component_class="commands.sample:HelloCommand",
            command_name="hello",
            handler_name="hello",
            requirements=["requests"],
            module_body=hello_body,
        )
        write_plugin(
            self.plugins_dir,
            "plugin_two",
            component_class="commands.sample:GoodbyeCommand",
            command_name="goodbye",
            handler_name="goodbye",
            requirements=["requests"],
            module_body=goodbye_body,
        )

        self.discovery = discover_plugins(self.plugins_dir)
        self.resolution = resolve_plugin_requirements(
            self.discovery,
            Path(__file__).resolve().parents[3],
        )

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def test_handshake_loads_multiple_plugins_with_same_module_names(
        self,
    ) -> None:
        runtime = SupervisorRuntime(
            server=self.server,
            plugins_dir=self.plugins_dir,
            resolution=self.resolution,
        )
        await runtime.start()

        await self.server.handler(
            JSONRPCRequest(jsonrpc="2.0", id="handshake-1", method="handshake")
        )

        response = self.server.sent_messages[-1]
        self.assertIsInstance(response, JSONRPCSuccessResponse)
        self.assertEqual(
            set(response.result.keys()),
            {"plugin_one.main", "plugin_two.main"},
        )
        self.assertEqual(runtime.loaded_plugins, ["plugin_one", "plugin_two"])
        self.assertEqual(runtime.skipped_plugins, {})

        await runtime.stop()

    async def test_dispatch_event_streams_plugin_name_and_context_call(self) -> None:
        runtime = SupervisorRuntime(
            server=self.server,
            plugins_dir=self.plugins_dir,
            resolution=self.resolution,
        )
        await runtime.start()
        self.server.sent_messages.clear()

        dispatch_task = asyncio.create_task(
            self.server.handler(
                JSONRPCRequest(
                    jsonrpc="2.0",
                    id="dispatch-1",
                    method="dispatch_event",
                    params=DispatchEventRequest.Params(
                        event=make_event_model("hello"),
                        core_config={},
                        args={},
                    ).model_dump(),
                )
            )
        )

        context_request = None
        for _ in range(20):
            await asyncio.sleep(0)
            for message in self.server.sent_messages:
                if (
                    isinstance(message, JSONRPCRequest)
                    and message.method == "call_context_function"
                ):
                    context_request = message
                    break
            if context_request is not None:
                break

        self.assertIsNotNone(context_request)
        await self.server.handler(
            JSONRPCSuccessResponse(
                jsonrpc="2.0",
                id=context_request.id,
                result={"data": "conv-123"},
            )
        )
        await dispatch_task

        stream_start = [
            message
            for message in self.server.sent_messages
            if isinstance(message, JSONRPCRequest)
            and message.method == "handler_stream_start"
        ][0]
        stream_update = [
            message
            for message in self.server.sent_messages
            if isinstance(message, JSONRPCRequest)
            and message.method == "handler_stream_update"
        ][0]
        response = self.server.sent_messages[-1]

        self.assertEqual(stream_start.params.plugin_name, "plugin_one")
        self.assertEqual(stream_update.params.plugin_name, "plugin_one")
        self.assertEqual(
            response.result["matched_handlers"], ["commands.sample:HelloCommand.hello"]
        )

        await runtime.stop()


class NewStarTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = FakeClient()
        self.context = TestContext()
        self.star = NewStar(client=self.client, context=self.context)

    async def test_handshake_caches_metadata_and_installs_handler_proxies(
        self,
    ) -> None:
        async def responder(message):
            if not isinstance(message, JSONRPCRequest) or message.method != "handshake":
                return
            await self.client.receive_message(
                JSONRPCSuccessResponse(
                    jsonrpc="2.0",
                    id=message.id,
                    result={
                        "plugin_one.main": {
                            "name": "plugin_one",
                            "author": "tester",
                            "desc": "test plugin",
                            "version": "0.1.0",
                            "repo": None,
                            "module_path": "plugin_one.main",
                            "root_dir_name": "plugin_one",
                            "reserved": False,
                            "activated": True,
                            "config": None,
                            "star_handler_full_names": [
                                "commands.sample:HelloCommand.hello"
                            ],
                            "display_name": "plugin_one",
                            "logo_path": None,
                            "handlers": [
                                {
                                    "event_type": EventType.AdapterMessageEvent.value,
                                    "handler_full_name": "commands.sample:HelloCommand.hello",
                                    "handler_name": "hello",
                                    "handler_module_path": "commands.sample",
                                    "desc": "hello",
                                    "extras_configs": {},
                                    "filter_specs": [],
                                    "requires_worker_check": False,
                                }
                            ],
                        }
                    },
                )
            )

        self.client.responder = responder

        metadata = await self.star.handshake()

        self.assertEqual(list(metadata.keys()), ["plugin_one.main"])
        self.assertEqual(len(self.star._handlers), 1)
        self.assertTrue(inspect.isasyncgenfunction(self.star._handlers[0].handler))

    async def test_dispatch_event_streams_notifications(self) -> None:
        async def responder(message):
            if (
                not isinstance(message, JSONRPCRequest)
                or message.method != "dispatch_event"
            ):
                return
            request_id = message.id
            await self.client.receive_message(
                JSONRPCRequest(
                    jsonrpc="2.0",
                    method="handler_stream_start",
                    params={
                        "id": request_id,
                        "handler_full_name": "commands.sample:HelloCommand.hello",
                        "plugin_name": "plugin_one",
                    },
                )
            )
            await self.client.receive_message(
                JSONRPCRequest(
                    jsonrpc="2.0",
                    method="handler_stream_update",
                    params={
                        "id": request_id,
                        "handler_full_name": "commands.sample:HelloCommand.hello",
                        "plugin_name": "plugin_one",
                        "data": {"text": "hello"},
                    },
                )
            )
            await self.client.receive_message(
                JSONRPCRequest(
                    jsonrpc="2.0",
                    method="handler_stream_end",
                    params={
                        "id": request_id,
                        "handler_full_name": "commands.sample:HelloCommand.hello",
                        "plugin_name": "plugin_one",
                    },
                )
            )
            await self.client.receive_message(
                JSONRPCSuccessResponse(
                    jsonrpc="2.0",
                    id=request_id,
                    result={"matched_handlers": ["commands.sample:HelloCommand.hello"]},
                )
            )

        self.client.responder = responder
        event = make_event_model("hello").to_event()

        items = [item async for item in self.star.dispatch_event(event)]

        self.assertEqual(
            items,
            [
                {
                    "phase": "start",
                    "handler_full_name": "commands.sample:HelloCommand.hello",
                    "plugin_name": "plugin_one",
                },
                {
                    "phase": "update",
                    "handler_full_name": "commands.sample:HelloCommand.hello",
                    "plugin_name": "plugin_one",
                    "data": {"text": "hello"},
                },
                {
                    "phase": "end",
                    "handler_full_name": "commands.sample:HelloCommand.hello",
                    "plugin_name": "plugin_one",
                },
            ],
        )

    async def test_call_context_function_request_round_trip(self) -> None:
        await self.client.receive_message(
            JSONRPCRequest(
                jsonrpc="2.0",
                id="ctx-1",
                method="call_context_function",
                params={
                    "name": "TestConversationManager.new_conversation",
                    "args": {
                        "unified_msg_origin": "hello",
                    },
                },
            )
        )
        await asyncio.sleep(0)

        self.assertEqual(len(self.client.sent_messages), 1)
        response = self.client.sent_messages[0]
        self.assertIsInstance(response, JSONRPCSuccessResponse)
        self.assertEqual(response.result, {"data": "conv:hello"})

    async def test_call_context_function_returns_error_for_unknown_method(
        self,
    ) -> None:
        await self.client.receive_message(
            JSONRPCRequest(
                jsonrpc="2.0",
                id="ctx-2",
                method="call_context_function",
                params={
                    "name": "MissingManager.missing",
                    "args": {},
                },
            )
        )
        await asyncio.sleep(0)

        self.assertEqual(len(self.client.sent_messages), 1)
        response = self.client.sent_messages[0]
        self.assertIsInstance(response, JSONRPCErrorResponse)
        self.assertEqual(response.error.code, -32603)
