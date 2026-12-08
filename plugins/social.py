import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from hashlib import blake2s
from secrets import token_bytes
from time import monotonic

from nonebot import get_adapters, get_driver, on_message, require
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.adapters.onebot.v11.event import Sender
from nonebot.adapters.onebot.v11.exception import ActionFailed, ApiNotAvailable
from nonebot.log import logger

from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import LLMConfigurationError
from chatbot.agent.llm_client import OpenAICompatibleClient
from chatbot.agent.service import AgentRequest, MAX_TASK_CHARS
from chatbot.agent.session import SessionKey
from chatbot.action_gate import ActiveConfig
from chatbot.buffer_runtime import BufferScheduler
from chatbot.decision_runtime import DecisionRecord, ShadowRuntime
from chatbot.group_context import GroupContextConfig, GroupContextEvent, GroupContextManager, GroupContextSnapshot, GroupKey
from chatbot.message_buffer import BufferedMessage, BufferUpdate, FrozenBatch, MessageBufferConfig
from chatbot.onebot import Adapter, ConfirmedMessageData, delivery_timeout
from chatbot.onebot_message import exceeds_text_limit, mentions_current_bot, normalize_onebot_message
from chatbot.perception import (
    MessageDeduplicator, NormalizedMessage, SocialConfig, SocialConfigurationError, load_social_settings,
)
from chatbot.social_context import build_buffered_context, build_social_context
from chatbot.social_action_runtime import ActionRecord, ActiveRuntime, DeliveryStatus
from chatbot.social_decision import DecisionConfig
from chatbot.social_gate import SocialCandidate, SocialGate, SocialGateConfig
from chatbot.social_reply import REPLY_MAX_OUTPUT_TOKENS, SocialReplyGenerator
from chatbot.wakeup import BotMessageEvent, BotMessageRegistry, WakeupConfig, WakeupDecision, WakeupPolicy


agent_plugin = require("plugins.agent")


@dataclass(frozen=True, slots=True)
class _Wakeup:
    config: WakeupConfig
    policy: WakeupPolicy
    registry: BotMessageRegistry
    allowed_groups: frozenset[int]


@dataclass(slots=True)
class _GateRuntime:
    gate: SocialGate
    allowed_groups: frozenset[int]
    next_rejection_log: dict[str, float]


_GATE_LOGGED_REJECTIONS = frozenset({
    "pending_task", "agent_busy", "duplicate", "cooldown",
    "group_rate_limited", "global_rate_limited", "capacity_exceeded",
})
_GATE_REJECTION_LOG_INTERVAL = 30.0

_dedup: MessageDeduplicator | None = None
_group_context: GroupContextManager | None = None
_context_cleanup: asyncio.Task[None] | None = None
_wakeup: _Wakeup | None = None
_buffer: BufferScheduler | None = None
_gate: _GateRuntime | None = None
_social_runtime: ShadowRuntime | None = None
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
    if not config.mention:
        logger.info("wakeup_startup status=no_rules")
        return None
    registry = BotMessageRegistry(
        ttl=config.bot_message_ttl, max_entries=config.bot_message_max_entries, on_event=_log_bot_message,
    )
    logger.info("wakeup_startup status=enabled allowed_groups={}", len(allowed_groups))
    return _Wakeup(config, WakeupPolicy(mention=config.mention, reply=config.reply), registry, allowed_groups)


def _log_buffer(update: BufferUpdate, key: GroupKey | None, *, turn_id: str = "none") -> None:
    turn = update.turn
    chat_ref = _chat_ref(key.platform, key.bot_id, "group", key.chat_id) if key is not None else "none"
    waited = asyncio.get_running_loop().time() - turn.created_at if turn is not None else 0.0
    logger.info(
        "pending_turn status={} pending_turn_id={} turn_id={} chat_ref={} source={} "
        "messages={} chars={} waited={:.3f} reason={}",
        update.status, turn.pending_turn_id if turn is not None else "none", turn_id, chat_ref,
        turn.source if turn is not None else "none", len(turn.messages) if turn is not None else 0,
        turn.char_count if turn is not None else 0, waited, update.reason,
    )


def _load_buffer(
    settings: Mapping[str, str | None], context: GroupContextManager,
) -> BufferScheduler | None:
    try:
        config = MessageBufferConfig.from_settings(settings)
    except SocialConfigurationError as error:
        logger.warning("social_buffer_startup status=configuration_error reason={}", error)
        return None
    if not config.enabled:
        logger.info("social_buffer_startup status=disabled")
        return None
    logger.info("social_buffer_startup status=enabled")
    return BufferScheduler(config, snapshot=context.snapshot, dispatch=_dispatch_buffer, on_update=_log_buffer)


def _cancel_buffered_turn(session: SessionKey) -> None:
    if _buffer is not None and session.chat_type == "group":
        _buffer.cancel(GroupKey(session.platform, session.bot_id, session.chat_id), session.user_id)


def _load_gate(settings: Mapping[str, str | None], local_groups: frozenset[int]) -> _GateRuntime | None:
    try:
        config = SocialGateConfig.from_settings(settings)
    except SocialConfigurationError as error:
        logger.warning("social_gate_startup status=configuration_error reason={}", error)
        return None
    if not config.enabled:
        logger.info("social_gate_startup status=disabled")
        return None
    allowed_groups = local_groups & config.group_allowlist
    if not allowed_groups:
        logger.info("social_gate_startup status=empty_allowlist")
        return None
    logger.info("social_gate_startup status=enabled allowed_groups={}", len(allowed_groups))
    return _GateRuntime(SocialGate(config), allowed_groups, {})


def _log_decision(record: DecisionRecord) -> None:
    key, decision, usage = record.key, record.decision, record.usage
    logger.info(
        "social_decision status={} decision_id={} chat_ref={} rule={} revision={} "
        "context_messages={} context_chars={} context_bytes={} model_calls={} latency={:.3f} "
        "prompt_tokens={} completion_tokens={} total_tokens={} valid={} action={} reason={} inflight={}",
        record.status, record.decision_id, _chat_ref(key.platform, key.bot_id, "group", key.chat_id),
        record.rule, record.revision, record.messages, record.chars, record.payload_bytes,
        record.model_calls, record.latency, usage.prompt_tokens if usage else "none",
        usage.completion_tokens if usage else "none", usage.total_tokens if usage else "none",
        decision is not None, decision.action if decision else "none", decision.reason if decision else "none",
        record.inflight,
    )


def _decision_conflict(key: GroupKey, *, include_scheduled: bool = False) -> bool:
    service = agent_plugin.get_agent_service()
    buffer = _buffer
    return (
        (buffer is not None and (buffer.has_waiting(key) if include_scheduled else buffer.has_pending(key)))
        or (service is not None and service.is_chat_active(
            SessionKey(key.platform, key.bot_id, "group", key.chat_id, 0)
        ))
    )


def _log_action(record: ActionRecord) -> None:
    key, gate, usage = record.key, record.gate, record.reply_usage
    logger.info(
        "social_action status={} decision_id={} social_action_id={} chat_ref={} rule={} revision={} "
        "gate={} cooldown_remaining={:.3f} group_used={} global_used={} tracked_groups={} "
        "reply_status={} reply_calls={} reply_latency={:.3f} reply_chars={} "
        "prompt_tokens={} completion_tokens={} total_tokens={} attempted={} interruption={}",
        record.status, record.decision_id, record.social_action_id,
        _chat_ref(key.platform, key.bot_id, "group", key.chat_id), record.rule, record.revision,
        gate.reason if gate else "none", gate.cooldown_remaining if gate else 0.0,
        gate.group_used if gate else 0, gate.global_used if gate else 0, gate.tracked_groups if gate else 0,
        record.reply_status or "none", record.reply_calls, record.reply_latency, record.reply_chars,
        usage.prompt_tokens if usage else "none", usage.completion_tokens if usage else "none",
        usage.total_tokens if usage else "none", record.attempted, record.interruption or "none",
    )


async def _send_active(
    adapter: Adapter, key: GroupKey, text: str, admit: Callable[[], bool],
) -> DeliveryStatus:
    bot = adapter.bots.get(key.bot_id)
    if not isinstance(bot, Bot):
        return DeliveryStatus.CANCELLED
    try:
        async with asyncio.timeout(delivery_timeout(adapter.config.api_timeout)):
            receipt = await adapter.send_social_text(bot, key.chat_id, text, admit)
    except (ActionFailed, ApiNotAvailable):
        return DeliveryStatus.FAILED
    except Exception:
        return DeliveryStatus.UNCERTAIN
    if isinstance(receipt, ConfirmedMessageData) and type(receipt.get("message_id")) is int:
        return DeliveryStatus.OK
    return DeliveryStatus.UNCERTAIN


async def _load_social_runtime(
    settings: Mapping[str, str | None], adapter: Adapter, context: GroupContextManager, gate: _GateRuntime | None,
) -> ShadowRuntime | None:
    client = None
    try:
        config = DecisionConfig.from_settings(settings)
        if config.mode == "off":
            logger.info("social_decision_startup status=disabled")
            return None
        if gate is None:
            logger.info("social_decision_startup status=gate_inactive")
            return None
        decision_groups = gate.allowed_groups & config.transfer_group_allowlist
        if not decision_groups:
            logger.info("social_decision_startup status=empty_transfer_allowlist")
            return None
        active = ActiveConfig.from_settings(settings) if config.mode == "active" else None
        if active is not None:
            decision_groups &= active.group_allowlist
            if not decision_groups:
                logger.info("social_decision_startup status=empty_active_allowlist")
                return None
        model = AgentConfig.from_env(prefer_file_model=True)
        if not model.enabled:
            logger.info("social_decision_startup status=model_inactive")
            return None
        client = OpenAICompatibleClient(
            replace(model, timeout=config.timeout_seconds, max_retries=0),
            classification_max_tokens=config.max_output_tokens,
        )
        reply = None if active is None else SocialReplyGenerator(
            OpenAICompatibleClient(
                replace(model, timeout=active.reply_timeout_seconds, max_retries=0),
                classification_max_tokens=REPLY_MAX_OUTPUT_TOKENS,
            ),
            max_reply_chars=active.max_reply_chars, timeout_seconds=active.reply_timeout_seconds,
        )
    except (SocialConfigurationError, LLMConfigurationError) as error:
        logger.warning("social_decision_startup status=configuration_error reason={}", error)
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                logger.warning("social_decision_shutdown status=close_failed")
        return None

    def authorized(key: GroupKey) -> bool:
        local = adapter.social_config
        return (
            _group_context is context and _gate is gate and key.platform == "qq"
            and key.bot_id in adapter.bots and local.enabled
            and key.chat_id in local.group_allowlist and key.chat_id in decision_groups
        )

    if active is None:
        runtime = ShadowRuntime(
            config, client, snapshot=context.snapshot, authorized=authorized,
            conflicting=_decision_conflict, on_result=_log_decision,
        )
    else:
        assert reply is not None
        runtime = ActiveRuntime(
            config, client, active=active, reply=reply, send=partial(_send_active, adapter),
            on_action=_log_action, snapshot=context.snapshot, authorized=authorized,
            conflicting=partial(_decision_conflict, include_scheduled=True), on_result=_log_decision,
        )

    def begin_priority(bot: Bot, event: GroupMessageEvent) -> Callable[[], None] | None:
        key = GroupKey("qq", bot.self_id, event.group_id)
        if authorized(key):
            runtime.begin_explicit(key)
            return partial(runtime.end_explicit, key)
        return None

    adapter.begin_social_priority = begin_priority
    logger.info("social_decision_startup status={} allowed_groups={}", config.mode, len(decision_groups))
    return runtime


async def _prune_group_context(
    context: GroupContextManager, registry: BotMessageRegistry | None, interval: float,
    gate: _GateRuntime | None = None,
    social_runtime: ShadowRuntime | None = None,
) -> None:
    while True:
        await asyncio.sleep(interval)
        context.prune()
        if registry is not None:
            registry.prune()
        if gate is not None:
            gate.gate.prune()
        if social_runtime is not None:
            social_runtime.prune()


@get_driver().on_startup
async def start_perception() -> None:
    global _dedup, _group_context, _context_cleanup, _wakeup, _buffer, _gate, _social_runtime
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
    _gate = _load_gate(settings, config.group_allowlist)
    _social_runtime = await _load_social_runtime(settings, adapter, _group_context, _gate)
    _wakeup = _load_wakeup(settings, config.group_allowlist)
    registry = None
    ttl = context_config.message_ttl
    if _wakeup is not None:
        registry = _wakeup.registry
        ttl = min(ttl, _wakeup.config.bot_message_ttl)
        agent_plugin.set_reply_registry(registry, _wakeup.allowed_groups)
        _buffer = _load_buffer(settings, _group_context)
        if _buffer is not None:
            agent_plugin.set_pending_turn_canceller(_cancel_buffered_turn)
    interval = min(30.0, max(0.1, ttl))
    _context_cleanup = asyncio.create_task(
        _prune_group_context(_group_context, registry, interval, _gate, _social_runtime),
        name="chatbot-group-context-cleanup",
    )
    logger.info("group_context_startup status=enabled")


@get_driver().on_shutdown
async def stop_perception() -> None:
    global _dedup, _group_context, _context_cleanup, _wakeup, _buffer, _gate, _social_runtime
    context, cleanup, wakeup, buffer, gate = _group_context, _context_cleanup, _wakeup, _buffer, _gate
    social_runtime, _social_runtime = _social_runtime, None
    _dedup = None
    _group_context = None
    _context_cleanup = None
    _wakeup = None
    _buffer = None
    _gate = None
    agent_plugin.set_reply_registry(None)
    agent_plugin.set_pending_turn_canceller(None)
    adapter = get_adapters().get(Adapter.get_name())
    if isinstance(adapter, Adapter):
        adapter.begin_social_priority = None
        adapter.social_config = SocialConfig()

    try:
        if cleanup is not None:
            cleanup.cancel()
        if social_runtime is not None:
            try:
                await social_runtime.aclose()
            except Exception:
                logger.warning("social_decision_shutdown status=close_failed")
        if buffer is not None:
            await buffer.aclose()
        if cleanup is not None:
            await asyncio.gather(cleanup, return_exceptions=True)
    finally:
        if context is not None:
            context.clear()
        if wakeup is not None:
            wakeup.registry.clear()
        if gate is not None:
            gate.gate.clear()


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


def _wakeup_decision(event: GroupMessageEvent, message: NormalizedMessage, wakeup: _Wakeup) -> WakeupDecision:
    if message.bot_id in message.mentions and not mentions_current_bot(event, message.bot_id):
        return WakeupDecision("none", "mention_required")
    return wakeup.policy.evaluate(message, wakeup.registry)


async def _maybe_wake(
    bot: Bot, event: GroupMessageEvent, message: NormalizedMessage,
    context: GroupContextManager, wakeup: _Wakeup, *, stored: bool, chat_ref: str,
) -> None:
    session = SessionKey(message.platform, message.bot_id, "group", message.chat_id, message.sender_id)
    request = AgentRequest(session, message.text.strip())
    if message.chat_id not in wakeup.allowed_groups:
        _log_wakeup(request, chat_ref, "none", "transfer_not_allowed")
        return

    decision = _wakeup_decision(event, message, wakeup)
    if decision.source == "none":
        _log_wakeup(request, chat_ref, decision.source, decision.reason)
        return
    if not stored:
        _log_wakeup(request, chat_ref, decision.source, "context_not_stored")
        return
    limit = bot.adapter.social_config.max_message_chars
    if len(request.task) > MAX_TASK_CHARS or (len(message.text) == limit and exceeds_text_limit(event, limit)):
        _log_wakeup(request, chat_ref, decision.source, "task_too_long")
        return
    if not request.task:
        _log_wakeup(request, chat_ref, decision.source, "empty_task")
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


async def _collect_buffer(
    buffer: BufferScheduler, bot: Bot, event: GroupMessageEvent, message: NormalizedMessage,
    context: GroupContextManager, wakeup: _Wakeup, *, chat_ref: str,
) -> None:
    if message.chat_id not in wakeup.allowed_groups:
        return
    service = agent_plugin.get_agent_service()
    if service is None:
        return

    key = GroupKey(message.platform, message.bot_id, message.chat_id)
    decision = _wakeup_decision(event, message, wakeup)
    source = "mention" if decision.source == "mention" else None
    if source is None and not buffer.has_pending(key):
        return
    if source is not None and service.is_chat_active(
        SessionKey(message.platform, message.bot_id, "group", message.chat_id, message.sender_id)
    ):
        # Use the existing turn admission and busy reply while a request owns the group.
        await _maybe_wake(bot, event, message, context, wakeup, stored=True, chat_ref=chat_ref)
        return

    reference = decision.reference
    if source is None and wakeup.config.reply and message.reply_to is not None:
        reference = wakeup.registry.lookup(key, message.reply_to)
    limit = bot.adapter.social_config.max_message_chars
    truncated = len(message.text) == limit and exceeds_text_limit(event, limit)
    buffer.offer(BufferedMessage(message, reference, text_truncated=truncated), source=source)


async def _dispatch_buffer(batch: FrozenBatch, snapshot: GroupContextSnapshot) -> None:
    turn = batch.turn
    key, wakeup = turn.key, _wakeup
    adapter = get_adapters().get(Adapter.get_name())
    if (
        wakeup is None or _group_context is None or not isinstance(adapter, Adapter)
        or not adapter.social_config.enabled or key.chat_id not in adapter.social_config.group_allowlist
        or not wakeup.config.enabled or not wakeup.config.mention
        or key.chat_id not in wakeup.allowed_groups or key.chat_id not in wakeup.config.transfer_group_allowlist
    ):
        _log_buffer(BufferUpdate("discarded", "authorization_inactive", turn), key)
        return
    service = agent_plugin.get_agent_service()
    bot = adapter.bots.get(key.bot_id)
    if service is None or not isinstance(bot, Bot):
        _log_buffer(BufferUpdate("discarded", "agent_or_bot_unavailable", turn), key)
        return
    if any(
        not wakeup.config.reply or wakeup.registry.lookup(key, reference.message_id) is not reference
        for part in (turn.trigger, *turn.messages) if (reference := part.reference) is not None
    ):
        _log_buffer(BufferUpdate("discarded", "reference_invalid", turn), key)
        return
    try:
        model_context = build_buffered_context(
            snapshot, batch, max_messages=wakeup.config.max_context_messages,
            max_chars=wakeup.config.max_context_chars,
        )
    except ValueError:
        _log_buffer(BufferUpdate("discarded", "context_invalid", turn), key)
        return

    session = SessionKey(key.platform, key.bot_id, "group", key.chat_id, turn.sender_id)
    request = AgentRequest(session, batch.task, social_context=model_context)
    # Retain only routing identity for delayed replies, not the incoming OneBot event.
    event = GroupMessageEvent(
        time=turn.trigger.message.timestamp, self_id=int(key.bot_id), post_type="message",
        sub_type="normal", message_type="group", group_id=key.chat_id, user_id=turn.sender_id,
        message_id=turn.trigger.message.message_id, message=Message(),
        original_message=Message(), raw_message="", font=0, sender=Sender(user_id=turn.sender_id),
    )
    _log_buffer(BufferUpdate("dispatched", batch.reason, turn), key, turn_id=request.turn_id)
    _log_wakeup(request, _chat_ref(key.platform, key.bot_id, "group", key.chat_id), turn.source, "dispatched")
    await agent_plugin.run_agent_request(bot, event, service, request, source="wakeup")


def _evaluate_gate(
    runtime: _GateRuntime, message: NormalizedMessage, config: SocialConfig, *,
    revision: int, pending_task: bool, chat_ref: str,
) -> SocialCandidate | None:
    service = agent_plugin.get_agent_service()
    session = SessionKey(message.platform, message.bot_id, "group", message.chat_id, message.sender_id)
    decision = runtime.gate.evaluate(
        message,
        locally_authorized=config.enabled and message.chat_id in config.group_allowlist,
        context_revision=revision,
        pending_task=pending_task,
        agent_busy=service is not None and service.is_chat_active(session),
    )
    if not decision.accepted:
        if decision.rule is None or decision.reason not in _GATE_LOGGED_REJECTIONS:
            return None
        now = monotonic()
        if now < runtime.next_rejection_log.get(decision.reason, now):
            return None
        runtime.next_rejection_log[decision.reason] = now + _GATE_REJECTION_LOG_INTERVAL
    logger.info(
        "social_gate status={} chat_ref={} reason={} rule={} cooldown_remaining={:.3f} "
        "group_used={} global_used={} tracked_groups={} revision={}",
        "accepted" if decision.accepted else "rejected", chat_ref, decision.reason, decision.rule,
        decision.cooldown_remaining, decision.group_used, decision.global_used, decision.tracked_groups, revision,
    )
    return decision.candidate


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
    if not accepted or (context := _group_context) is None:
        return

    stored = context.append(message)
    if stored and isinstance(_social_runtime, ActiveRuntime):
        _social_runtime.context_changed(GroupKey(message.platform, message.bot_id, message.chat_id))
    buffer, gate = _buffer, _gate
    revision = None
    pending_task = False
    if (
        stored and gate is not None and not message.mentions and message.reply_to is None
        and "at" not in message.segment_types and "reply" not in message.segment_types
    ):
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        revision = context.revision(key)
        # An offer may freeze or remove the existing window. Its arriving message still belongs to that path.
        pending_task = buffer is not None and buffer.has_waiting(key)

    if (wakeup := _wakeup) is not None:
        if buffer is None:
            await _maybe_wake(bot, event, message, context, wakeup, stored=stored, chat_ref=chat_ref)
        elif stored:
            await _collect_buffer(buffer, bot, event, message, context, wakeup, chat_ref=chat_ref)

    if gate is not None and gate is _gate and revision is not None:
        candidate = _evaluate_gate(
            gate, message, adapter.social_config,
            revision=revision, pending_task=pending_task, chat_ref=chat_ref,
        )
        if candidate is not None and (social_runtime := _social_runtime) is not None:
            limit = adapter.social_config.max_message_chars
            social_runtime.offer(
                candidate, message, truncated=len(message.text) == limit and exceeds_text_limit(event, limit),
            )
