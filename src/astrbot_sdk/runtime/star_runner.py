import inspect
from typing import Any

from loguru import logger

from ..api.basic.astrbot_config import AstrBotConfig
from ..api.event.astr_message_event import AstrMessageEvent
from .rpc.server.base import JSONRPCServer
from .rpc.jsonrpc import (
    JSONRPCErrorData,
    JSONRPCErrorResponse,
    JSONRPCMessage,
    JSONRPCRequest,
    JSONRPCSuccessResponse,
)
from .rpc.request_helper import RPCRequestHelper
from .stars.filter import HandlerFilter
from .stars.filter.command import CommandFilter
from .stars.filter.command_group import CommandGroupFilter
from .stars.filter.event_message_type import (
    EventMessageTypeFilter,
    MESSAGE_TYPE_2_EVENT_MESSAGE_TYPE,
)
from .stars.filter.permission import PermissionTypeFilter
from .stars.filter.platform_adapter_type import (
    ADAPTER_NAME_2_TYPE,
    PlatformAdapterTypeFilter,
)
from .stars.filter.regex import RegexFilter
from .stars.registry import star_handlers_registry, star_map
from .types import (
    CallHandlerRequest,
    DispatchEventRequest,
    HandlerStreamStartNotification,
    HandlerStreamEndNotification,
    HandlerStreamUpdateNotification,
)


_HandlerFilterSpec = dict[str, Any]


def _build_filter_specs(
    event_filters: list[HandlerFilter],
) -> tuple[list[_HandlerFilterSpec], bool]:
    specs: list[_HandlerFilterSpec] = []
    requires_worker_check = False

    for event_filter in event_filters:
        spec = _serialize_filter(event_filter)
        if spec is None:
            requires_worker_check = True
            continue
        specs.append(spec)

    return specs, requires_worker_check


def _serialize_filter(
    event_filter: HandlerFilter,
) -> _HandlerFilterSpec | None:
    if isinstance(event_filter, CommandFilter):
        return {
            "kind": "command",
            "data": {
                "command_name": event_filter.command_name,
                "alias": sorted(str(alias) for alias in event_filter.alias),
                "parent_command_names": list(event_filter.parent_command_names),
            },
        }

    if isinstance(event_filter, CommandGroupFilter):
        return {
            "kind": "command_group",
            "data": {
                "group_name": event_filter.group_name,
                "alias": sorted(str(alias) for alias in event_filter.alias),
                "complete_command_names": event_filter.get_complete_command_names(),
            },
        }

    if isinstance(event_filter, RegexFilter):
        return {
            "kind": "regex",
            "data": {
                "regex": event_filter.regex_str,
            },
        }

    if isinstance(event_filter, EventMessageTypeFilter):
        return {
            "kind": "event_message_type",
            "data": {
                "event_message_type": int(event_filter.event_message_type.value),
            },
        }

    if isinstance(event_filter, PlatformAdapterTypeFilter):
        if event_filter.platform_type is None:
            return None
        return {
            "kind": "platform_adapter_type",
            "data": {
                "platform_type": int(event_filter.platform_type.value),
            },
        }

    if isinstance(event_filter, PermissionTypeFilter):
        return {
            "kind": "permission_type",
            "data": {
                "permission_type": int(event_filter.permission_type.value),
            },
        }

    return None


def _matches_filter_spec(
    spec: _HandlerFilterSpec, event: AstrMessageEvent
) -> bool:
    kind = spec.get("kind")
    data = spec.get("data", {})

    if kind == "command":
        if not event.is_at_or_wake_command:
            return False
        message = " ".join(event.get_message_str().strip().split())
        parent_command_names = data.get("parent_command_names") or [""]
        alias = data.get("alias") or []
        command_names = [data.get("command_name")] + list(alias)
        for parent in parent_command_names:
            for command_name in command_names:
                full_command = (
                    f"{parent} {command_name}".strip() if parent else command_name
                )
                if message == full_command or message.startswith(f"{full_command} "):
                    return True
        return False

    if kind == "command_group":
        if not event.is_at_or_wake_command:
            return False
        message = event.get_message_str().strip()
        command_names = data.get("complete_command_names") or []
        return any(
            message == command_name or message.startswith(f"{command_name} ")
            for command_name in command_names
        )

    if kind == "regex":
        import re

        regex = data.get("regex", "")
        return bool(re.match(regex, event.get_message_str().strip()))

    if kind == "event_message_type":
        message_type = event.get_message_type()
        allowed_type = int(data.get("event_message_type", 0))
        event_message_type = MESSAGE_TYPE_2_EVENT_MESSAGE_TYPE.get(message_type)
        if event_message_type is None:
            return False
        return bool(event_message_type.value & allowed_type)

    if kind == "platform_adapter_type":
        adapter_name = event.get_platform_name()
        platform_type = ADAPTER_NAME_2_TYPE.get(adapter_name)
        if platform_type is None:
            return False
        return bool(platform_type.value & int(data.get("platform_type", 0)))

    if kind == "permission_type":
        permission_type = int(data.get("permission_type", 0))
        if permission_type == 1:
            return event.is_admin()
        if permission_type == 2:
            return True
        return False

    return False


def _matches_live_filters(
    event_filters: list[HandlerFilter],
    event: AstrMessageEvent,
    core_config: dict[str, Any] | None = None,
) -> bool:
    cfg = AstrBotConfig(core_config or {})
    for event_filter in event_filters:
        try:
            if not event_filter.filter(event, cfg):
                return False
        except Exception:
            return False
    return True


class HandshakeHandler:
    """Handles the handshake protocol to exchange plugin metadata."""

    async def handle(self, message: JSONRPCRequest) -> JSONRPCSuccessResponse:
        """Build and return handshake response with plugin metadata."""
        payload = {}
        for star_name, star in star_map.items():
            payload[star_name] = star.__dict__
            handlers = []
            for handler_full_name in star.star_handler_full_names:
                handler = star_handlers_registry.get_handler_by_full_name(
                    handler_full_name
                )
                if handler is None:
                    continue
                handler_payload = handler.dump_model()
                filter_specs, requires_worker_check = _build_filter_specs(
                    handler.event_filters
                )
                handler_payload["filter_specs"] = filter_specs
                handler_payload["requires_worker_check"] = requires_worker_check
                handlers.append(handler_payload)
            payload[star_name]["handlers"] = handlers

        return JSONRPCSuccessResponse(
            jsonrpc="2.0",
            id=message.id,
            result=payload,
        )


class HandlerExecutor:
    """Executes plugin handlers and manages streaming results."""

    def __init__(self, rpc_request_helper: RPCRequestHelper):
        self.rpc_request_helper = rpc_request_helper

    async def execute(self, message: JSONRPCRequest, server: JSONRPCServer):
        """Execute a handler and stream results back to the caller."""
        params = CallHandlerRequest.Params.model_validate(message.params)
        handler_full_name = params.handler_full_name
        event_model = params.event
        args = params.args
        event = event_model.to_event()

        handler = star_handlers_registry.get_handler_by_full_name(handler_full_name)

        if handler is None:
            await self._send_error(
                server, message.id, -32601, f"Handler not found: {handler_full_name}"
            )
            return

        try:
            await self._execute_and_stream(
                server, message.id, handler_full_name, handler.handler(event, **args)
            )
        except Exception as e:
            await self._send_error(server, message.id, -32000, str(e))

    async def _execute_and_stream(
        self,
        server: JSONRPCServer,
        request_id: str | None,
        handler_name: str,
        ready_to_call,
    ):
        """Execute handler and stream results."""
        plugin_name = self._resolve_plugin_name(handler_name)
        await server.send_message(
            HandlerStreamStartNotification(
                jsonrpc="2.0",
                method="handler_stream_start",
                params=HandlerStreamStartNotification.Params(
                    id=request_id,
                    handler_full_name=handler_name,
                    plugin_name=plugin_name,
                ),
            )
        )

        try:
            if inspect.iscoroutine(ready_to_call):
                result = await ready_to_call
                await server.send_message(
                    HandlerStreamUpdateNotification(
                        jsonrpc="2.0",
                        method="handler_stream_update",
                        params=HandlerStreamUpdateNotification.Params(
                            id=request_id,
                            handler_full_name=handler_name,
                            plugin_name=plugin_name,
                            data=result,
                        ),
                    )
                )
            elif inspect.isasyncgen(ready_to_call):
                async for ret in ready_to_call:
                    await server.send_message(
                        HandlerStreamUpdateNotification(
                            jsonrpc="2.0",
                            method="handler_stream_update",
                            params=HandlerStreamUpdateNotification.Params(
                                id=request_id,
                                handler_full_name=handler_name,
                                plugin_name=plugin_name,
                                data=ret,
                            ),
                        )
                    )
        except Exception as e:
            logger.error(f"Error during handler {handler_name}: {e}")
        finally:
            await server.send_message(
                HandlerStreamEndNotification(
                    jsonrpc="2.0",
                    method="handler_stream_end",
                    params=HandlerStreamEndNotification.Params(
                        id=request_id,
                        handler_full_name=handler_name,
                        plugin_name=plugin_name,
                    ),
                )
            )

    async def _send_error(
        self, server: JSONRPCServer, request_id: str | None, code: int, message: str
    ):
        """Send an error response."""
        response = JSONRPCErrorResponse(
            jsonrpc="2.0",
            id=request_id,
            error=JSONRPCErrorData(code=code, message=message),
        )
        await server.send_message(response)

    def _resolve_plugin_name(self, handler_name: str) -> str | None:
        for metadata in star_map.values():
            if handler_name in metadata.star_handler_full_names:
                return metadata.name
        return None


class DispatchExecutor:
    """Matches candidate handlers in-worker and executes the matched ones."""

    def __init__(self, handler_executor: HandlerExecutor):
        self.handler_executor = handler_executor

    async def execute(self, message: JSONRPCRequest, server: JSONRPCServer) -> None:
        try:
            params = DispatchEventRequest.Params.model_validate(message.params)
        except Exception as exc:
            await self.handler_executor._send_error(
                server, message.id, -32602, f"Invalid params: {exc}"
            )
            return

        handlers = self._select_handlers(params)
        matched_handlers: list[str] = []

        for handler in handlers:
            if handler is None or handler.event_type != params.event_type:
                continue

            event = params.event.to_event()
            if not _matches_live_filters(
                handler.event_filters, event, params.core_config
            ):
                continue

            matched_handlers.append(handler.handler_full_name)
            try:
                await self.handler_executor._execute_and_stream(
                    server,
                    message.id,
                    handler.handler_full_name,
                    handler.handler(event, **params.args),
                )
            except Exception as exc:
                logger.error(
                    f"Error during dispatched handler {handler.handler_full_name}: {exc}"
                )

        await server.send_message(
            JSONRPCSuccessResponse(
                jsonrpc="2.0",
                id=message.id,
                result={"matched_handlers": matched_handlers},
            )
        )

    def _select_handlers(self, params: DispatchEventRequest.Params) -> list[Any]:
        if params.candidate_handler_full_names:
            selected_handlers = []
            for handler_full_name in params.candidate_handler_full_names:
                handler = star_handlers_registry.get_handler_by_full_name(
                    handler_full_name
                )
                if handler is not None:
                    selected_handlers.append(handler)
            return selected_handlers

        return star_handlers_registry.get_handlers_by_event_type(
            params.event_type,
            only_activated=False,
        )


class StarRunner:
    """Main runner to handle RPC messages and route them to handlers."""

    def __init__(self, server: JSONRPCServer):
        self.server = server

        self.rpc_request_helper = RPCRequestHelper()
        self.handler_executor = HandlerExecutor(self.rpc_request_helper)
        self.dispatch_executor = DispatchExecutor(self.handler_executor)
        self.handshake_handler = HandshakeHandler()

    async def call_context_function(
        self, method_name: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        result = await self.rpc_request_helper.call_rpc(
            self.server,
            JSONRPCRequest(
                jsonrpc="2.0",
                id=self.rpc_request_helper._generate_request_id(),
                method="call_context_function",
                params={
                    "name": method_name,
                    "args": params,
                },
            ),
        )
        if isinstance(result, JSONRPCSuccessResponse):
            return result.result
        elif isinstance(result, JSONRPCErrorResponse):
            raise Exception(f"RPC Error {result.error.code}: {result.error.message}")
        else:
            raise Exception("Invalid RPC response")

    async def _handle_messages(self, message: JSONRPCMessage):
        """Route messages to appropriate handlers."""
        if isinstance(message, JSONRPCRequest):
            if message.method == "handshake":
                response = await self.handshake_handler.handle(message)
                await self.server.send_message(response)
            elif message.method == "dispatch_event":
                await self.dispatch_executor.execute(message, self.server)
            elif message.method == "call_handler":
                await self.handler_executor.execute(message, self.server)
            else:
                logger.warning(f"Unknown method from client: {message.method}")
        elif isinstance(message, (JSONRPCSuccessResponse, JSONRPCErrorResponse)):
            self.rpc_request_helper.resolve_pending_request(message)

    async def run(self):
        self.server.set_message_handler(handler=self._handle_messages)
        await self.server.start()

    async def stop(self):
        await self.server.stop()
