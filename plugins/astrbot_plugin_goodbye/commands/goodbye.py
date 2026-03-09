from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context


class GoodbyeCommand(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("goodbye")
    async def goodbye(self, event: AstrMessageEvent):
        conversation_id = await self.context.conversation_manager.new_conversation(
            "goodbye"
        )
        yield event.plain_result(
            f"Goodbye, AstrBot! Created conversation ID: {conversation_id}"
        )
        yield event.plain_result("See you from the goodbye plugin.")
