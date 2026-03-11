from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class HttpAdapterCommand(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("http_adapter")
    async def http_adapter(self, event: AstrMessageEvent):
        yield event.plain_result("Hello from the http_adapter plugin.")
