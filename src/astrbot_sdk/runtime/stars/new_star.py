from __future__ import annotations

import asyncio
import inspect
import os
from pathlib import Path
from typing import Any, AsyncGenerator

from loguru import logger

from ...api.event.astr_message_event import AstrMessageEvent, AstrMessageEventModel
from ...api.star.star import StarMetadata
from .registry import EventType, StarHandlerMetadata
from ..rpc.jsonrpc import (
    JSONRPCErrorData,
    JSONRPCErrorResponse,
    JSONRPCMessage,
    JSONRPCRequest,
    JSONRPCSuccessResponse,
)
from ..rpc.client import JSONRPCClient
from ..rpc.client.stdio import StdioClient
from ..rpc.client.websocket import WebSocketClient
from ..rpc.request_helper import RPCRequestHelper
from ..types import CallHandlerRequest, DispatchEventRequest, HandshakeRequest
from .virtual import VirtualStar


class NewStar(VirtualStar):
    """Core-side proxy for the isolated plugin runtime.

    The runtime itself owns plugin discovery, environment bootstrap, and
    execution. NewStar keeps the Core-side JSON-RPC contract and local caches.
    """

    def __init__(
        self,
        client: JSONRPCClient,
        context: Any,
    ) -> None:
        """Initialize a NewStar instance.

        Args:
            client: JSON-RPC client for communication
            context: Context instance for managing managers and their functions
        """
        super().__init__(context)

        self._client = client
        self._metadata: dict[str, StarMetadata] = {}
        self._handlers: list[StarHandlerMetadata] = []
        self._active = False

        self._rpc_helper = RPCRequestHelper()
        self._client.set_message_handler(self._handle_message)

    async def _handle_message(self, message: JSONRPCMessage) -> None:
        """Handle incoming JSON-RPC messages from the plugin.

        Args:
            message: The received JSON-RPC message
        """
        if isinstance(message, JSONRPCSuccessResponse) or isinstance(
            message,
            JSONRPCErrorResponse,
        ):
            # Delegate to RPCRequestHelper
            logger.debug(message)
            self._rpc_helper.resolve_pending_request(message)

        elif isinstance(message, JSONRPCRequest):
            # Handle notifications from plugin (streaming events or method calls)
            if message.method in [
                "handler_stream_start",
                "handler_stream_update",
                "handler_stream_end",
            ]:
                await self._rpc_helper.handle_stream_notification(message)
            else:
                asyncio.create_task(self._handle_plugin_request(message))

    async def initialize(self) -> None:
        """Start the plugin process and establish connection."""
        # Start the client (which may start a subprocess for STDIO)
        await self._client.start()
        logger.info("Client started and ready for communication")

    async def handshake(self) -> dict[str, StarMetadata]:
        """Perform handshake to retrieve plugin metadata.

        Returns:
            Plugin metadata including name, version, handlers, etc.
        """
        self._metadata, self._handlers = await self._perform_handshake()
        self._install_handler_proxies(self._handlers)

        return self._metadata

    def get_triggered_handlers(
        self, event: AstrMessageEvent
    ) -> list[StarHandlerMetadata]:
        """Get the list of handlers that should be triggered for this event.

        Args:
            event: The message event

        Returns:
            List of handler metadata that should handle this event
        """
        # For AdapterMessageEvent, return relevant handlers
        # This is cached locally, no RPC needed
        triggered = []

        for handler in self._handlers:
            if handler.event_type == EventType.AdapterMessageEvent:
                # In practice, you'd check filters here
                triggered.append(handler)

        return triggered

    async def call_handler(
        self,
        handler: StarHandlerMetadata,
        event: AstrMessageEvent,
        *args,
        **kwargs,
    ) -> AsyncGenerator[Any, None]:
        """Call a specific handler in the plugin.

        Args:
            handler: The handler metadata
            event: The message event
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments

        Returns:
            An async generator yielding results from the handler
        """
        logger.debug(f"Calling handler: {handler.handler_name}")

        # Call the handler proxy
        assert inspect.isasyncgenfunction(handler.handler), (
            "Handler proxy must be an async generator function"
        )
        async for result in handler.handler(event, **kwargs):
            yield result

    async def _perform_handshake(
        self,
    ) -> tuple[dict[str, StarMetadata], list[StarHandlerMetadata]]:
        logger.info("Performing handshake with plugin...")

        response = await self._rpc_helper.call_rpc(
            self._client,
            HandshakeRequest(
                jsonrpc="2.0",
                id=self._rpc_helper._generate_request_id(),
                method="handshake",
            ),
        )

        if not isinstance(response, JSONRPCSuccessResponse):
            raise RuntimeError("Handshake failed: Invalid response from plugin")

        result = response.result
        if not isinstance(result, dict):
            raise RuntimeError("Handshake failed: Invalid response from plugin")

        metadata_dict: dict[str, StarMetadata] = {}
        handlers_list: list[StarHandlerMetadata] = []

        def _placeholder_handler(*args, **kwargs):
            raise NotImplementedError("Handler proxy not set up yet")

        for star_name, star_info in result.items():
            handlers_data = star_info.pop("handlers", None)
            metadata = StarMetadata(**star_info)
            metadata_dict[star_name] = metadata

            if not handlers_data:
                continue

            for handler_data in handlers_data:
                handlers_list.append(
                    StarHandlerMetadata(
                        event_type=EventType(handler_data["event_type"]),
                        handler_full_name=handler_data["handler_full_name"],
                        handler_name=handler_data["handler_name"],
                        handler_module_path=handler_data["handler_module_path"],
                        handler=_placeholder_handler,
                        event_filters=[],
                        desc=handler_data.get("desc", ""),
                        extras_configs=handler_data.get("extras_configs", {}),
                        filter_specs=handler_data.get("filter_specs", []),
                        requires_worker_check=handler_data.get(
                            "requires_worker_check", False
                        ),
                    )
                )

        logger.info(
            f"Handshake complete: {len(metadata_dict)} stars loaded, "
            f"{metadata_dict.keys()}, {len(handlers_list)} handlers registered."
        )
        return metadata_dict, handlers_list

    def _install_handler_proxies(
        self, handlers: list[StarHandlerMetadata]
    ) -> None:
        for handler in handlers:
            handler.handler = self._create_handler_proxy(handler.handler_full_name)
        logger.info(f"Set up {len(handlers)} handler proxies")

    def _create_handler_proxy(
        self, handler_full_name: str
    ) -> Any:
        async def handler_proxy(
            event: AstrMessageEvent, **kwargs
        ) -> AsyncGenerator[Any, None]:
            request_id = self._rpc_helper._generate_request_id()
            request = CallHandlerRequest(
                jsonrpc="2.0",
                id=request_id,
                method="call_handler",
                params=CallHandlerRequest.Params(
                    handler_full_name=handler_full_name,
                    event=AstrMessageEventModel.from_event(event),
                    args=kwargs,
                ),
            )
            queue = await self._rpc_helper.call_rpc_streaming(self._client, request)

            try:
                while True:
                    item = await asyncio.wait_for(queue.get(), timeout=30.0)
                    if isinstance(item, dict) and item.get("_stream_end"):
                        break
                    if isinstance(item, dict) and item.get("_error"):
                        raise RuntimeError(item.get("message", "Unknown error"))
                    yield self._deserialize_result(item)
            except asyncio.TimeoutError as exc:
                raise RuntimeError(
                    f"RPC call to {handler_full_name} timed out"
                ) from exc

        return handler_proxy

    async def _dispatch_event_stream(
        self,
        event: AstrMessageEvent,
        *,
        core_config: dict[str, Any],
        args: dict[str, Any],
    ) -> AsyncGenerator[dict[str, Any], None]:
        request_id = self._rpc_helper._generate_request_id()
        request = DispatchEventRequest(
            jsonrpc="2.0",
            id=request_id,
            method="dispatch_event",
            params=DispatchEventRequest.Params(
                event=AstrMessageEventModel.from_event(event),
                core_config=core_config,
                args=args,
            ),
        )
        queue = await self._rpc_helper.call_rpc_streaming_notifications(
            self._client, request
        )

        try:
            while True:
                item = await asyncio.wait_for(queue.get(), timeout=30.0)
                if isinstance(item, dict) and item.get("_stream_complete"):
                    break
                if isinstance(item, dict) and item.get("_error"):
                    raise RuntimeError(item.get("message", "Unknown error"))
                yield item
        except asyncio.TimeoutError as exc:
            raise RuntimeError("RPC dispatch_event timed out") from exc

    async def dispatch_event(
        self,
        event: AstrMessageEvent,
        *args,
        **kwargs,
    ) -> AsyncGenerator[Any, None]:
        core_config = kwargs.pop("core_config", None)
        dispatch_args = kwargs.pop("args", None)

        async for item in self._dispatch_event_stream(
            event,
            core_config=core_config or {},
            args=dispatch_args or {},
        ):
            yield item

    async def _handle_plugin_request(self, request: JSONRPCRequest) -> None:
        try:
            if request.method != "call_context_function":
                raise ValueError(f"Unknown method: {request.method}")

            result = await self._handle_context_function_call(request.params or {})
            await self._client.send_message(
                JSONRPCSuccessResponse(
                    jsonrpc="2.0",
                    id=request.id,
                    result={"data": result},
                )
            )
        except Exception as exc:
            logger.error(f"Error handling plugin request: {exc}")
            await self._client.send_message(
                JSONRPCErrorResponse(
                    jsonrpc="2.0",
                    id=request.id,
                    error=JSONRPCErrorData(
                        code=-32603,
                        message=str(exc),
                    ),
                )
            )

    async def _handle_context_function_call(self, params: dict[str, Any]) -> Any:
        func_full_name = params.get("name", "")
        args = params.get("args", {})

        logger.debug(
            f"Plugin called call_context_function: {func_full_name} with args: {args}"
        )

        func = self._context._registered_functions.get(func_full_name)
        if func is None:
            raise ValueError(f"Function not found: {func_full_name}")

        if inspect.iscoroutinefunction(func):
            result = await func(**args)
        else:
            result = func(**args)

        logger.debug(f"call_context_function result: {result}")
        return result

    @staticmethod
    def _deserialize_result(result: Any) -> Any:
        return result

    async def stop(self) -> None:
        """Stop the NewStar and cleanup resources."""
        await self._client.stop()
        logger.info("NewStar client stopped.")


class NewStdioStar(NewStar):
    """NewStar implementation using STDIO communication.

    This class automatically starts the plugin subprocess and manages its lifecycle.
    """

    def __init__(
        self,
        plugins_dir: str,
        python_executable: str = "python",
        context: Any = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a STDIO-based NewStar.

        Args:
            plugins_dir: Path to the supervisor plugins directory
            python_executable: Python executable used to launch the supervisor
            context: Context instance for managing managers and their functions
        """
        if not os.path.exists(plugins_dir):
            raise FileNotFoundError(f"Plugins directory not found: {plugins_dir}")

        repo_src_dir = str(Path(__file__).resolve().parents[3])
        env = os.environ.copy()
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{repo_src_dir}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else repo_src_dir
        )

        command = [
            python_executable,
            "-m",
            "astrbot_sdk",
            "run",
            "--plugins-dir",
            plugins_dir,
        ]

        client = StdioClient(command=command, cwd=plugins_dir, env=env)
        super().__init__(client, context=context)


class NewWebSocketStar(NewStar):
    """NewStar implementation using WebSocket communication.

    Note: WebSocket-based stars do not start the plugin process.
    The plugin should be started externally and connect to the specified WebSocket URL.
    """

    def __init__(
        self,
        url: str,
        heartbeat: float = 30.0,
        reconnect_interval: float = 5.0,
        context: Any = None,
        **kwargs: Any,
    ) -> None:
        """Initialize a WebSocket-based NewStar.

        Args:
            url: WebSocket server URL that the plugin will connect to
            heartbeat: Heartbeat interval in seconds
            reconnect_interval: Interval between reconnection attempts in seconds
            context: Context instance for managing managers and their functions
        """
        client = WebSocketClient(
            url=url, heartbeat=heartbeat, reconnect_interval=reconnect_interval
        )
        super().__init__(client, context=context)
        self._url = url
        self._heartbeat = heartbeat
        self._reconnect_interval = reconnect_interval
