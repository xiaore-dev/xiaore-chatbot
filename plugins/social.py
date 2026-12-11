import asyncio
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from hashlib import blake2s
from json import dumps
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
from chatbot.action_gate import ActiveConfig, ConversationActiveConfig
from chatbot.buffer_runtime import BufferScheduler
from chatbot.continuation import ContinuationConfig, ContinuationEvent, ContinuationStateManager
from chatbot.context_journal import ContextChangeJournal
from chatbot.conversation_decision import ConversationDecisionConfig
from chatbot.decision_runtime import ConversationDecisionRecord, DecisionRecord, ShadowRuntime
from chatbot.freshness_shadow import FreshnessShadow
from chatbot.group_context import GroupContextConfig, GroupContextEvent, GroupContextManager, GroupContextSnapshot, GroupKey
from chatbot.message_buffer import BufferedMessage, BufferUpdate, FrozenBatch, MessageBufferConfig
from chatbot.observation_config import ObservationConfig
from chatbot.observation_runtime import ObservationCandidate, ObservationEvent, ObservationScheduler
from chatbot.onebot import Adapter, ConfirmedMessageData, delivery_timeout
from chatbot.onebot_message import (
    exceeds_text_limit, has_structured_bot_reply, mentions_current_bot, normalize_onebot_message,
)
from chatbot.perception import (
    MessageDeduplicator, NormalizedMessage, SocialConfig, SocialConfigurationError, load_social_settings, read_social_flag,
)
from chatbot.social_context import build_buffered_context, build_social_context
from chatbot.social_action_runtime import ActionRecord, ActiveRuntime, ConfirmedDelivery, DeliveryStatus
from chatbot.social_activity import ActivityMeter, ActivitySnapshot
from chatbot.social_budget import BudgetCheck
from chatbot.social_decision import DecisionConfig
from chatbot.social_gate import CandidatePolicy, SocialCandidate, SocialGate, SocialGateConfig
from chatbot.social_policy import RuntimeBudgetPolicy, RuntimeParticipationConfig, RuntimeTimingPolicy
from chatbot.social_reply import REPLY_MAX_OUTPUT_TOKENS, SocialReplyGenerator
from chatbot.social_telemetry import ParticipationTelemetry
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
_DIRECTED_FOLLOWUP_SECONDS = 15
_DIRECTED_FOLLOWUP = re.compile(
    r"(?:在[吗么嘛]|人呢|回(?:复)?(?:我)?一下(?:呗|吧|呀|啊|嘛)?|回个话|吱一声|理我一下)"
    r"|(?:在[吗么嘛][，,、！!？? ]*){2,4}[\u4e00-\u9fff]{0,4}"
)

_dedup: MessageDeduplicator | None = None
_group_context: GroupContextManager | None = None
_context_cleanup: asyncio.Task[None] | None = None
_wakeup: _Wakeup | None = None
_buffer: BufferScheduler | None = None
_gate: _GateRuntime | None = None
_social_runtime: ShadowRuntime | None = None
_observation: ObservationScheduler | None = None
_activity: ActivityMeter | None = None
_telemetry: ParticipationTelemetry | None = None
_social_mode = "off"
_chat_ref_key = token_bytes(16)


def _chat_ref(platform: str, bot_id: str, chat_type: str, chat_id: int) -> str:
    return blake2s(
        f"{platform}:{bot_id}:{chat_type}:{chat_id}".encode(), key=_chat_ref_key, digest_size=8,
    ).hexdigest()


def _start_participation(settings: Mapping[str, str | None]) -> None:
    global _telemetry, _social_mode
    raw_mode = settings.get("SOCIAL_DECISION_MODE", "off")
    mode = raw_mode.strip() if isinstance(raw_mode, str) else ""
    _social_mode = mode if mode in {"off", "shadow", "active"} else "off"
    try:
        _telemetry = ParticipationTelemetry(
            sink=lambda line: logger.info("{}", line),
            chat_ref=lambda key: _chat_ref(key.platform, key.bot_id, "group", key.chat_id),
        )
    except Exception:
        _telemetry = None
    if _telemetry is not None:
        _telemetry.emit(_social_mode, "group", "runtime", "started", "started")


def _participation_status(path: str, reason: str) -> None:
    if _telemetry is not None:
        _telemetry.emit(_social_mode, path, "runtime", "rejected", reason)


def _participation_inbound(outcome: str, reason: str) -> None:
    if _telemetry is not None:
        _telemetry.count(_social_mode, "group", "inbound", outcome, reason)


def _log_group_context(event: GroupContextEvent) -> None:
    key = event.key
    if event.kind in {"created", "appended"}:
        _participation_inbound("accepted", "stored")
    elif event.kind in {"duplicate", "rejected"}:
        _participation_inbound("rejected", "duplicate" if event.kind == "duplicate" else "context_rejected")
    log = logger.debug if event.kind in {"appended", "duplicate"} else logger.info
    log(
        "group_context event={} chat_ref={} cache_groups={} messages={} chars={} "
        "expired={} revision={} reference={}",
        event.kind, _chat_ref(key.platform, key.bot_id, "group", key.chat_id), event.groups,
        event.messages, event.chars, event.expired, event.revision, event.reference,
    )
    if event.kind in {"evicted", "cleared", "expired"} and not event.messages:
        if _observation is not None:
            _observation.cancel(key, "stale_context")
        if isinstance(_social_runtime, ActiveRuntime):
            _social_runtime.cancel_continuation(key, "stale_context")


class _ObservationLog:
    """Log every candidate and sample other events by outcome, never by group or sender."""

    def __init__(self, on_candidate: Callable[[ObservationCandidate], None] | None = None) -> None:
        self._sampled: dict[tuple[str, str], float] = {}
        self._counts: Counter[tuple[str, str]] = Counter()
        self._on_candidate = on_candidate

    def __call__(self, event: ObservationEvent) -> None:
        self._observe(event)
        if event.plan is not None and event.status in ("created", "candidate", "discarded", "cancelled"):
            plan = event.plan
            timing = plan.timing
            key = event.key
            logger.info(
                "social_timing chat_ref={} batch_id={} candidate_id={} status={} outcome_reason={} "
                "profile={} activity_level={} timing_reason={} adaptive={} min_messages={} quiet_seconds={} "
                "max_wait_seconds={} cooldown_seconds={} session={} ts={:.6f} mode={}",
                _chat_ref(key.platform, key.bot_id, "group", key.chat_id), event.batch_id,
                event.candidate.candidate_id if event.candidate else "none", event.status, event.reason,
                plan.profile or "none", plan.activity_level or "none", plan.reason, plan.adaptive,
                timing.min_messages, timing.quiet_seconds, timing.max_wait_seconds, timing.cooldown_seconds,
                *_policy_correlation(), _social_mode,
            )
        kind = event.status, event.reason
        now = monotonic()
        self._counts[kind] = min(self._counts[kind] + 1, 2**31 - 1)
        if event.candidate is None and now < self._sampled.get(kind, now):
            return
        self._sampled[kind] = now + 30
        key = event.key
        candidate = event.candidate
        logger.info(
            "social_observation status={} reason={} chat_ref={} candidate_id={} message_count={} "
            "distinct_speaker_count={} waited={:.3f} pending_groups={} group_used={} global_used={} "
            "budget_groups={} count_since_log={}",
            event.status, event.reason, _chat_ref(key.platform, key.bot_id, "group", key.chat_id),
            candidate.candidate_id if candidate else "none", event.message_count, event.distinct_speaker_count,
            event.waited_seconds, event.pending_groups, event.group_used, event.global_used, event.budget_groups,
            self._counts.pop(kind),
        )
        if candidate is not None and self._on_candidate is not None:
            self._on_candidate(candidate)

    def _observe(self, event: ObservationEvent) -> None:
        telemetry = _telemetry
        if telemetry is None:
            return
        mode, path = _social_mode, "general_conversation"
        if event.status in ("created", "merged"):
            telemetry.count(mode, path, "local_gate", "accepted", event.reason)
            telemetry.count(mode, path, "batch", event.status, event.reason)
            return
        if event.status == "rejected":
            telemetry.count(mode, path, "local_gate", "rejected", event.reason)
            return
        candidate_id = event.candidate.candidate_id if event.candidate else None
        outcome = "closed" if event.status == "candidate" else event.status
        telemetry.emit(
            mode, path, "batch", outcome, event.reason,
            key=event.key, candidate_id=candidate_id, timings_ms={"batch_wait": event.waited_seconds * 1000},
        )
        if candidate_id is not None:
            telemetry.emit(mode, path, "candidate", "created", event.reason, key=event.key, candidate_id=candidate_id)
            if self._on_candidate is None:
                telemetry.emit(
                    mode, path, "final", "local_only", "mode_limited" if mode == "off" else "runtime_unavailable",
                    key=event.key, candidate_id=candidate_id,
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
        _participation_status("open_request", "configuration_error")
        logger.warning("social_gate_startup status=configuration_error reason={}", error)
        return None
    if not config.enabled:
        _participation_status("open_request", "disabled")
        logger.info("social_gate_startup status=disabled")
        return None
    allowed_groups = local_groups & config.group_allowlist
    if not allowed_groups:
        _participation_status("open_request", "unauthorized")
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


def _log_conversation_decision(record: ConversationDecisionRecord) -> None:
    key, decision, usage = record.key, record.decision, record.usage
    logger.info(
        "social_conversation status={} mode={} candidate_id={} decision_id={} chat_ref={} "
        "revision={} context_messages={} context_chars={} context_bytes={} model_calls={} latency={:.3f} "
        "prompt_tokens={} completion_tokens={} total_tokens={} "
        "model_status={} valid={} action={} reason={} targets={} inflight={} group_used={} global_used={} "
        "candidate_type={} conversation_id={}",
        record.status, record.mode, record.candidate_id, record.decision_id,
        _chat_ref(key.platform, key.bot_id, "group", key.chat_id), record.revision,
        record.messages, record.chars, record.payload_bytes, record.model_calls, record.latency,
        usage.prompt_tokens if usage else "none", usage.completion_tokens if usage else "none",
        usage.total_tokens if usage else "none", record.model_status or "none",
        decision is not None, decision.action if decision else "none", decision.reason if decision else "none",
        ",".join(decision.target_message_ids) if decision and decision.target_message_ids else "none",
        record.inflight, record.group_used, record.global_used, record.candidate_type, record.conversation_id or "none",
    )


def _decision_conflict(key: GroupKey, *, include_scheduled: bool = False) -> bool:
    service = agent_plugin.get_agent_service()
    buffer = _buffer
    return (
        (buffer is not None and (buffer.has_waiting(key) if include_scheduled else buffer.has_pending(key)))
        or (service is not None and service.has_chat_work(
            SessionKey(key.platform, key.bot_id, "group", key.chat_id, 0)
        ))
    )


def _log_action(record: ActionRecord) -> None:
    key, gate, usage = record.key, record.gate, record.reply_usage
    prefix, extra = "social_action", ""
    if record.candidate_id is not None:
        prefix = "social_conversation_action"
        extra = (
            f" mode=active candidate_id={record.candidate_id} total_elapsed={record.elapsed:.3f}"
            f" model_calls={record.classification_calls + record.reply_calls}"
        )
    if record.conversation_id is not None:
        extra += f" conversation_id={record.conversation_id}"
    logger.info(
        "{} status={} decision_id={} social_action_id={} chat_ref={} rule={} revision={} "
        "gate={} cooldown_remaining={:.3f} group_used={} global_used={} tracked_groups={} "
        "reply_status={} reply_calls={} reply_latency={:.3f} reply_chars={} "
        "prompt_tokens={} completion_tokens={} total_tokens={} attempted={} interruption={}{}",
        prefix, record.status, record.decision_id, record.social_action_id,
        _chat_ref(key.platform, key.bot_id, "group", key.chat_id), record.rule, record.revision,
        gate.reason if gate else "none", gate.cooldown_remaining if gate else 0.0,
        gate.group_used if gate else 0, gate.global_used if gate else 0, gate.tracked_groups if gate else 0,
        record.reply_status or "none", record.reply_calls, record.reply_latency, record.reply_chars,
        usage.prompt_tokens if usage else "none", usage.completion_tokens if usage else "none",
        usage.total_tokens if usage else "none", record.attempted, record.interruption or "none", extra,
    )


async def _send_active(
    adapter: Adapter, key: GroupKey, text: str, admit: Callable[[], bool],
) -> DeliveryStatus | ConfirmedDelivery:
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
        return ConfirmedDelivery(receipt["message_id"])
    return DeliveryStatus.UNCERTAIN


def _conversation_settings(
    settings: Mapping[str, str | None], decision: DecisionConfig, local_groups: frozenset[int],
) -> tuple[ConversationDecisionConfig | None, frozenset[int]]:
    try:
        config = ConversationDecisionConfig.from_settings(settings)
        if not config.enabled:
            _participation_status("general_conversation", "disabled")
            logger.info("social_conversation_startup status=disabled")
            return None, frozenset()
        if decision.mode == "off":
            _participation_status("general_conversation", "mode_limited")
            logger.info("social_conversation_startup status=mode_limited mode={}", decision.mode)
            return None, frozenset()
        observation = ObservationConfig.from_settings(settings)
    except SocialConfigurationError as error:
        _participation_status("general_conversation", "configuration_error")
        logger.warning("social_conversation_startup status=configuration_error reason={}", error)
        return None, frozenset()
    if not observation.enabled:
        _participation_status("general_conversation", "disabled")
        logger.info("social_conversation_startup status=observation_inactive")
        return None, frozenset()
    groups = local_groups & observation.group_allowlist & decision.transfer_group_allowlist & config.transfer_group_allowlist
    if not groups:
        _participation_status("general_conversation", "unauthorized")
        logger.info("social_conversation_startup status=empty_transfer_allowlist")
    return config, groups


def _conversation_active_settings(
    settings: Mapping[str, str | None], groups: frozenset[int], legacy_groups: frozenset[int],
) -> tuple[ConversationActiveConfig | None, frozenset[int]]:
    if not groups:
        return None, frozenset()
    try:
        active = ConversationActiveConfig.from_settings(settings)
    except SocialConfigurationError as error:
        _participation_status("general_conversation", "configuration_error")
        logger.warning("social_conversation_startup status=configuration_error reason={}", error)
        return None, frozenset()
    if not active.enabled:
        _participation_status("general_conversation", "disabled")
        logger.info("social_conversation_startup status=active_disabled mode=active")
        return None, frozenset()
    groups &= legacy_groups
    if not groups:
        _participation_status("general_conversation", "unauthorized")
        logger.info("social_conversation_startup status=legacy_active_inactive mode=active")
        return None, frozenset()
    groups &= active.reply_transfer_group_allowlist
    if not groups:
        _participation_status("general_conversation", "unauthorized")
        logger.info("social_conversation_startup status=empty_reply_transfer_allowlist mode=active")
        return None, frozenset()
    groups &= active.group_allowlist
    if not groups:
        _participation_status("general_conversation", "unauthorized")
        logger.info("social_conversation_startup status=empty_active_allowlist mode=active")
        return None, frozenset()
    return active, groups


def _load_continuation(
    settings: Mapping[str, str | None], groups: frozenset[int], authorized: Callable[[GroupKey], bool],
) -> ContinuationStateManager | None:
    try:
        config = ContinuationConfig.from_settings(settings)
    except SocialConfigurationError as error:
        _participation_status("conversation_continuation", "configuration_error")
        logger.warning("social_continuation_startup status=configuration_error reason={}", error)
        return None
    if not config.enabled:
        _participation_status("conversation_continuation", "disabled")
        logger.info("social_continuation_startup status=disabled")
        return None
    groups &= config.allowed_groups
    if not groups:
        _participation_status("conversation_continuation", "unauthorized")
        logger.info("social_continuation_startup status=empty_allowlist")
        return None
    logger.info("social_continuation_startup status=enabled allowed_groups={}", len(groups))
    next_rejection_log: dict[str, float] = {}
    telemetry = _telemetry
    mode, path = _social_mode, "conversation_continuation"
    if telemetry is not None:
        telemetry.emit(mode, path, "runtime", "started", "started")

    def log_event(event: ContinuationEvent) -> None:
        if telemetry is not None:
            if event.kind == "candidate":
                telemetry.count(mode, path, "local_gate", "accepted", event.reason)
                telemetry.emit(
                    mode, path, "candidate", "created", event.reason, key=event.key,
                    conversation_id=event.conversation_id, candidate_id=event.candidate_id,
                )
            elif event.kind != "rejected" or event.reason in {"capacity", "duplicate_receipt", "receipt_capacity"}:
                telemetry.emit(
                    mode, path, "window", event.kind, event.reason, key=event.key,
                    conversation_id=event.conversation_id if event.conversation_id != "none" else None,
                    candidate_id=event.candidate_id,
                )
        if event.kind == "rejected":
            now = monotonic()
            if now < next_rejection_log.get(event.reason, now):
                return
            next_rejection_log[event.reason] = now + _GATE_REJECTION_LOG_INTERVAL
        key = event.key
        logger.info(
            "social_continuation status={} reason={} chat_ref={} conversation_id={} candidate_id={} "
            "turns={} evaluations={} send_attempts={} remaining={:.3f} quoted={}",
            event.kind, event.reason, _chat_ref(key.platform, key.bot_id, "group", key.chat_id),
            event.conversation_id or "none", event.candidate_id or "none",
            event.successful_turns, event.evaluations, event.send_attempts, event.remaining_seconds, event.quoted,
        )

    return ContinuationStateManager(
        config, authorized=lambda key: key.chat_id in groups and authorized(key), on_event=log_event,
        on_rejection=(
            (lambda reason: telemetry.count(mode, path, "local_gate", "rejected", reason))
            if telemetry is not None else None
        ),
    )


def _policy_correlation() -> tuple[str, float]:
    return _telemetry.correlation() if _telemetry is not None else ("none", 0.0)


def _log_soft_budget(mode: str, key: GroupKey, path: str, candidate_id: str, check: BudgetCheck) -> None:
    logger.info(
        "social_soft_budget mode={} path={} stage={} chat_ref={} candidate_id={} profile={} "
        "activity_level={} policy_reason={} adaptive={} group_limit={} global_limit={} group_used={} "
        "global_used={} cooldown_seconds={} reason={} session={} ts={:.6f}",
        mode, path, check.stage, _chat_ref(key.platform, key.bot_id, "group", key.chat_id), candidate_id,
        check.plan.profile, check.plan.activity_level or "none", check.plan.reason, check.plan.adaptive,
        check.limit.per_group, check.limit.global_limit, check.used.per_group, check.used.global_limit,
        check.cooldown_seconds if check.cooldown_seconds is not None else "none", check.reason, *_policy_correlation(),
    )


def _load_runtime_budget(
    adaptive: RuntimeParticipationConfig, groups: frozenset[int], conversation: ConversationDecisionConfig | None,
    active: ActiveConfig | None = None, continuation: ContinuationConfig | None = None,
) -> RuntimeBudgetPolicy | None:
    status, profiles = adaptive.for_path(adaptive.budget, groups if conversation is not None else frozenset())
    if not profiles or conversation is None:
        logger.info("social_soft_budget_startup status={} allowed_groups=0", status)
        return None
    try:
        policy = RuntimeBudgetPolicy.for_profiles(profiles, conversation, active, continuation, _activity_snapshot)
    except Exception:
        logger.warning("social_soft_budget_startup status=initialization_error allowed_groups=0")
        return None
    logger.info(
        "social_soft_budget_startup status={} allowed_groups={}",
        "enabled" if _activity is not None else "activity_inactive", len(profiles),
    )
    return policy


async def _load_social_runtime(
    settings: Mapping[str, str | None], adapter: Adapter, context: GroupContextManager, gate: _GateRuntime | None,
    adaptive: RuntimeParticipationConfig,
    freshness_shadow: FreshnessShadow | None = None,
) -> ShadowRuntime | None:
    client = None
    conversation_groups: frozenset[int] = frozenset()
    conversation_active = None
    try:
        config = DecisionConfig.from_settings(settings)
        conversation, conversation_groups = _conversation_settings(
            settings, config, adapter.social_config.group_allowlist,
        )
        if config.mode == "off":
            _participation_status("open_request", "mode_limited")
            _participation_status("conversation_continuation", "mode_limited")
            logger.info("social_decision_startup status=disabled")
            return None
        decision_groups = gate.allowed_groups & config.transfer_group_allowlist if gate is not None else frozenset()
        if gate is None:
            logger.info("social_decision_startup status=gate_inactive")
        elif not decision_groups:
            _participation_status("open_request", "unauthorized")
            logger.info("social_decision_startup status=empty_transfer_allowlist")
        if not decision_groups and not conversation_groups:
            _participation_status("conversation_continuation", "runtime_unavailable")
            return None
        active = ActiveConfig.from_settings(settings) if config.mode == "active" else None
        if active is not None:
            decision_groups &= active.group_allowlist
            conversation_active, conversation_groups = _conversation_active_settings(
                settings, conversation_groups, decision_groups,
            )
            if conversation_active is None:
                conversation = None
            if not decision_groups:
                _participation_status("open_request", "unauthorized")
                _participation_status("conversation_continuation", "unauthorized")
                logger.info("social_decision_startup status=empty_active_allowlist")
                return None
        model = AgentConfig.from_env(prefer_file_model=True)
        if not model.enabled:
            for path in ("open_request", "general_conversation", "conversation_continuation"):
                _participation_status(path, "runtime_unavailable")
            logger.info("social_decision_startup status=model_inactive")
            if conversation_groups:
                logger.info("social_conversation_startup status=model_inactive")
            return None
        client = OpenAICompatibleClient(
            replace(model, timeout=config.timeout_seconds, max_retries=0),
            structured_output=True,
        )
        reply = None if active is None else SocialReplyGenerator(
            OpenAICompatibleClient(
                replace(model, timeout=active.reply_timeout_seconds, max_retries=0),
                structured_output=True, max_output_tokens=REPLY_MAX_OUTPUT_TOKENS,
            ),
            max_reply_chars=active.max_reply_chars, timeout_seconds=active.reply_timeout_seconds,
        )
    except (SocialConfigurationError, LLMConfigurationError) as error:
        for path in ("open_request", "general_conversation", "conversation_continuation"):
            _participation_status(path, "configuration_error")
        logger.warning("social_decision_startup status=configuration_error reason={}", error)
        if conversation_groups:
            logger.warning("social_conversation_startup status=model_unavailable")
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

    def conversation_authorized(key: GroupKey) -> bool:
        local, observation = adapter.social_config, _observation
        return (
            _group_context is context and key.platform == "qq" and key.bot_id in adapter.bots
            and observation is not None and observation.config.enabled and local.enabled
            and key.chat_id in observation.config.group_allowlist
            and key.chat_id in local.group_allowlist and key.chat_id in conversation_groups
        )

    if active is None:
        _participation_status("conversation_continuation", "mode_limited")
        runtime = ShadowRuntime(
            config, client, snapshot=context.snapshot, authorized=authorized,
            conflicting=_decision_conflict, on_result=_log_decision,
            conversation_config=conversation, conversation_authorized=conversation_authorized,
            on_conversation_result=_log_conversation_decision,
            conversation_conflicting=partial(_decision_conflict, include_scheduled=True),
            conversation_snapshot=partial(context.snapshot, touch=False),
            telemetry=_telemetry,
            budget_policy=_load_runtime_budget(adaptive, conversation_groups, conversation),
            on_budget_check=_log_soft_budget,
            freshness_shadow=freshness_shadow,
        )
    else:
        assert reply is not None
        continuation = _load_continuation(
            settings, conversation_groups, lambda key: authorized(key) and conversation_authorized(key),
        )
        runtime = ActiveRuntime(
            config, client, active=active, reply=reply, send=partial(_send_active, adapter),
            on_action=_log_action, snapshot=context.snapshot, authorized=authorized,
            conflicting=partial(_decision_conflict, include_scheduled=True), on_result=_log_decision,
            conversation_config=conversation, conversation_active=conversation_active,
            conversation_authorized=conversation_authorized, on_conversation_result=_log_conversation_decision,
            conversation_snapshot=partial(context.snapshot, touch=False),
            continuation=continuation,
            telemetry=_telemetry,
            budget_policy=_load_runtime_budget(
                adaptive, conversation_groups, conversation, active,
                continuation.config if continuation is not None else None,
            ),
            on_budget_check=_log_soft_budget,
            freshness_shadow=freshness_shadow,
        )

    def begin_priority(bot: Bot, event: GroupMessageEvent) -> Callable[[], None] | None:
        key = GroupKey("qq", bot.self_id, event.group_id)
        if authorized(key) or conversation_authorized(key):
            runtime.begin_explicit(key)
            return partial(runtime.end_explicit, key)
        return None

    adapter.begin_social_priority = begin_priority
    if decision_groups:
        if _telemetry is not None:
            _telemetry.emit(config.mode, "open_request", "runtime", "started", "started")
        logger.info("social_decision_startup status={} allowed_groups={}", config.mode, len(decision_groups))
    if conversation_groups:
        if _telemetry is not None:
            _telemetry.emit(config.mode, "general_conversation", "runtime", "started", "started")
        logger.info(
            "social_conversation_startup status=enabled mode={} allowed_groups={}", config.mode, len(conversation_groups),
        )
    return runtime


def _load_runtime_timing(
    adaptive: RuntimeParticipationConfig, allowed_groups: frozenset[int], config: ObservationConfig,
) -> RuntimeTimingPolicy | None:
    status, profiles = adaptive.for_path(adaptive.timing, allowed_groups)
    if not profiles:
        logger.info("social_timing_startup status={} allowed_groups=0", status)
        return None
    try:
        policy = RuntimeTimingPolicy(profiles, config, _activity_snapshot)
    except Exception:
        logger.warning("social_timing_startup status=initialization_error allowed_groups=0")
        return None
    logger.info(
        "social_timing_startup status={} allowed_groups={}",
        "enabled" if _activity is not None else "activity_inactive", len(profiles),
    )
    return policy


def _activity_snapshot(key: GroupKey) -> ActivitySnapshot | None:
    meter = _activity
    return meter.snapshot(key) if meter is not None else None


def _load_observation(
    settings: Mapping[str, str | None], adapter: Adapter | None, context: GroupContextManager | None,
    adaptive: RuntimeParticipationConfig | None = None,
) -> ObservationScheduler | None:
    try:
        config = ObservationConfig.from_settings(settings)
    except SocialConfigurationError as error:
        _participation_status("general_conversation", "configuration_error")
        logger.warning("social_observation_startup status=configuration_error reason={}", error)
        return None
    if not config.enabled:
        _participation_status("general_conversation", "disabled")
        logger.info("social_observation_startup status=disabled")
        return None
    if adapter is None or context is None:
        _participation_status("general_conversation", "context_unavailable")
        logger.info(
            "social_observation_startup status={}", "perception_inactive" if adapter is None else "context_inactive",
        )
        return None
    allowed_groups = adapter.social_config.group_allowlist & config.group_allowlist
    if not allowed_groups:
        _participation_status("general_conversation", "unauthorized")
        logger.info("social_observation_startup status=empty_allowlist")
        return None

    def authorized(key: GroupKey) -> bool:
        local = adapter.social_config
        return (
            _group_context is context and key.platform == "qq" and key.bot_id in adapter.bots
            and local.enabled and key.chat_id in local.group_allowlist and key.chat_id in allowed_groups
        )

    social_runtime = _social_runtime
    runtime = ObservationScheduler(
        config, snapshot=partial(context.snapshot, touch=False), authorized=authorized,
        conflicting=partial(_decision_conflict, include_scheduled=True),
        on_event=_ObservationLog(social_runtime.offer_conversation if social_runtime is not None else None),
        open_request_inflight=social_runtime.is_open_request_inflight if social_runtime is not None else None,
        timing_policy=_load_runtime_timing(adaptive, allowed_groups, config) if adaptive is not None else None,
        trace_fixed_timing=adaptive is not None and bool(adaptive.activity and not adaptive.timing),
    )
    legacy_priority = adapter.begin_social_priority

    def begin_priority(bot: Bot, event: GroupMessageEvent) -> Callable[[], None] | None:
        release = runtime.begin_explicit(GroupKey("qq", bot.self_id, event.group_id))
        try:
            release_legacy = legacy_priority(bot, event) if legacy_priority is not None else None
        except BaseException:
            if release is not None:
                release()
            raise
        if release is None or release_legacy is None:
            return release or release_legacy

        def release_both() -> None:
            try:
                release_legacy()
            finally:
                release()

        return release_both

    adapter.begin_social_priority = begin_priority
    logger.info("social_observation_startup status=enabled allowed_groups={}", len(allowed_groups))
    return runtime


def _log_activity(meter: ActivityMeter) -> None:
    global _activity
    try:
        snapshots = meter.snapshots()
    except Exception:
        if _activity is meter:
            _activity = None
        logger.warning("social_activity status=snapshot_error")
        return
    for key, sample in snapshots:
        if not sample.messages_300s:
            continue
        logger.info(
            "social_activity chat_ref={} messages_60s={} messages_300s={} distinct_speakers_300s={} "
            "last_message_interval_seconds={} level={} level_reason={} window_truncated={}",
            _chat_ref(key.platform, key.bot_id, "group", key.chat_id),
            sample.messages_60s, sample.messages_300s, sample.distinct_speakers_300s,
            round(sample.last_message_interval_seconds, 3) if sample.last_message_interval_seconds is not None else "none",
            sample.level, sample.level_reason, sample.message_window_truncated,
        )


def _is_other_bot(adapter: Adapter, event: GroupMessageEvent, message: NormalizedMessage) -> bool:
    return (
        str(message.sender_id) in adapter.bots or getattr(event.sender, "is_bot", False) is True
        or getattr(event, "_social_bot_sender", False) is True
    )


def _is_short_followup(text: str) -> bool:
    return _DIRECTED_FOLLOWUP.fullmatch(text.strip().rstrip("，,。.!！?？~～")) is not None


def _follows_other_mention(
    context: GroupContextManager, key: GroupKey, message: NormalizedMessage,
) -> bool:
    if (
        message.mentions or message.reply_to is not None or not message.segment_types
        or any(kind != "text" for kind in message.segment_types) or not _is_short_followup(message.text)
    ):
        return False
    snapshot = context.snapshot(key, touch=False)
    if snapshot is None or snapshot.messages[-1] is not message:
        return False
    for previous in reversed(snapshot.messages[:-1]):
        if previous.sender_id != message.sender_id:
            continue
        if not 0 <= message.timestamp - previous.timestamp <= _DIRECTED_FOLLOWUP_SECONDS:
            return False
        if previous.mentions:
            return message.bot_id not in previous.mentions and "all" not in previous.mentions
        if (
            previous.reply_to is not None or previous.segment_types != ("text",)
            or not _is_short_followup(previous.text)
        ):
            return False
    return False


def _record_activity(adapter: Adapter, event: GroupMessageEvent, message: NormalizedMessage, key: GroupKey) -> None:
    global _activity
    meter = _activity
    if meter is None or not message.text.strip():
        return
    limit = adapter.social_config.max_message_chars
    try:
        meter.record_message(
            key, message_id=message.message_id, sender_id=message.sender_id, authorized=True,
            valid=len(message.text) != limit or not exceeds_text_limit(event, limit),
            other_bot=_is_other_bot(adapter, event, message),
        )
    except Exception:
        _activity = None
        logger.warning("social_activity status=runtime_error")


async def _prune_group_context(
    context: GroupContextManager, registry: BotMessageRegistry | None, interval: float,
    gate: _GateRuntime | None = None,
    social_runtime: ShadowRuntime | None = None,
    observation: ObservationScheduler | None = None,
    activity: ActivityMeter | None = None,
) -> None:
    next_flush = monotonic() + 30.0
    while True:
        await asyncio.sleep(interval)
        context.prune()
        if registry is not None:
            registry.prune()
        if gate is not None:
            gate.gate.prune()
        if social_runtime is not None:
            social_runtime.prune()
        if observation is not None:
            observation.prune()
        now = monotonic()
        if now >= next_flush:
            if _telemetry is not None:
                _telemetry.flush()
            if activity is not None and activity is _activity:
                _log_activity(activity)
            next_flush = now + 30.0


@get_driver().on_startup
async def start_perception() -> None:
    global _dedup, _group_context, _context_cleanup, _wakeup, _buffer, _gate, _social_runtime, _observation
    global _activity
    try:
        settings = load_social_settings()
        _start_participation(settings)
        config = SocialConfig.from_settings(settings)
    except SocialConfigurationError as error:
        if _telemetry is None:
            _start_participation({})
        _participation_status("group", "configuration_error")
        logger.warning("social_startup status=configuration_error reason={}", error)
        logger.info("group_context_startup status=perception_inactive")
        return

    adaptive = RuntimeParticipationConfig.from_settings(settings, config.group_allowlist)
    logger.info(
        "social_adaptive_startup activity_requested={} timing_requested={} budget_requested={} "
        "locally_configured_profiles={}", adaptive.activity, adaptive.timing, adaptive.budget,
        len(adaptive.profiles) if adaptive.profiles is not None else "invalid",
    )

    if not config.enabled:
        _participation_status("group", "disabled")
        logger.info("social_startup status=disabled")
        logger.info("group_context_startup status=perception_inactive")
        _load_observation(settings, None, None)
        return
    if not config.group_allowlist:
        _participation_status("group", "unauthorized")
        logger.info("social_startup status=empty_allowlist")
        logger.info("group_context_startup status=perception_inactive")
        _load_observation(settings, None, None)
        return

    adapter = get_adapters().get(Adapter.get_name())
    if not isinstance(adapter, Adapter):
        _participation_status("group", "runtime_unavailable")
        logger.warning("social_startup status=configuration_error reason=onebot_adapter_unavailable")
        logger.info("group_context_startup status=perception_inactive")
        return

    _dedup = MessageDeduplicator(ttl=config.dedup_ttl, max_entries=config.dedup_max_entries)
    adapter.social_config = config
    logger.info("social_startup status=enabled allowed_groups={}", len(config.group_allowlist))

    try:
        context_config = GroupContextConfig.from_settings(settings)
    except SocialConfigurationError as error:
        _participation_status("group", "configuration_error")
        logger.warning("group_context_startup status=configuration_error reason={}", error)
        _load_observation(settings, adapter, None)
        return
    if not context_config.enabled:
        _participation_status("group", "context_unavailable")
        logger.info("group_context_startup status=disabled")
        _load_observation(settings, adapter, None)
        return

    journal, freshness_shadow = None, None
    try:
        if read_social_flag(settings, "SOCIAL_FRESHNESS_SHADOW_ENABLED") and _telemetry is not None:
            journal = ContextChangeJournal()
            freshness_shadow = FreshnessShadow(
                journal, _telemetry.correlation, lambda row: logger.info("social_freshness {}", dumps(row)),
            )

            def observe_boundary(bot_id: str, group_id: int | None) -> None:
                key = GroupKey("qq", bot_id, group_id) if group_id is not None else None
                journal.boundary(bot_id, key)

            adapter.observe_context_boundary = observe_boundary
            logger.info("social_freshness_startup status=collecting platform_evidence=unverified")
    except Exception:
        journal, freshness_shadow = None, None
        adapter.observe_context_boundary = None
        logger.warning("social_freshness_startup status=unavailable")
    _group_context = GroupContextManager(context_config, on_event=_log_group_context, journal=journal)
    try:
        if adaptive.activity is None:
            logger.warning("social_activity_startup status=configuration_error")
        elif adaptive.activity:
            _activity = ActivityMeter()
            logger.info("social_activity_startup status=enabled")
        else:
            logger.info("social_activity_startup status=disabled")
    except Exception:
        logger.warning("social_activity_startup status=initialization_error")
    _gate = _load_gate(settings, config.group_allowlist)
    _social_runtime = await _load_social_runtime(settings, adapter, _group_context, _gate, adaptive, freshness_shadow)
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
    _observation = _load_observation(settings, adapter, _group_context, adaptive)
    if _observation is None:
        logger.info("social_timing_startup status=path_unavailable allowed_groups=0")
    if _social_runtime is None:
        logger.info("social_soft_budget_startup status=path_unavailable allowed_groups=0")
    interval = min(30.0, max(0.1, ttl))
    _context_cleanup = asyncio.create_task(
        _prune_group_context(_group_context, registry, interval, _gate, _social_runtime, _observation, _activity),
        name="chatbot-group-context-cleanup",
    )
    logger.info("group_context_startup status=enabled")


@get_driver().on_shutdown
async def stop_perception() -> None:
    global _dedup, _group_context, _context_cleanup, _wakeup, _buffer, _gate, _social_runtime, _observation
    global _activity, _telemetry
    context, cleanup, wakeup, buffer, gate = _group_context, _context_cleanup, _wakeup, _buffer, _gate
    social_runtime, _social_runtime = _social_runtime, None
    observation, _observation = _observation, None
    activity, _activity = _activity, None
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
        adapter.observe_context_boundary = None
        adapter.social_config = SocialConfig()

    try:
        if cleanup is not None:
            cleanup.cancel()
        if observation is not None:
            observation.close()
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
        if activity is not None:
            _log_activity(activity)
        if _telemetry is not None:
            _telemetry.flush()
            _telemetry.emit(_social_mode, "group", "runtime", "stopped", "shutdown")
            _telemetry = None


async def is_perceptible(bot: Bot, event: GroupMessageEvent) -> bool:
    adapter = bot.adapter
    if _dedup is None or not isinstance(adapter, Adapter):
        return False
    allowed = adapter.allows_perception(bot, event)
    if not allowed and event.group_id not in adapter.social_config.group_allowlist:
        _participation_inbound("rejected", "unauthorized")
    return allowed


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
    bot.adapter.trace_context_selection(bot, event, request.turn_id, model_context.history_message_ids)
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
    adapter.trace_context_selection(bot, event, request.turn_id, model_context.history_message_ids)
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
        agent_busy=service is not None and service.has_chat_work(session),
    )
    telemetry = _telemetry
    if telemetry is not None:
        mode, path = _social_mode, "open_request"
        telemetry.count(mode, path, "local_gate", "accepted" if decision.accepted else "rejected", decision.reason)
        if (candidate := decision.candidate) is not None:
            telemetry.emit(
                mode, path, "candidate", "created", "accepted", key=candidate.key,
                candidate_id=telemetry.legacy_candidate_id(candidate),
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
        adapter.trace_context_storage(bot, event, "invalid_message")
        _participation_inbound("rejected", "invalid_message")
        logger.info("social_message status=invalid chat_type=group")
        return

    accepted = dedup.accept(message)
    chat_ref = _chat_ref(message.platform, message.bot_id, message.chat_type, message.chat_id)
    _participation_inbound("accepted" if accepted else "rejected", "normalized" if accepted else "duplicate")
    logger.debug(
        "social_message status={} chat_type={} chat_ref={} segment_types={} text_chars={} "
        "mentions_bot={} has_reply={} duplicate={} cache_size={}",
        "accepted" if accepted else "duplicate", message.chat_type, chat_ref,
        ",".join(dict.fromkeys(message.segment_types)), len(message.text),
        "true" if message.bot_id in message.mentions else "false",
        "true" if "reply" in message.segment_types else "false",
        "false" if accepted else "true", len(dedup),
    )
    if not accepted:
        if _group_context is not None:
            _group_context.observe_duplicate(message)
        adapter.trace_context_storage(bot, event, "duplicate")
        return
    if (context := _group_context) is None:
        adapter.trace_context_storage(bot, event, "context_unavailable")
        _participation_inbound("rejected", "context_unavailable")
        return

    stored = context.append(message)
    adapter.trace_context_storage(bot, event, "stored" if stored else "rejected")
    key = GroupKey(message.platform, message.bot_id, message.chat_id)
    if stored and _activity is not None:
        _record_activity(adapter, event, message, key)
    open_request = stored and CandidatePolicy.match(message) is not None
    if stored and isinstance(_social_runtime, ActiveRuntime):
        if open_request:
            _social_runtime.cancel_continuation(key, "open_request")
        _social_runtime.context_changed(key)
    buffer, gate = _buffer, _gate
    observation = _observation if stored else None
    directed_followup = observation is not None and _follows_other_mention(context, key, message)
    observation_pending = False
    if observation is not None:
        observation.context_changed(key)
        if open_request:
            observation.cancel(key, "open_request")
        observation_pending = buffer is not None and buffer.has_waiting(key)
    revision = None
    pending_task = False
    if (
        stored and gate is not None and not message.mentions and message.reply_to is None
        and "at" not in message.segment_types and "reply" not in message.segment_types
    ):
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
        if candidate is not None:
            if (social_runtime := _social_runtime) is not None:
                limit = adapter.social_config.max_message_chars
                social_runtime.offer(
                    candidate, message, truncated=len(message.text) == limit and exceeds_text_limit(event, limit),
                )
            elif _telemetry is not None:
                _telemetry.emit(
                    _social_mode, "open_request", "final", "local_only",
                    "mode_limited" if _social_mode == "off" else "runtime_unavailable",
                    key=candidate.key, candidate_id=_telemetry.legacy_candidate_id(candidate),
                )

    if observation is not None and observation is _observation and (current_revision := context.revision(key)) is not None:
        limit = adapter.social_config.max_message_chars
        truncated = len(message.text) == limit and exceeds_text_limit(event, limit)
        other_bot = _is_other_bot(adapter, event, message)
        direct_address = observation.is_direct_address(
            message, revision=current_revision, truncated=truncated, other_bot=other_bot,
        )
        if directed_followup and not direct_address:
            if _telemetry is not None:
                _telemetry.count(_social_mode, "group", "local_gate", "rejected", "directed_to_others")
            return
        if (
            not open_request and not observation_pending and isinstance(_social_runtime, ActiveRuntime)
            and not direct_address
            and _social_runtime.offer_continuation(
                message, truncated=truncated, other_bot=other_bot,
                verified_reference=has_structured_bot_reply(event, message),
            )
        ):
            return
        observation.offer(
            message, revision=current_revision, truncated=truncated, other_bot=other_bot, explicit_pending=observation_pending,
        )
