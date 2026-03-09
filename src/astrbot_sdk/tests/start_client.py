import asyncio
import sys
from pathlib import Path

from astrbot_sdk.runtime.galaxy import Galaxy
from astrbot_sdk.api.event import AstrMessageEvent
from astrbot_sdk.api.event.astrbot_message import AstrBotMessage, MessageMember
from astrbot_sdk.api.platform.platform_metadata import PlatformMetadata
from astrbot_sdk.api.event.message_type import MessageType

from astrbot_sdk.api.star.context import Context
from astrbot_sdk.api.basic.conversation_mgr import BaseConversationManager


class ConversationManager(BaseConversationManager):
    async def new_conversation(
        self,
        unified_msg_origin: str,
        platform_id: str | None = None,
        content: list[dict] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
    ) -> str:
        import uuid

        return str(uuid.uuid4())


class TestContext(Context):
    def __init__(self, conversation_manager: ConversationManager):
        super().__init__()
        self.conversation_manager = conversation_manager
        self._register_component(self.conversation_manager)


def build_event(
    message: str,
    *,
    message_id: str,
    is_at_or_wake_command: bool = True,
) -> AstrMessageEvent:
    abm = AstrBotMessage()
    abm.type = MessageType.FRIEND_MESSAGE
    abm.self_id = "astrbot_123"
    abm.session_id = "test_session"
    abm.message_id = message_id
    abm.message_str = message
    abm.sender = MessageMember(
        user_id="user_123", nickname="User123"
    )  # Simplified for this example
    abm.group = None
    abm.message = []
    abm.raw_message = {}
    return AstrMessageEvent(
        message_str=abm.message_str,
        message_obj=abm,
        platform_meta=PlatformMetadata(
            name="fake", description="Fake Platform", id="fake_1"
        ),
        session_id="test_session",
        is_at_or_wake_command=is_at_or_wake_command,
    )


async def run_dispatch_case(
    star,
    *,
    label: str,
    message: str,
    message_id: str,
    is_at_or_wake_command: bool = True,
) -> None:
    print(f"\n=== {label} ===")
    print(
        f"Dispatching message: {message!r}, is_at_or_wake_command={is_at_or_wake_command}"
    )
    event = build_event(
        message,
        message_id=message_id,
        is_at_or_wake_command=is_at_or_wake_command,
    )
    matched = False
    async for result in star.dispatch_event(event):
        matched = True
        print(f"Dispatch result: {result}")
    if not matched:
        print("Dispatch result: no plugin matched")


async def amain():
    galaxy = Galaxy()
    conversation_manager = ConversationManager()
    context = TestContext(conversation_manager)
    plugins_dir = Path(__file__).resolve().parents[3] / "plugins"
    star = await galaxy.connect_to_stdio_star(
        context=context,
        star_name="supervisor",
        config={
            "plugins_dir": str(plugins_dir),
            "python_executable": sys.executable,
        },
    )
    try:
        print("Connected to stdio supervisor runtime")
        md = await star.handshake()
        print(f"Handshake metadata: {md}")

        await run_dispatch_case(
            star,
            label="Hello command",
            message="hello",
            message_id="msg_001",
        )
        await run_dispatch_case(
            star,
            label="Goodbye command",
            message="goodbye",
            message_id="msg_002",
        )
        await run_dispatch_case(
            star,
            label="Unmatched message",
            message="just chatting",
            message_id="msg_003",
            is_at_or_wake_command=False,
        )
    finally:
        await star.stop()


if __name__ == "__main__":
    asyncio.run(amain())
