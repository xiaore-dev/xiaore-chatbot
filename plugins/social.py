import asyncio
from hashlib import blake2s
from secrets import token_bytes

from nonebot import get_adapters, get_driver, on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from chatbot.group_context import GroupContextConfig, GroupContextEvent, GroupContextManager
from chatbot.onebot import Adapter
from chatbot.onebot_message import normalize_onebot_message
from chatbot.perception import MessageDeduplicator, SocialConfig, SocialConfigurationError, load_social_settings


_dedup: MessageDeduplicator | None = None
_group_context: GroupContextManager | None = None
_context_cleanup: asyncio.Task[None] | None = None
_chat_ref_key = token_bytes(16)


def _chat_ref(platform: str, bot_id: str, chat_type: str, chat_id: int) -> str:
    return blake2s(
        f"{platform}:{bot_id}:{chat_type}:{chat_id}".encode(), key=_chat_ref_key, digest_size=8,
    ).hexdigest()


def _log_group_context(event: GroupContextEvent) -> None:
    key = event.key
    logger.info(
        "group_context event={} chat_ref={} cache_groups={} messages={} chars={} "
        "expired={} revision={} reference={}",
        event.kind, _chat_ref(key.platform, key.bot_id, "group", key.chat_id), event.groups,
        event.messages, event.chars, event.expired, event.revision, event.reference,
    )


async def _prune_group_context(context: GroupContextManager, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        context.prune()


@get_driver().on_startup
async def start_perception() -> None:
    global _dedup, _group_context, _context_cleanup
    try:
        settings = load_social_settings()
        config = SocialConfig.from_settings(settings)
    except SocialConfigurationError as error:
        logger.warning("social_startup status=configuration_error reason={}", error)
        logger.info("group_context_startup status=perception_inactive")
        return

    if not config.enabled:
        logger.info("social_startup status=disabled")
        logger.info("group_context_startup status=perception_inactive")
        return
    if not config.group_allowlist:
        logger.info("social_startup status=empty_allowlist")
        logger.info("group_context_startup status=perception_inactive")
        return

    adapter = get_adapters().get(Adapter.get_name())
    if not isinstance(adapter, Adapter):
        logger.warning("social_startup status=configuration_error reason=onebot_adapter_unavailable")
        logger.info("group_context_startup status=perception_inactive")
        return

    _dedup = MessageDeduplicator(ttl=config.dedup_ttl, max_entries=config.dedup_max_entries)
    adapter.social_config = config
    logger.info("social_startup status=enabled allowed_groups={}", len(config.group_allowlist))

    try:
        context_config = GroupContextConfig.from_settings(settings)
    except SocialConfigurationError as error:
        logger.warning("group_context_startup status=configuration_error reason={}", error)
        return
    if not context_config.enabled:
        logger.info("group_context_startup status=disabled")
        return

    _group_context = GroupContextManager(context_config, on_event=_log_group_context)
    interval = min(30.0, max(0.1, context_config.message_ttl))
    _context_cleanup = asyncio.create_task(
        _prune_group_context(_group_context, interval), name="chatbot-group-context-cleanup",
    )
    logger.info("group_context_startup status=enabled")


@get_driver().on_shutdown
async def stop_perception() -> None:
    global _dedup, _group_context, _context_cleanup
    context, cleanup = _group_context, _context_cleanup
    _dedup = None
    _group_context = None
    _context_cleanup = None
    adapter = get_adapters().get(Adapter.get_name())
    if isinstance(adapter, Adapter):
        adapter.social_config = SocialConfig()

    try:
        if cleanup is not None:
            cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)
    finally:
        if context is not None:
            context.clear()


async def is_perceptible(bot: Bot, event: GroupMessageEvent) -> bool:
    return (
        _dedup is not None
        and isinstance(bot.adapter, Adapter)
        and bot.adapter.allows_perception(bot, event)
    )


social_message = on_message(rule=is_perceptible, priority=20, block=False)


@social_message.handle()
async def perceive_group_message(bot: Bot, event: GroupMessageEvent) -> None:
    adapter, dedup = bot.adapter, _dedup
    if dedup is None or not isinstance(adapter, Adapter):
        return
    message = normalize_onebot_message(
        event, bot_id=bot.self_id, max_chars=adapter.social_config.max_message_chars,
    )
    if message is None:
        logger.info("social_message status=invalid chat_type=group")
        return

    accepted = dedup.accept(message)
    chat_ref = _chat_ref(message.platform, message.bot_id, message.chat_type, message.chat_id)
    logger.info(
        "social_message status={} chat_type={} chat_ref={} segment_types={} text_chars={} "
        "mentions_bot={} has_reply={} duplicate={} cache_size={}",
        "accepted" if accepted else "duplicate", message.chat_type, chat_ref,
        ",".join(dict.fromkeys(message.segment_types)), len(message.text),
        "true" if message.bot_id in message.mentions else "false",
        "true" if "reply" in message.segment_types else "false",
        "false" if accepted else "true", len(dedup),
    )
    if accepted and _group_context is not None:
        _group_context.append(message)
