from astrbot_sdk.api.components.command import CommandComponent
from astrbot_sdk.api.event import AstrMessageEvent, filter
from astrbot_sdk.api.star.context import Context
from loguru import logger


class HelloCommand(CommandComponent):
    def __init__(self, context: Context):
        self.context = context

    @filter.command("hello")
    async def hello(self, event: AstrMessageEvent):
        conversation_id = await self.context.conversation_manager.new_conversation(
            "hello"
        )
        logger.info(f"Hello plugin created conversation {conversation_id}")
        yield event.plain_result(
            f"Hello, AstrBot! Created conversation ID: {conversation_id}"
        )
        yield event.plain_result("Hello again from the hello plugin.")
