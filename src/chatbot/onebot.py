from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter
from nonebot.adapters.onebot.v11 import Bot, Event, GroupMessageEvent
from nonebot.log import logger
from nonebot.message import handle_event as dispatch_event

from .onebot_message import looks_like_command
from .perception import SocialConfig


class Adapter(OneBotAdapter):
    """Retain native OneBot routing and avoid reply lookups for D1 messages."""

    social_config = SocialConfig()

    def allows_perception(self, bot: Bot, event: GroupMessageEvent) -> bool:
        config = self.social_config
        return (
            config.enabled
            and event.group_id in config.group_allowlist
            and str(event.self_id) == bot.self_id
            and event.user_id != event.self_id
            and not looks_like_command(
                event, prefixes={*self.config.command_start, "/"}, nicknames=self.config.nickname,
            )
        )

    def bot_connect(self, bot: Bot) -> None:
        native_handler = bot.handle_event

        async def handle_event(event: Event) -> None:
            if isinstance(event, GroupMessageEvent):
                if any(
                    segment.is_text() and not isinstance(segment.data.get("text"), str)
                    for segment in event.original_message
                ):
                    if self.allows_perception(bot, event):
                        logger.info("social_message status=invalid chat_type=group")
                    return
                if any(
                    segment.type == "reply" for segment in event.original_message
                ) and self.allows_perception(bot, event):
                    # The native Bot handler calls get_msg before NoneBot's matchers.
                    # The inbound reply segment already contains the ID D1 needs.
                    await dispatch_event(bot, event)
                    return
            await native_handler(event)

        bot.handle_event = handle_event
        super().bot_connect(bot)
