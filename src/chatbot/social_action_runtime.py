"""Run active candidates on the bounded social runtime, without an Agent session."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from time import monotonic
from uuid import uuid4

from .action_gate import (
    CONVERSATION_MAX_AGE, ActionGate, ActionGateResult, ActiveConfig, ConversationActiveConfig, ConversationAdmission,
)
from .agent.llm_client import LLMClient, TokenUsage
from .continuation import ContinuationCandidate, ContinuationStateManager
from .context_freshness import FreshnessStage, ModelInput
from .freshness_shadow import FreshnessShadow
from .conversation_decision import ConversationDecision, ConversationDecisionConfig, ConversationDecisionContext
from .decision_runtime import (
    ConversationDecisionRecord, DecisionRecord, DecisionStatus, ShadowRuntime, _ConversationJob, _Job,
)
from .group_context import GroupContextSnapshot, GroupKey
from .observation_runtime import ObservationCandidate
from .perception import NormalizedMessage
from .social_decision import DecisionAction, DecisionConfig, SocialDecision
from .social_gate import SocialCandidate
from .social_budget import BudgetCheck, HourlyLimit, SendBudget, SoftBudgetPlan
from .social_reply import (
    ReplyResult, ReplyStatus, SocialReplyGenerator, validate_conversation_reply_text, validate_reply_text,
)
from .social_telemetry import ParticipationTelemetry


class DeliveryStatus(StrEnum):
    OK = "delivery_ok"
    FAILED = "delivery_failed"
    UNCERTAIN = "delivery_uncertain"
    CANCELLED = "cancelled_before_send"
    BLOCKED = "blocked_by_explicit_task"


@dataclass(frozen=True, slots=True)
class ConfirmedDelivery:
    message_id: int = field(repr=False)


# The sender must call admit immediately before entering the transport.
SendText = Callable[[GroupKey, str, Callable[[], bool]], Awaitable[DeliveryStatus | ConfirmedDelivery]]


@dataclass(frozen=True, slots=True)
class ActionRecord:
    decision_id: str
    social_action_id: str
    key: GroupKey = field(repr=False)
    rule: str
    revision: int
    status: str
    gate: ActionGateResult | None
    reply_status: ReplyStatus | None
    reply_usage: TokenUsage | None
    reply_chars: int
    reply_calls: int
    reply_latency: float
    attempted: bool
    interruption: DecisionStatus | None
    candidate_id: str | None
    classification_calls: int
    elapsed: float
    conversation_id: str | None = None


@dataclass(slots=True)
class _ActionState:
    social_action_id: str = field(default_factory=lambda: uuid4().hex)
    decision_recorded: bool = False
    gate: ActionGateResult | None = None
    reply: ReplyResult | None = field(default=None, repr=False)
    reply_started: float | None = None
    attempted: bool = False
    generation_entered_at: float | None = None
    generation_returned_at: float | None = None
    sent_at: float | None = None
    delivery_observed: bool = False


@dataclass(slots=True)
class _ActiveJob(_Job):
    action: _ActionState = field(default_factory=_ActionState)
    snapshot_revision: int | None = None


@dataclass(slots=True)
class _ActiveConversationJob(_ConversationJob):
    action: _ActionState = field(default_factory=_ActionState)
    admission: ConversationAdmission | None = field(default=None, repr=False)
    decision_consumed: bool = False
    continuation_cancelled: bool = False
    opened_conversation_id: str | None = None


type _ActiveWork = _ActiveJob | _ActiveConversationJob


class ActiveRuntime(ShadowRuntime):
    _mode = "active"

    def __init__(
        self, config: DecisionConfig, client: LLMClient, *,
        active: ActiveConfig, reply: SocialReplyGenerator,
        send: SendText, on_action: Callable[[ActionRecord], None],
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        authorized: Callable[[GroupKey], bool], conflicting: Callable[[GroupKey], bool],
        on_result: Callable[[DecisionRecord], None],
        conversation_config: ConversationDecisionConfig | None = None,
        conversation_active: ConversationActiveConfig | None = None,
        conversation_authorized: Callable[[GroupKey], bool] | None = None,
        on_conversation_result: Callable[[ConversationDecisionRecord], None] | None = None,
        conversation_snapshot: Callable[[GroupKey], GroupContextSnapshot | None] | None = None,
        continuation: ContinuationStateManager | None = None,
        telemetry: ParticipationTelemetry | None = None,
        budget_policy: Callable[[GroupKey], SoftBudgetPlan | None] | None = None,
        on_budget_check: Callable[[str, GroupKey, str, str, BudgetCheck], None] | None = None,
        freshness_shadow: FreshnessShadow | None = None,
        clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(
            config, client, snapshot=snapshot,
            authorized=lambda key: key.chat_id in active.group_allowlist and authorized(key),
            conflicting=conflicting, on_result=on_result, clock=clock,
            conversation_config=conversation_config, conversation_authorized=conversation_authorized,
            on_conversation_result=on_conversation_result, conversation_snapshot=conversation_snapshot,
            telemetry=telemetry,
            budget_policy=budget_policy, on_budget_check=on_budget_check,
            freshness_shadow=freshness_shadow,
        )
        self._active_config = active
        self._conversation_active = conversation_active
        self._continuation = continuation
        self._gate = ActionGate(
            active, decision_ttl=config.candidate_ttl, conversation_active=conversation_active, clock=self._clock,
            continuation=continuation.config if continuation is not None else None,
        )
        self._reply = reply
        self._send = send
        self._on_action = on_action
        self._sleep = sleep

    def _new_job(self, candidate: SocialCandidate) -> _ActiveJob:
        return _ActiveJob(candidate, revision=candidate.context_revision)

    def _new_conversation_job(self, candidate: ObservationCandidate) -> _ActiveConversationJob:
        return _ActiveConversationJob(candidate, revision=candidate.context_revision)

    @property
    def _replay_ttl(self) -> float:
        return max(self.config.candidate_ttl, self._active_config.max_age_seconds)

    def _offer_conflict(self, key: GroupKey) -> DecisionStatus | None:
        return DecisionStatus.SUPERSEDED if self._has_conflict(key) else None

    def prune(self) -> None:
        super().prune()
        self._gate.prune()
        if self._continuation is not None:
            if self.config.mode != "active":
                self._continuation.clear("mode_limited")
            else:
                self._continuation.prune()

    def offer_continuation(
        self, message: NormalizedMessage, *, truncated: bool, other_bot: bool, verified_reference: bool,
    ) -> bool:
        state = self._continuation
        if state is None or self._closed:
            return False
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        if self.config.mode != "active" or not self._conversation_allowed(key):
            self.cancel_continuation(key, "mode_limited" if self.config.mode != "active" else "unauthorized")
            self._count_continuation_gate("mode_limited" if self.config.mode != "active" else "unauthorized")
            return False
        if self._has_conflict(key):
            self.cancel_continuation(key, "explicit_task")
            self._count_continuation_gate("explicit_task")
            return False
        if self.is_open_request_inflight(key):
            self.cancel_continuation(key, "open_request")
            self._count_continuation_gate("open_request")
            return False
        if state.get(key) is None:
            self._count_continuation_gate("no_active_window")
            return False
        if (snapshot := self._conversation_snapshot(key)) is None:
            self._count_continuation_gate("context_unavailable")
            return False
        candidate, consumed = state.offer(
            message, snapshot, truncated=truncated, other_bot=other_bot, verified_reference=verified_reference,
        )
        if candidate is not None:
            self._offer_conversation(candidate)
            entry = self._jobs.get(key)
            if entry is None or not isinstance(entry[0], _ConversationJob) or entry[0].candidate is not candidate:
                state.finish(candidate)
        return consumed

    def _count_continuation_gate(self, reason: str) -> None:
        if self._telemetry is not None:
            self._telemetry.count(self._mode, "conversation_continuation", "local_gate", "rejected", reason)

    def cancel_continuation(self, key: GroupKey, reason: str) -> None:
        if self._continuation is None:
            return
        self._continuation.cancel(key, reason)
        entry = self._jobs.get(key)
        if entry is not None and isinstance(job := entry[0], _ActiveConversationJob):
            job.continuation_cancelled = True
            if isinstance(job.candidate, ContinuationCandidate):
                status = {
                    "open_request": DecisionStatus.OPEN_REQUEST_PRIORITY,
                    "explicit_task": DecisionStatus.SUPERSEDED,
                    "mode_limited": DecisionStatus.MODE_LIMITED,
                    "unauthorized": DecisionStatus.UNAUTHORIZED,
                }.get(reason, DecisionStatus.STALE_CONTEXT)
                self._invalidate(key, status, diagnostic_reason="context_unavailable" if reason == "stale_context" else None)

    def begin_explicit(self, key: GroupKey) -> None:
        self.cancel_continuation(key, "explicit_task")
        super().begin_explicit(key)

    def context_changed(self, key: GroupKey) -> None:
        entry = self._jobs.get(key)
        if entry is not None:
            job, _ = entry
            if isinstance(job, _ActiveConversationJob):
                if job.started is not None:
                    self._invalidate(key, DecisionStatus.STALE_CONTEXT, diagnostic_reason="revision_changed")
            elif isinstance(job, _ActiveJob) and job.snapshot_revision is not None:
                self._invalidate(key, DecisionStatus.STALE_CONTEXT, diagnostic_reason="revision_changed")

    def _invalidate(self, key: GroupKey, status: DecisionStatus, *, diagnostic_reason: str | None = None) -> None:
        if (entry := self._jobs.get(key)) is not None:
            job, _ = entry
            assert isinstance(job, (_ActiveJob, _ActiveConversationJob))
            if not job.action.attempted:
                super()._invalidate(key, status, diagnostic_reason=diagnostic_reason)

    def _remaining(self, job: _ActiveWork, limit: float) -> float:
        return job.candidate.created_at + limit - self._clock()

    def _check(
        self, job: _ActiveJob, message: NormalizedMessage, *, decision_phase: bool = True,
    ) -> tuple[DecisionStatus | None, GroupContextSnapshot | None]:
        status, snapshot = super()._check(job, message, decision_phase=decision_phase)
        if status is not None:
            if job.snapshot_revision is not None and status == DecisionStatus.WINDOW_EVICTED:
                return DecisionStatus.STALE_CONTEXT, None
            return status, None
        if self.config.mode != "active":
            job.diagnostic_reason = "mode_limited"
            return DecisionStatus.UNAUTHORIZED, None
        if self._remaining(job, self._active_config.max_age_seconds) <= 0:
            job.diagnostic_reason = "flow_deadline"
            return DecisionStatus.EXPIRED, None
        assert snapshot is not None
        if job.snapshot_revision is not None and snapshot.revision != job.snapshot_revision:
            job.diagnostic_reason = "revision_changed"
            return DecisionStatus.STALE_CONTEXT, None
        return None, snapshot

    async def _run(self, job: _ActiveJob, message: NormalizedMessage) -> None:
        decision_lifetime = min(self.config.candidate_ttl, self._active_config.max_age_seconds)
        settle_remaining = self._remaining(job, self._active_config.settle_seconds)
        if settle_remaining > 0:
            await self._sleep(min(settle_remaining, max(0, self._remaining(job, decision_lifetime))))
        status, context = self._prepare(job, message)
        self._trace_checkpoint(job, status)
        if status is not None:
            self._record(job, status)
            return
        assert context is not None
        job.snapshot_revision = context.revision
        status, decision = await self._decide(job, context, min(
            self.config.timeout_seconds, self._remaining(job, decision_lifetime),
        ))
        decided_at = self._clock()
        invalidated, _ = self._check(job, message)
        self._trace_checkpoint(job, invalidated)
        if invalidated is not None or decision is None:
            self._record(job, invalidated or status)
            return

        self._record(job, status, decision)
        if decision.action == DecisionAction.SILENT:
            self._report(job, "silent")
            return
        action = job.action
        job.phase = "before_generation"
        self._trace_checkpoint(job)
        action.gate = self._evaluate(job, decision, decided_at)
        self._trace_gate(job, "action_gate", action.gate)
        if not action.gate.allowed:
            self._report(job, action.gate.reason)
            return

        action.reply_started = self._clock()
        action.reply = await self._reply.generate(
            context, remaining_seconds=self._remaining(job, self._active_config.max_age_seconds),
            on_attempt=self._generation_observer(job, decided_at),
        )
        self._trace_generation_return(job)
        status, _ = self._check(job, message, decision_phase=False)
        if job.phase == "during_generation" or status is not None:
            self._trace_checkpoint(job, status)
        if status is not None:
            self._report(job, self._action_status(status))
        elif action.reply.status != ReplyStatus.SEND:
            self._report(job, action.reply.status)
        else:
            await self._deliver(
                job, job.candidate.key,
                check=lambda: self._check(job, message, decision_phase=False)[0],
                reserve=lambda: self._evaluate(job, decision, decided_at, record_attempt=True),
            )

    def _evaluate(
        self, job: _ActiveJob, decision: SocialDecision, decided_at: float, *, record_attempt: bool = False,
    ) -> ActionGateResult:
        key = job.candidate.key
        entry = self._jobs.get(key)
        return self._gate.evaluate(
            job.candidate, decision, decided_at=decided_at, active=self.config.mode == "active",
            authorized=self._authorized(key), explicit_conflict=self._has_conflict(key),
            social_conflict=entry is None or entry[0] is not job,
            record_attempt=record_attempt,
        )

    @property
    def _conversation_max_age(self) -> float:
        return min(self._active_config.max_age_seconds, CONVERSATION_MAX_AGE)

    def _freshness_deadline(self, job: _ConversationJob) -> float:
        return job.candidate.created_at + self._conversation_max_age

    @property
    def _conversation_ttl(self) -> float:
        return min(super()._conversation_ttl, self._conversation_max_age)

    def _conversation_allowed(self, key: GroupKey) -> bool:
        config = self._conversation_active
        return (
            config is not None and config.enabled and self._authorized(key)
            and key.chat_id in config.reply_transfer_group_allowlist and key.chat_id in config.group_allowlist
            and super()._conversation_allowed(key)
        )

    def _conversation_id(self, candidate: ObservationCandidate) -> str | None:
        return candidate.anchor.conversation_id if isinstance(candidate, ContinuationCandidate) else None

    def _conversation_remaining(self, job: _ConversationJob) -> float:
        return min(super()._conversation_remaining(job), self._anchor_remaining(job.candidate))

    def _anchor_remaining(self, candidate: ObservationCandidate) -> float:
        if isinstance(candidate, ContinuationCandidate):
            return min(candidate.anchor.window_deadline, candidate.anchor.hard_deadline) - self._clock()
        return float("inf")

    def _check_conversation(
        self, job: _ActiveConversationJob, *, decision_phase: bool = True,
    ) -> tuple[DecisionStatus | None, GroupContextSnapshot | None]:
        status, snapshot = super()._check_conversation(job, decision_phase=decision_phase)
        candidate = job.candidate
        state = self._continuation
        if status is not None:
            if state is not None and isinstance(candidate, ContinuationCandidate):
                if status == DecisionStatus.EXPIRED:
                    job.diagnostic_reason = self._continuation_expiry_reason(candidate) or "candidate_expired"
                elif status == DecisionStatus.MODE_LIMITED:
                    state.clear("mode_limited")
                elif status == DecisionStatus.UNAUTHORIZED:
                    state.cancel(candidate.group_key, "unauthorized")
                elif status == DecisionStatus.SUPERSEDED:
                    state.cancel(candidate.group_key, "explicit_task")
            return status, None
        if isinstance(candidate, ContinuationCandidate):
            if state is None or not state.allows(candidate.group_key):
                if state is not None:
                    state.cancel(candidate.group_key, "unauthorized")
                return DecisionStatus.UNAUTHORIZED, None
            if self._anchor_remaining(candidate) <= 0:
                job.diagnostic_reason = self._continuation_expiry_reason(candidate)
                return DecisionStatus.EXPIRED, None
            if not state.valid(candidate):
                anchor = state.observed_anchor(candidate.group_key) if self._telemetry is not None else None
                job.diagnostic_reason = "window_changed" if anchor is not None and anchor is not candidate.anchor else "window_unavailable"
                return DecisionStatus.WINDOW_EVICTED, None
        if self._remaining(job, self._conversation_max_age) <= 0:
            job.diagnostic_reason = "flow_deadline"
            return DecisionStatus.EXPIRED, None
        return None, snapshot

    def _continuation_expiry_reason(self, candidate: ContinuationCandidate) -> str | None:
        now = self._clock()
        if candidate.anchor.hard_deadline <= now:
            return "hard_deadline"
        if candidate.anchor.window_deadline <= now:
            return "window_expired"
        return None

    def _begin_conversation_request(self, job: _ActiveConversationJob) -> bool:
        candidate = job.candidate
        active = self.config.mode == "active"
        authorized = self._conversation_allowed(candidate.group_key)
        if isinstance(candidate, ContinuationCandidate):
            job.admission = self._gate.begin_continuation(candidate, active=active, authorized=authorized)
        else:
            job.admission = self._gate.begin_conversation(candidate, active=active, authorized=authorized)
        return job.admission is not None

    def _fixed_budget_fallback(self) -> SoftBudgetPlan:
        config = self._active_config
        return replace(super()._fixed_budget_fallback(), sends=SendBudget(
            HourlyLimit(config.max_per_group_hour, config.max_global_hour), config.cooldown_seconds,
            self._continuation.config.cooldown_seconds if self._continuation is not None else config.cooldown_seconds,
        ))

    def _evaluate_conversation(
        self, job: _ActiveConversationJob, decision: ConversationDecision, labels: frozenset[str],
        decided_at: float, *, record_attempt: bool = False,
    ) -> ActionGateResult:
        candidate, state = job.candidate, self._continuation
        key = candidate.group_key
        entry = self._jobs.get(key)
        active = self.config.mode == "active"
        authorized = self._conversation_allowed(key)
        explicit_conflict = bool(self._explicit[key]) or self._conversation_conflicting(key)
        social_conflict = entry is None or entry[0] is not job
        plan = self._budget_plan(key) if (
            active and authorized and not explicit_conflict and not social_conflict
        ) else None
        sends = plan.sends if plan is not None else None

        def begin_send() -> bool:
            if isinstance(candidate, ContinuationCandidate):
                return state is not None and state.valid(candidate) and state.begin_send(candidate)
            return True

        result = self._gate.evaluate_conversation(
            job.admission, decision, trigger_labels=labels, decided_at=decided_at,
            active=active, authorized=authorized,
            explicit_conflict=explicit_conflict, social_conflict=social_conflict, record_attempt=record_attempt,
            before_attempt=begin_send if isinstance(candidate, ContinuationCandidate) else None,
            soft_budget=sends if plan is not None and plan.adaptive else None,
        )
        if result.reason in ("group_rate_limited", "global_rate_limited", "cooldown") and not result.soft_limited:
            config = self._active_config
            limit = HourlyLimit(config.max_per_group_hour, config.max_global_hour)
            cooldown = (
                state.config.cooldown_seconds if isinstance(candidate, ContinuationCandidate) and state is not None
                else config.cooldown_seconds
            )
            self._trace_budget(job, BudgetCheck(
                "before_send" if record_attempt else "before_generation",
                SoftBudgetPlan("none", None, "hard_gate", limit, None, False), limit,
                HourlyLimit(result.group_used, result.global_used), result.reason, cooldown,
            ))
        elif plan is not None and sends is not None and result.reason in (
            "accepted", "cooldown", "group_rate_limited", "global_rate_limited", "capacity_exceeded", "duplicate",
        ):
            consumed = int(record_attempt and result.allowed)
            self._trace_budget(job, BudgetCheck(
                "before_send" if record_attempt else "before_generation", plan, sends.attempts,
                HourlyLimit(result.group_used - consumed, result.global_used - consumed),
                f"soft_{result.reason}" if result.soft_limited else result.reason,
                sends.continuation_cooldown_seconds if isinstance(candidate, ContinuationCandidate)
                else sends.ordinary_cooldown_seconds,
            ))
        return result

    async def _conversation_decided(
        self, job: _ActiveConversationJob, packed: ConversationDecisionContext,
        decision: ConversationDecision, decided_at: float,
    ) -> None:
        if decision.action is DecisionAction.SILENT:
            self._report(job, "silent")
            return
        if job.admission is None or job.valid_decision is not decision or job.decision_consumed:
            self._report(job, "invalid_decision")
            return
        job.decision_consumed = True
        job.phase = "before_generation"
        status, _ = self._check_conversation(job, decision_phase=False)
        self._trace_checkpoint(job, status)
        if status is not None:
            self._report(job, self._action_status(status))
            return

        action = job.action
        action.gate = self._evaluate_conversation(job, decision, packed.trigger_labels, decided_at)
        self._trace_gate(job, "action_gate", action.gate)
        if not action.gate.allowed:
            self._report(job, action.gate.reason)
            return

        def on_attempt() -> None:
            action.reply_started = self._clock()
            self._trace_generation_start(job, decided_at)
            self._report(job, "reply_started")

        generate = (
            self._reply.generate_continuation
            if isinstance(job.candidate, ContinuationCandidate) else self._reply.generate_conversation
        )
        generation_observer = {}
        if job.freshness_packed is not None:
            def record_input(system: str, user: str) -> None:
                job.freshness_generation = ModelInput(system, user)

            generation_observer["on_input"] = record_input
        action.reply = await generate(
            packed.context, decision, remaining_seconds=min(
                self._remaining(job, self._conversation_max_age), self._anchor_remaining(job.candidate),
            ),
            on_attempt=on_attempt,
            **generation_observer,
        )
        self._trace_generation_return(job)
        status, _ = self._check_conversation(job, decision_phase=False)
        if job.phase == "during_generation" or status is not None:
            self._trace_checkpoint(job, status)
        self._observe_freshness(
            job, FreshnessStage.AFTER_GENERATION, status, decision, applicable=action.reply.status == ReplyStatus.SEND,
        )
        if status is not None:
            self._report(job, self._action_status(status))
        elif action.reply.status != ReplyStatus.SEND:
            self._report(job, action.reply.status)
        else:
            self._report(job, "reply_generated")
            await self._deliver(
                job, job.candidate.group_key, check=lambda: self._check_conversation(job, decision_phase=False)[0],
                reserve=lambda: self._evaluate_conversation(
                    job, decision, packed.trigger_labels, decided_at, record_attempt=True,
                ),
                on_confirmed=lambda message_id, text: self._confirm_conversation(job, packed, decision, message_id, text),
            )

    def _confirm_conversation(
        self, job: _ActiveConversationJob, packed: ConversationDecisionContext,
        decision: ConversationDecision, message_id: int, text: str,
    ) -> None:
        state, candidate = self._continuation, job.candidate
        key = candidate.group_key
        if (
            state is None or self._closed or self.config.mode != "active"
            or job.continuation_cancelled or self._has_conflict(key)
            or not self._conversation_allowed(key)
        ):
            return
        if isinstance(candidate, ContinuationCandidate):
            state.confirm(candidate, message_id, text)
        elif self._remaining(job, self._conversation_max_age) > 0:
            senders = dict(packed.trigger_senders)
            if state.open(key, message_id, text, frozenset(senders[label] for label in decision.target_message_ids)):
                anchor = state.get(key)
                if anchor is not None:
                    job.opened_conversation_id = anchor.conversation_id

    async def _deliver(
        self, job: _ActiveWork, key: GroupKey, *,
        check: Callable[[], DecisionStatus | None], reserve: Callable[[], ActionGateResult],
        on_confirmed: Callable[[int, str], None] | None = None,
    ) -> None:
        action = job.action
        job.phase = "before_delivery"
        assert action.reply is not None and action.reply.text is not None
        status: str | None = None
        try:
            validate = validate_conversation_reply_text if isinstance(job, _ActiveConversationJob) else validate_reply_text
            text = validate(action.reply.text, max_reply_chars=self._active_config.max_reply_chars)
        except ValueError:
            self._trace(job, "delivery_guard", "rejected", "invalid_output")
            self._report(job, ReplyStatus.INVALID_OUTPUT)
            return

        def admit() -> bool:
            nonlocal status
            if action.attempted:
                return False
            invalidated = check()
            self._trace_checkpoint(job, invalidated)
            if invalidated is not None:
                status = self._action_status(invalidated)
                self._trace(job, "delivery_guard", "rejected", job.diagnostic_reason or status)
                if isinstance(job, _ActiveConversationJob):
                    self._observe_freshness(job, FreshnessStage.BEFORE_SEND, invalidated, job.valid_decision)
                return False
            # This check and attempt registration share one event-loop step with
            # explicit admission and the transport entry. No caller waits for a slot.
            action.gate = reserve()
            self._trace_gate(job, "delivery_guard", action.gate)
            if not action.gate.allowed:
                status = action.gate.reason
                if isinstance(job, _ActiveConversationJob):
                    self._observe_freshness(job, FreshnessStage.BEFORE_SEND, status, job.valid_decision)
                return False
            action.attempted = True
            if self._telemetry is not None:
                action.sent_at = self._clock()
                timing = {} if action.generation_returned_at is None else {
                    "generation_to_send": self._milliseconds(action.sent_at, action.generation_returned_at),
                }
                self._trace(job, "delivery", "attempted", "started", timings_ms=timing)
            if isinstance(job, _ActiveConversationJob):
                self._report(job, "delivery_started")
                self._observe_freshness(job, FreshnessStage.BEFORE_SEND, None, job.valid_decision)
            return True

        delivery = await self._send(key, text, admit)
        observed_at = self._clock() if action.sent_at is not None else None
        if status is not None:
            delivery_status = status
        elif isinstance(delivery, ConfirmedDelivery):
            delivery_status = DeliveryStatus.OK if action.attempted else DeliveryStatus.CANCELLED
            if action.attempted and on_confirmed is not None:
                on_confirmed(delivery.message_id, text)
        elif action.attempted or delivery == DeliveryStatus.FAILED:
            delivery_status = delivery
        else:
            delivery_status = DeliveryStatus.CANCELLED
        self._trace_delivery_end(job, delivery_status, observed_at=observed_at)
        if (
            isinstance(job, _ActiveConversationJob) and isinstance(job.candidate, ContinuationCandidate)
            and action.attempted and delivery_status in (DeliveryStatus.FAILED, DeliveryStatus.UNCERTAIN)
            and self._continuation is not None
        ):
            self._continuation.cancel(job.candidate.group_key, delivery_status)
        self._report(job, delivery_status)

    def _record(self, job: _ActiveJob, status: DecisionStatus, decision: SocialDecision | None = None) -> None:
        super()._record(job, status, decision)
        job.action.decision_recorded = True
        if status != DecisionStatus.DECIDED:
            self._report(job, self._action_status(status))

    def _interrupted(self, job: _ActiveJob, status: DecisionStatus) -> None:
        job.invalidated = status
        if job.action.decision_recorded:
            self._report(job, DeliveryStatus.UNCERTAIN if job.action.attempted else self._action_status(status))
        else:
            self._record(job, status)

    def _record_conversation(
        self, job: _ActiveConversationJob, status: DecisionStatus, decision: ConversationDecision | None = None,
    ) -> None:
        super()._record_conversation(job, status, decision)
        if status == DecisionStatus.STARTED:
            return
        job.action.decision_recorded = True
        if status != DecisionStatus.DECIDED:
            self._report(job, self._action_status(status))

    def _interrupted_conversation(self, job: _ActiveConversationJob, status: DecisionStatus) -> None:
        job.invalidated = status
        if job.action.decision_recorded:
            self._report(job, DeliveryStatus.UNCERTAIN if job.action.attempted else self._action_status(status))
        else:
            self._record_conversation(job, status)

    @staticmethod
    def _action_status(status: DecisionStatus) -> str:
        if status == DecisionStatus.SUPERSEDED:
            return DeliveryStatus.BLOCKED
        if status == DecisionStatus.CANCELLED:
            return DeliveryStatus.CANCELLED
        return status

    def _report(self, job: _ActiveWork, status: str) -> None:
        action = job.action
        if status not in ("reply_started", "reply_generated", "delivery_started"):
            if job.invalidated is not None and not action.attempted:
                self._trace_checkpoint(job, job.invalidated)
            if action.generation_entered_at is not None and action.generation_returned_at is None:
                self._trace(job, "generation", "rejected", status, timings_ms={
                    "generation": self._milliseconds(self._clock(), action.generation_entered_at),
                })
                action.generation_returned_at = self._clock()
            self._trace_delivery_end(job, status)
            self._trace_final(job, status)
        reply = action.reply
        candidate_id = None
        conversation_id = None
        if isinstance(job, _ActiveConversationJob):
            key, rule = job.candidate.group_key, job.candidate.candidate_type
            candidate_id = job.candidate.candidate_id
            conversation_id = self._conversation_id(job.candidate) or job.opened_conversation_id
        else:
            key, rule = job.candidate.key, job.candidate.rule
        self._on_action(ActionRecord(
            job.decision_id, action.social_action_id, key, rule, job.revision,
            status, action.gate, reply.status if reply else None, reply.usage if reply else None,
            len(reply.text or "") if reply else 0,
            reply.model_calls if reply else int(action.reply_started is not None),
            reply.latency if reply else 0.0 if action.reply_started is None else self._clock() - action.reply_started,
            action.attempted, job.invalidated, candidate_id, int(job.started is not None),
            max(0.0, self._clock() - job.candidate.created_at),
            conversation_id,
        ))

    def _trace_gate(self, job: _ActiveWork, stage: str, gate: ActionGateResult) -> None:
        reason = gate.reason
        if reason == "cooldown":
            reason = (
                "continuation_cooldown"
                if isinstance(job.candidate, ContinuationCandidate) else "ordinary_cooldown"
            )
        self._trace(job, stage, "accepted" if gate.allowed else "rejected", reason)

    def _generation_observer(self, job: _ActiveWork, decided_at: float) -> Callable[[], None] | None:
        if self._telemetry is None:
            return None
        return lambda: self._trace_generation_start(job, decided_at)

    def _trace_generation_start(self, job: _ActiveWork, decided_at: float) -> None:
        job.phase = "during_generation"
        if self._telemetry is None:
            return
        started = job.action.generation_entered_at = self._clock()
        self._trace(job, "generation", "started", "started", timings_ms={
            "classification_to_generation": self._milliseconds(started, decided_at),
        })

    def _trace_generation_return(self, job: _ActiveWork) -> None:
        action = job.action
        if self._telemetry is None or action.reply is None:
            return
        action.generation_returned_at = self._clock()
        timing = {} if not action.reply.model_calls else {"generation": action.reply.latency * 1000}
        status = action.reply.status
        self._trace(job, "generation", status if status in (ReplyStatus.SEND, ReplyStatus.SILENT) else "rejected",
                    status, timings_ms=timing)

    def _trace_delivery_end(self, job: _ActiveWork, status: str, *, observed_at: float | None = None) -> None:
        action = job.action
        if action.sent_at is None or action.delivery_observed:
            return
        outcome = {
            DeliveryStatus.OK: "confirmed", DeliveryStatus.FAILED: "failed", DeliveryStatus.UNCERTAIN: "uncertain",
        }.get(status)
        if outcome is not None:
            action.delivery_observed = True
            elapsed = self._milliseconds(self._clock() if observed_at is None else observed_at, action.sent_at)
            timings = {"delivery_wait": elapsed}
            if outcome == "confirmed":
                timings["send_to_receipt"] = elapsed
            self._trace(job, "delivery", outcome, status, timings_ms=timings)

    def _finish(self, key: GroupKey, job: _Job | _ConversationJob, task: asyncio.Task[None]) -> None:
        try:
            super()._finish(key, job, task)
        finally:
            if (
                self._continuation is not None and isinstance(job, _ConversationJob)
                and isinstance(job.candidate, ContinuationCandidate)
            ):
                self._continuation.finish(job.candidate)

    async def aclose(self) -> None:
        if self._closed:
            return
        if self._continuation is not None:
            self._continuation.close()
        try:
            await super().aclose()
        finally:
            self._gate.clear()
            await self._reply.aclose()
