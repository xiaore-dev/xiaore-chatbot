import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from hashlib import blake2s
from secrets import token_bytes

from nonebot import get_adapters, get_driver, on_message, require
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from chatbot.agent.service import AgentRequest, MAX_TASK_CHARS
from chatbot.agent.session import SessionKey
from chatbot.group_context import GroupContextConfig, GroupContextEvent, GroupContextManager, GroupKey
from chatbot.onebot import Adapter
from chatbot.onebot_message import normalize_onebot_message
from chatbot.perception import (
    MessageDeduplicator, NormalizedMessage, SocialConfig, SocialConfigurationError, load_social_settings,
)
from chatbot.social_context import build_social_context
from chatbot.wakeup import BotMessageEvent, BotMessageRegistry, WakeupConfig, WakeupPolicy


agent_plugin = require("plugins.agent")


@dataclass(frozen=True, slots=True)
class _Wakeup:
    config: WakeupConfig
    policy: WakeupPolicy
    registry: BotMessageRegistry
    allowed_groups: frozenset[int]


_dedup: MessageDeduplicator | None = None
_group_context: GroupContextManager | None = None
_context_cleanup: asyncio.Task[None] | None = None
_wakeup: _Wakeup | None = None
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


def _log_bot_message(event: BotMessageEvent) -> None:
    key = event.key
    logger.info(
        "bot_message event={} chat_ref={} cache_size={} turn_id={}",
        event.kind, _chat_ref(key.platform, key.bot_id, "group", key.chat_id),
        event.cache_size, event.turn_id or "none",
    )


def _load_wakeup(settings: Mapping[str, str | None], local_groups: frozenset[int]) -> _Wakeup | None:
    try:
        config = WakeupConfig.from_settings(settings)
    except SocialConfigurationError as error:
        logger.warning("wakeup_startup status=configuration_error reason={}", error)
        return None
    if not config.enabled:
        logger.info("wakeup_startup status=disabled")
        return None
    allowed_groups = local_groups & config.transfer_group_allowlist
    if not allowed_groups:
        logger.info("wakeup_startup status=empty_transfer_allowlist")
        return None
    if not (config.mention or config.reply):
        logger.info("wakeup_startup status=no_rules")
        return None
    registry = BotMessageRegistry(
        ttl=config.bot_message_ttl, max_entries=config.bot_message_max_entries, on_event=_log_bot_message,
    )
    logger.info("wakeup_startup status=enabled allowed_groups={}", len(allowed_groups))
    return _Wakeup(config, WakeupPolicy(mention=config.mention, reply=config.reply), registry, allowed_groups)


async def _prune_group_context(
    context: GroupContextManager, registry: BotMessageRegistry | None, interval: float,
) -> None:
    while True:
        await asyncio.sleep(interval)
        context.prune()
        if registry is not None:
            registry.prune()


@get_driver().on_startup
async def start_perception() -> None:
    global _dedup, _group_context, _context_cleanup, _wakeup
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
    _wakeup = _load_wakeup(settings, config.group_allowlist)
    registry = None
    ttl = context_config.message_ttl
    if _wakeup is not None:
        registry = _wakeup.registry
        ttl = min(ttl, _wakeup.config.bot_message_ttl)
        agent_plugin.set_reply_registry(registry, _wakeup.allowed_groups)
    interval = min(30.0, max(0.1, ttl))
    _context_cleanup = asyncio.create_task(
        _prune_group_context(_group_context, registry, interval), name="chatbot-group-context-cleanup",
    )
    logger.info("group_context_startup status=enabled")


@get_driver().on_shutdown
async def stop_perception() -> None:
    global _dedup, _group_context, _context_cleanup, _wakeup
    context, cleanup, wakeup = _group_context, _context_cleanup, _wakeup
    _dedup = None
    _group_context = None
    _context_cleanup = None
    _wakeup = None
    agent_plugin.set_reply_registry(None)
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
        if wakeup is not None:
            wakeup.registry.clear()


async def is_perceptible(bot: Bot, event: GroupMessageEvent) -> bool:
    return (
        _dedup is not None
        and isinstance(bot.adapter, Adapter)
        and bot.adapter.allows_perception(bot, event)
    )


social_message = on_message(rule=is_perceptible, priority=20, block=False)


def _log_wakeup(request: AgentRequest, chat_ref: str, source: str, reason: str) -> None:
    context = request.social_context
    logger.info(
        "social_wakeup turn_id={} chat_ref={} source={} reason={} revision={} "
        "context_messages={} context_chars={} context_bytes={}",
        request.turn_id, chat_ref, source, reason, context.revision if context else 0,
        context.message_count if context else 0, context.char_count if context else 0,
        context.serialized_bytes if context else 0,
    )


async def _maybe_wake(
    bot: Bot, event: GroupMessageEvent, message: NormalizedMessage,
    context: GroupContextManager, wakeup: _Wakeup, *, stored: bool, chat_ref: str,
) -> None:
    session = SessionKey(message.platform, message.bot_id, "group", message.chat_id, message.sender_id)
    request = AgentRequest(session, message.text.strip())
    if message.chat_id not in wakeup.allowed_groups:
        _log_wakeup(request, chat_ref, "none", "transfer_not_allowed")
        return

    decision = wakeup.policy.evaluate(message, wakeup.registry)
    if decision.source == "none":
        _log_wakeup(request, chat_ref, decision.source, decision.reason)
        return
    if not stored:
        _log_wakeup(request, chat_ref, decision.source, "context_not_stored")
        return
    if not request.task or len(request.task) > MAX_TASK_CHARS:
        reason = "empty_task" if not request.task else "task_too_long"
        _log_wakeup(request, chat_ref, decision.source, reason)
        return
    service = agent_plugin.get_agent_service()
    if service is None:
        _log_wakeup(request, chat_ref, decision.source, "agent_unavailable")
        return
    snapshot = context.snapshot(GroupKey(message.platform, message.bot_id, message.chat_id))
    if snapshot is None:
        _log_wakeup(request, chat_ref, decision.source, "context_unavailable")
        return
    try:
        model_context = build_social_context(
            snapshot, message, max_messages=wakeup.config.max_context_messages,
            max_chars=wakeup.config.max_context_chars, reference=decision.reference,
        )
    except ValueError:
        _log_wakeup(request, chat_ref, decision.source, "context_invalid")
        return

    request = replace(request, social_context=model_context)
    _log_wakeup(request, chat_ref, decision.source, "dispatched")
    await agent_plugin.run_agent_request(bot, event, service, request, source="wakeup")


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
    if accepted and (context := _group_context) is not None:
        stored = context.append(message)
        if (wakeup := _wakeup) is not None:
            await _maybe_wake(bot, event, message, context, wakeup, stored=stored, chat_ref=chat_ref)
