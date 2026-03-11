from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class __CLASS_NAME__(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("__SHORT_NAME__")
    async def __SHORT_NAME__(self, event: AstrMessageEvent):
        yield event.plain_result("Hello from the __SHORT_NAME__ plugin.")
