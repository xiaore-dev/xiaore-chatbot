"""Own bounded social decisions for one event loop."""

import asyncio
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from uuid import uuid4

from .agent.errors import LLMResponseError, LLMTimeoutError
from .agent.llm_client import LLMClient, LLMResponse, TokenUsage
from .conversation_decision import (
    CONVERSATION_DECISION_PROMPT,
    CONTINUATION_DECISION_PROMPT,
    ConversationDecision,
    ConversationDecisionConfig,
    ConversationDecisionContext,
    build_conversation_context,
    validate_conversation_decision,
)
from .context_delta import ContextPoint
from .context_freshness import FreshnessChecks, FreshnessStage, ModelInput
from .freshness_shadow import FreshnessSample, FreshnessShadow
from .group_context import GroupContextSnapshot, GroupKey
from .observation_runtime import ObservationCandidate
from .perception import NormalizedMessage
from .social_context import SocialContext
from .social_budget import BudgetCheck, HourlyLimit, SoftBudgetPlan
from .social_decision import DECISION_PROMPT, DecisionConfig, SocialDecision, build_decision_context, validate_decision
from .social_gate import CandidateRule, SocialCandidate
from .social_telemetry import ParticipationTelemetry


_CONVERSATION_TIMEOUT = 8.0
_CONVERSATION_TTL = 10.0
_HOUR = 3600.0
_REPLAY_CAPACITY = 4096


class DecisionStatus(StrEnum):
    DECIDED = "decided"
    TIMEOUT = "timeout"
    INVALID_OUTPUT = "invalid_output"
    UNAUTHORIZED = "unauthorized"
    EXPIRED = "expired"
    WINDOW_EVICTED = "window_evicted"
    BUSY = "busy"
    SUPERSEDED = "superseded"
    OPEN_REQUEST_PRIORITY = "open_request_priority"
    CANCELLED = "cancelled"
    MODEL_ERROR = "model_error"
    INVALID_CONTEXT = "invalid_context"
    DUPLICATE = "duplicate"
    STALE_CONTEXT = "stale_context"
    STARTED = "started"
    MODE_LIMITED = "mode_limited"
    GROUP_RATE_LIMITED = "group_rate_limited"
    GLOBAL_RATE_LIMITED = "global_rate_limited"


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    decision_id: str
    key: GroupKey = field(repr=False)
    rule: CandidateRule
    status: DecisionStatus
    revision: int
    messages: int
    chars: int
    payload_bytes: int
    model_calls: int
    latency: float
    usage: TokenUsage | None
    decision: SocialDecision | None
    inflight: int


@dataclass(frozen=True, slots=True)
class ConversationDecisionRecord:
    decision_id: str
    candidate_id: str
    key: GroupKey = field(repr=False)
    status: DecisionStatus
    model_status: DecisionStatus | None
    revision: int
    messages: int
    chars: int
    payload_bytes: int
    model_calls: int
    latency: float
    usage: TokenUsage | None
    decision: ConversationDecision | None
    inflight: int
    group_used: int
    global_used: int
    mode: str
    candidate_type: str = "general_conversation"
    conversation_id: str | None = None


@dataclass(slots=True, kw_only=True)
class _RequestState:
    decision_id: str = field(default_factory=lambda: uuid4().hex)
    invalidated: DecisionStatus | None = None
    revision: int = 0
    messages: int = 0
    chars: int = 0
    payload_bytes: int = 0
    started: float | None = None
    usage: TokenUsage | None = None
    phase: str = "before_classification"
    diagnostic_reason: str | None = None
    failed_checkpoint: bool = False
    trace_finalized: bool = False


@dataclass(slots=True)
class _Job(_RequestState):
    candidate: SocialCandidate


@dataclass(slots=True)
class _ConversationJob(_RequestState):
    candidate: ObservationCandidate
    model_status: DecisionStatus | None = None
    valid_decision: ConversationDecision | None = field(default=None, repr=False)
    freshness_original: ContextPoint | None = field(default=None, repr=False)
    freshness_packed: ConversationDecisionContext | None = field(default=None, repr=False)
    freshness_generation: ModelInput | None = field(default=None, repr=False)


type _Entry = tuple[_Job | _ConversationJob, asyncio.Task[None]]


class ShadowRuntime:
    _mode = "shadow"

    def __init__(
        self, config: DecisionConfig, client: LLMClient, *,
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        authorized: Callable[[GroupKey], bool],
        conflicting: Callable[[GroupKey], bool],
        on_result: Callable[[DecisionRecord], None],
        conversation_config: ConversationDecisionConfig | None = None,
        conversation_authorized: Callable[[GroupKey], bool] | None = None,
        on_conversation_result: Callable[[ConversationDecisionRecord], None] | None = None,
        conversation_conflicting: Callable[[GroupKey], bool] | None = None,
        conversation_snapshot: Callable[[GroupKey], GroupContextSnapshot | None] | None = None,
        telemetry: ParticipationTelemetry | None = None,
        budget_policy: Callable[[GroupKey], SoftBudgetPlan | None] | None = None,
        on_budget_check: Callable[[str, GroupKey, str, str, BudgetCheck], None] | None = None,
        freshness_shadow: FreshnessShadow | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.config = config
        self._client = client
        self._snapshot = snapshot
        self._authorized = authorized
        self._conflicting = conflicting
        self._on_result = on_result
        self._clock = clock
        self._telemetry = telemetry
        self._budget_policy = budget_policy
        self._on_budget_check = on_budget_check
        self._freshness_shadow = freshness_shadow
        self._jobs: dict[GroupKey, _Entry] = {}
        self._explicit: Counter[GroupKey] = Counter()
        self._consumed: OrderedDict[tuple[GroupKey, int], float] = OrderedDict()
        self._conversation_config = conversation_config
        self._conversation_authorized = conversation_authorized
        self._on_conversation_result = on_conversation_result
        self._conversation_conflicting = conversation_conflicting or conflicting
        self._conversation_snapshot = conversation_snapshot or snapshot
        self._conversation_consumed: OrderedDict[tuple[GroupKey, str], float] = OrderedDict()
        self._conversation_attempts: deque[tuple[float, GroupKey]] = deque()
        self._conversation_by_group: Counter[GroupKey] = Counter()
        self._closed = False

    def offer(self, candidate: SocialCandidate, message: NormalizedMessage, *, truncated: bool = False) -> None:
        if self._closed or self.config.mode != self._mode:
            if self._telemetry is not None:
                self._trace_final(self._new_job(candidate), "cancelled" if self._closed else "mode_limited")
            return
        job = self._new_job(candidate)
        now = self._clock()
        if now - candidate.created_at >= self.config.candidate_ttl:
            job.diagnostic_reason = "candidate_expired"
            self._record(job, DecisionStatus.EXPIRED)
            return
        self.prune()
        identity = (candidate.key, candidate.message_id)
        if identity in self._consumed:
            self._record(job, DecisionStatus.DUPLICATE)
            return
        # Refuse new work at capacity so replay protection is never evicted early.
        if len(self._consumed) >= _REPLAY_CAPACITY:
            job.diagnostic_reason = "capacity_exceeded"
            self._record(job, DecisionStatus.BUSY)
            return
        self._consumed[identity] = now + self._replay_ttl
        if not self._authorized(candidate.key):
            self._record(job, DecisionStatus.UNAUTHORIZED)
        elif (conflict := self._offer_conflict(candidate.key)) is not None:
            self._record(job, conflict)
        elif not self._reserve_for_open_request(candidate.key, preempt=not truncated):
            self._record(job, DecisionStatus.BUSY)
        elif truncated:
            self._record(job, DecisionStatus.INVALID_CONTEXT)
        else:
            self._schedule(candidate.key, job, self._run(job, message))

    def offer_conversation(self, candidate: ObservationCandidate) -> None:
        if type(candidate) is not ObservationCandidate or candidate.candidate_type != "general_conversation":
            return
        self._offer_conversation(candidate)

    def _offer_conversation(self, candidate: ObservationCandidate) -> None:
        if self._closed or self._conversation_config is None or not self._conversation_config.enabled:
            if self._telemetry is not None:
                self._trace_final(self._new_conversation_job(candidate), "cancelled" if self._closed else "disabled")
            return
        job = self._new_conversation_job(candidate)
        key = candidate.group_key
        now = self._clock()
        if self.config.mode != self._mode:
            self._record_conversation(job, DecisionStatus.MODE_LIMITED)
            return
        if not 0 <= now - candidate.created_at < self._conversation_ttl:
            job.diagnostic_reason = "candidate_expired" if now >= candidate.created_at else None
            self._record_conversation(job, DecisionStatus.EXPIRED)
            return
        self.prune()
        identity = (key, candidate.candidate_id)
        if identity in self._conversation_consumed:
            self._record_conversation(job, DecisionStatus.DUPLICATE)
            return
        if len(self._conversation_consumed) >= _REPLAY_CAPACITY:
            job.diagnostic_reason = "capacity_exceeded"
            self._record_conversation(job, DecisionStatus.BUSY)
            return
        self._conversation_consumed[identity] = now + self._conversation_ttl
        if not self._conversation_allowed(key):
            self._record_conversation(job, DecisionStatus.UNAUTHORIZED)
        elif self._explicit[key] or self._conversation_conflicting(key):
            self._record_conversation(job, DecisionStatus.SUPERSEDED)
        elif key in self._jobs or len(self._jobs) >= self.config.max_inflight:
            self._record_conversation(job, DecisionStatus.BUSY)
        elif (limited := self._conversation_budget(job)) is not None:
            self._record_conversation(job, limited)
        else:
            self._schedule(key, job, self._run_conversation(job))

    def _reserve_for_open_request(self, key: GroupKey, *, preempt: bool) -> bool:
        entry = self._jobs.get(key)
        if entry is None and len(self._jobs) < self.config.max_inflight:
            return True
        if not preempt or (entry is not None and not isinstance(entry[0], _ConversationJob)):
            return False
        if entry is None:
            # A running request in another group keeps its slot. Only a reservation
            # that has not entered the client can be handed over across groups.
            reserved = next(
                (group for group, (job, _) in self._jobs.items()
                 if isinstance(job, _ConversationJob) and job.started is None), None,
            )
            if reserved is None:
                return False
            key = reserved
            entry = self._jobs[key]
        job, _ = entry
        self._invalidate(
            key, DecisionStatus.OPEN_REQUEST_PRIORITY if self._mode == "active" else DecisionStatus.SUPERSEDED,
            diagnostic_reason="open_request_priority",
        )
        if job.started is not None:
            return False
        self._jobs.pop(key)
        return True

    def _schedule(
        self, key: GroupKey, job: _Job | _ConversationJob, work: Coroutine[None, None, None],
    ) -> None:
        task = asyncio.create_task(work, name=f"chatbot-social-{self._mode}")
        self._jobs[key] = job, task
        task.add_done_callback(lambda finished: self._finish(key, job, finished))

    def _new_job(self, candidate: SocialCandidate) -> _Job:
        return _Job(candidate, revision=candidate.context_revision)

    def _new_conversation_job(self, candidate: ObservationCandidate) -> _ConversationJob:
        return _ConversationJob(candidate, revision=candidate.context_revision)

    @property
    def _replay_ttl(self) -> float:
        return self.config.candidate_ttl

    def _offer_conflict(self, key: GroupKey) -> DecisionStatus | None:
        return DecisionStatus.BUSY if self._has_conflict(key) else None

    def prune(self) -> None:
        now = self._clock()
        for consumed in (self._consumed, self._conversation_consumed):
            while consumed and next(iter(consumed.values())) <= now:
                consumed.popitem(last=False)
        while self._conversation_attempts and now - self._conversation_attempts[0][0] >= _HOUR:
            _, key = self._conversation_attempts.popleft()
            self._conversation_by_group[key] -= 1
            if not self._conversation_by_group[key]:
                del self._conversation_by_group[key]

    def begin_explicit(self, key: GroupKey) -> None:
        if self._closed:
            return
        self._explicit[key] += 1
        self._invalidate(key, DecisionStatus.SUPERSEDED)

    def _invalidate(self, key: GroupKey, status: DecisionStatus, *, diagnostic_reason: str | None = None) -> None:
        if (entry := self._jobs.get(key)) is not None:
            job, task = entry
            if job.invalidated is None and not task.done():
                job.invalidated = status
                job.diagnostic_reason = diagnostic_reason
                # Invalidating an already-started ordinary request does not prove
                # that the remote transport released its work. Keep its reservation.
                if not isinstance(job, _ConversationJob) or job.started is None:
                    task.cancel()

    def end_explicit(self, key: GroupKey) -> None:
        if self._explicit[key] <= 1:
            self._explicit.pop(key, None)
        else:
            self._explicit[key] -= 1

    def _has_conflict(self, key: GroupKey) -> bool:
        return bool(self._explicit[key]) or self._conflicting(key)

    def is_inflight(self, key: GroupKey) -> bool:
        return key in self._jobs

    def is_open_request_inflight(self, key: GroupKey) -> bool:
        entry = self._jobs.get(key)
        return entry is not None and isinstance(entry[0], _Job)

    def _check(
        self, job: _Job, message: NormalizedMessage, *, decision_phase: bool = True,
    ) -> tuple[DecisionStatus | None, GroupContextSnapshot | None]:
        candidate = job.candidate
        if job.invalidated is not None:
            return job.invalidated, None
        if self._closed:
            return DecisionStatus.CANCELLED, None
        if not self._authorized(candidate.key):
            return DecisionStatus.UNAUTHORIZED, None
        if decision_phase and self._clock() - candidate.created_at >= self.config.candidate_ttl:
            job.diagnostic_reason = "candidate_expired"
            return DecisionStatus.EXPIRED, None
        if self._has_conflict(candidate.key):
            return DecisionStatus.SUPERSEDED, None
        snapshot = self._snapshot(candidate.key)
        if snapshot is None:
            job.diagnostic_reason = "context_unavailable"
            return DecisionStatus.WINDOW_EVICTED, None
        if not any(item is message for item in snapshot.messages):
            job.diagnostic_reason = "target_replaced" if any(
                item.message_id == message.message_id for item in snapshot.messages
            ) else "target_missing"
            return DecisionStatus.WINDOW_EVICTED, None
        return None, snapshot

    def _prepare(self, job: _Job, message: NormalizedMessage) -> tuple[DecisionStatus | None, SocialContext | None]:
        status, snapshot = self._check(job, message)
        if status is not None:
            return status, None
        assert snapshot is not None
        try:
            return None, build_decision_context(snapshot, job.candidate, message, self.config)
        except ValueError:
            return DecisionStatus.INVALID_CONTEXT, None

    @property
    def _conversation_ttl(self) -> float:
        return min(self.config.candidate_ttl, _CONVERSATION_TTL)

    def _conversation_allowed(self, key: GroupKey) -> bool:
        config = self._conversation_config
        return (
            config is not None and config.enabled and key.chat_id in config.transfer_group_allowlist
            and key.chat_id in self.config.transfer_group_allowlist
            and self._conversation_authorized is not None and self._conversation_authorized(key)
        )

    def _conversation_remaining(self, job: _ConversationJob) -> float:
        return job.candidate.created_at + self._conversation_ttl - self._clock()

    def _conversation_budget(self, job: _ConversationJob) -> DecisionStatus | None:
        self.prune()
        config = self._conversation_config
        assert config is not None
        limit = HourlyLimit(config.max_per_group_hour, config.max_global_hour)
        used = HourlyLimit(self._conversation_by_group[job.candidate.group_key], len(self._conversation_attempts))
        reason = limit.rejection(used.per_group, used.global_limit)
        if reason is None:
            return None
        self._trace_budget(job, BudgetCheck(
            "classification", SoftBudgetPlan("none", None, "hard_gate", limit, None, False),
            limit, used, reason,
        ))
        return DecisionStatus(reason)

    def _budget_plan(self, key: GroupKey) -> SoftBudgetPlan | None:
        if self._budget_policy is None:
            return None
        try:
            plan = self._budget_policy(key)
            if plan is None or type(plan) is SoftBudgetPlan:
                return plan
        except Exception:
            pass
        return self._fixed_budget_fallback()

    def _fixed_budget_fallback(self) -> SoftBudgetPlan:
        config = self._conversation_config
        assert config is not None
        return SoftBudgetPlan(
            "none", None, "policy_error", HourlyLimit(config.max_per_group_hour, config.max_global_hour), None, False,
        )

    def _trace_budget(self, job: _ConversationJob, check: BudgetCheck) -> None:
        if self._on_budget_check is not None:
            candidate = job.candidate
            try:
                self._on_budget_check(self._mode, candidate.group_key, candidate.candidate_type, candidate.candidate_id, check)
            except Exception:
                pass

    def _soft_classification_budget(self, job: _ConversationJob) -> DecisionStatus | None:
        key = job.candidate.group_key
        plan = self._budget_plan(key)
        if plan is None:
            return None
        used = HourlyLimit(self._conversation_by_group[key], len(self._conversation_attempts))
        reason = plan.classifications.rejection(used.per_group, used.global_limit) if plan.adaptive else None
        self._trace_budget(job, BudgetCheck(
            "classification", plan, plan.classifications, used, f"soft_{reason}" if reason else "accepted",
        ))
        return DecisionStatus(reason) if reason is not None else None

    def _check_conversation(
        self, job: _ConversationJob, *, decision_phase: bool = True,
    ) -> tuple[DecisionStatus | None, GroupContextSnapshot | None]:
        candidate = job.candidate
        key = candidate.group_key
        if job.invalidated is not None:
            return job.invalidated, None
        if self._closed:
            return DecisionStatus.CANCELLED, None
        if self.config.mode != self._mode:
            return DecisionStatus.MODE_LIMITED, None
        if not self._conversation_allowed(key):
            return DecisionStatus.UNAUTHORIZED, None
        if decision_phase and self._conversation_remaining(job) <= 0:
            return DecisionStatus.EXPIRED, None
        if self._explicit[key] or self._conversation_conflicting(key):
            return DecisionStatus.SUPERSEDED, None
        snapshot = self._conversation_snapshot(key)
        if snapshot is None:
            job.diagnostic_reason = "context_unavailable"
            return DecisionStatus.STALE_CONTEXT, None
        if not candidate.matches(snapshot):
            job.diagnostic_reason = self._trace_trigger_mismatch(candidate, snapshot)
            return DecisionStatus.STALE_CONTEXT, None
        if job.started is not None and snapshot.revision != job.revision:
            job.diagnostic_reason = "revision_changed"
            return DecisionStatus.STALE_CONTEXT, None
        return None, snapshot

    async def _run_conversation(self, job: _ConversationJob) -> None:
        status, snapshot = self._check_conversation(job)
        if status is not None:
            self._trace_checkpoint(job, status)
            self._record_conversation(job, status)
            return
        assert snapshot is not None
        try:
            packed = build_conversation_context(snapshot, job.candidate, self.config)
        except (ValueError, RecursionError):
            if job.candidate.candidate_type == "conversation_continuation" and snapshot.revision != job.candidate.context_revision:
                job.diagnostic_reason = "revision_changed"
            self._trace_checkpoint(job, DecisionStatus.INVALID_CONTEXT)
            self._record_conversation(job, DecisionStatus.INVALID_CONTEXT)
            return
        status, latest = self._check_conversation(job)
        if status is not None or latest is None or latest.revision != packed.context.revision:
            if status is None and latest is not None:
                job.diagnostic_reason = "revision_changed"
            self._trace_checkpoint(job, status or DecisionStatus.STALE_CONTEXT)
            self._record_conversation(job, status or DecisionStatus.STALE_CONTEXT)
            return
        self._trace_checkpoint(job)
        key = job.candidate.group_key
        if (limited := self._conversation_budget(job)) is not None:
            self._record_conversation(job, limited)
            return
        now = self._clock()
        remaining = self._conversation_remaining(job)
        if remaining <= 0:
            self._record_conversation(job, DecisionStatus.EXPIRED)
            return
        if not self._begin_conversation_request(job):
            self._record_conversation(job, DecisionStatus.UNAUTHORIZED)
            return
        if (limited := self._soft_classification_budget(job)) is not None:
            self._record_conversation(job, limited)
            return
        self._conversation_attempts.append((now, key))
        self._conversation_by_group[key] += 1
        is_continuation = job.candidate.candidate_type == "conversation_continuation"
        if self._freshness_shadow is not None and not is_continuation:
            job.freshness_packed = packed
            try:
                job.freshness_original = self._freshness_shadow.capture(latest)
            except Exception:
                pass
        del snapshot, latest
        status, response = await self._request_decision(
            job, packed.context, min(self.config.timeout_seconds, _CONVERSATION_TIMEOUT, remaining),
            prompt=CONTINUATION_DECISION_PROMPT if is_continuation else CONVERSATION_DECISION_PROMPT,
        )
        decided_at = self._clock()
        decision = None
        if response is not None:
            try:
                decision = validate_conversation_decision(
                    response, trigger_labels=packed.trigger_labels,
                    candidate_type=job.candidate.candidate_type,
                )
            except (ValueError, RecursionError):
                status = DecisionStatus.INVALID_OUTPUT
        job.model_status = status
        invalidated, _ = self._check_conversation(job)
        self._trace_checkpoint(job, invalidated)
        self._observe_freshness(job, FreshnessStage.AFTER_CLASSIFICATION, invalidated, decision)
        job.valid_decision = None if invalidated else decision
        self._record_conversation(job, invalidated or status, job.valid_decision)
        if job.valid_decision is not None:
            await self._conversation_decided(job, packed, job.valid_decision, decided_at)

    def _begin_conversation_request(self, job: _ConversationJob) -> bool:
        return True

    def _freshness_deadline(self, job: _ConversationJob) -> float:
        return job.candidate.created_at + self._conversation_ttl

    def _observe_freshness(
        self, job: _ConversationJob, phase: FreshnessStage, status: str | None,
        decision: ConversationDecision | None, *, applicable: bool = True,
    ) -> None:
        observer, packed = self._freshness_shadow, job.freshness_packed
        if observer is None or packed is None:
            return
        try:
            key = job.candidate.group_key
            now = self._clock()
            strict_reason = str(job.diagnostic_reason or status) if status is not None else "accepted"
            classification_available = False
            config = self._conversation_config
            if phase is FreshnessStage.AFTER_CLASSIFICATION and config is not None and self._budget_policy is None:
                recent = [group for ts, group in self._conversation_attempts if now - ts < 3600]
                classification_available = (
                    len(recent) < config.max_global_hour and recent.count(key) < config.max_per_group_hour
                )
            checks = FreshnessChecks(
                now, self._conversation_allowed(key), self._jobs.get(key, (None, None))[0] is job,
                bool(self._explicit[key]) or self._conversation_conflicting(key),
                applicable and not self._closed and (status is None or strict_reason == "revision_changed"),
                decision.action if decision is not None else None,
                classification_available, min(self.config.timeout_seconds, _CONVERSATION_TIMEOUT),
            )
            observer.submit(FreshnessSample(
                job.freshness_original, job.candidate, packed, self.config, decision, job.freshness_generation,
                job.decision_id, self._mode, phase, strict_reason, checks,
                lambda: not self._closed and self._conversation_allowed(key),
                job.candidate.created_at + self._conversation_ttl, self._freshness_deadline(job),
            ))
        except Exception:
            pass

    async def _conversation_decided(
        self, job: _ConversationJob, packed: ConversationDecisionContext,
        decision: ConversationDecision, decided_at: float,
    ) -> None:
        """Shadow ends at the decision record. Only Active implements the next stage."""

    async def _run(self, job: _Job, message: NormalizedMessage) -> None:
        status, context = self._prepare(job, message)
        self._trace_checkpoint(job, status)
        if status is not None:
            self._record(job, status)
            return
        assert context is not None
        status, decision = await self._decide(job, context, self.config.timeout_seconds)
        invalidated, _ = self._check(job, message)
        self._trace_checkpoint(job, invalidated)
        self._record(job, invalidated or status, None if invalidated else decision)

    async def _decide(
        self, job: _Job, context: SocialContext, timeout_seconds: float,
    ) -> tuple[DecisionStatus, SocialDecision | None]:
        status, response = await self._request_decision(
            job, context, timeout_seconds, prompt=DECISION_PROMPT,
        )
        if response is None:
            return status, None
        try:
            return status, validate_decision(response)
        except (ValueError, RecursionError):
            return DecisionStatus.INVALID_OUTPUT, None

    async def _request_decision(
        self, job: _Job | _ConversationJob, context: SocialContext, timeout_seconds: float, *,
        prompt: str,
    ) -> tuple[DecisionStatus, LLMResponse | None]:
        job.revision, job.messages, job.chars = context.revision, context.message_count, context.char_count
        job.payload_bytes = context.serialized_bytes
        job.started = self._clock()
        if isinstance(job, _ConversationJob):
            self._record_conversation(job, DecisionStatus.STARTED)
        job.phase = "during_classification"
        self._trace(job, "classification_gate", "accepted", "accepted")
        self._trace(job, "classification", "started", "started", timings_ms={
            "candidate_to_classification": self._milliseconds(job.started, job.candidate.created_at),
        })
        try:
            async with asyncio.timeout(timeout_seconds) as deadline:
                response = await self._client.chat([
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": context.payload},
                ])
            if deadline.expired():
                raise TimeoutError
        except asyncio.CancelledError:
            self._trace_classification_end(job, DecisionStatus.CANCELLED)
            raise
        except (TimeoutError, LLMTimeoutError):
            status = DecisionStatus.TIMEOUT
        except LLMResponseError:
            status = DecisionStatus.INVALID_OUTPUT
        except Exception:
            status = DecisionStatus.MODEL_ERROR
        else:
            job.usage = response.usage
            self._trace_classification_end(job, None, truncated=response.finish_reason == "length")
            return DecisionStatus.DECIDED, response
        self._trace_classification_end(job, status)
        return status, None

    def _finish(self, key: GroupKey, job: _Job | _ConversationJob, task: asyncio.Task[None]) -> None:
        entry = self._jobs.get(key)
        if entry is not None and entry[1] is task:
            del self._jobs[key]
        if task.cancelled():
            status = job.invalidated or DecisionStatus.CANCELLED
        elif task.exception() is not None:
            status = DecisionStatus.MODEL_ERROR
        else:
            return
        if isinstance(job, _ConversationJob):
            self._interrupted_conversation(job, status)
        else:
            self._interrupted(job, status)

    def _interrupted(self, job: _Job, status: DecisionStatus) -> None:
        self._record(job, status)

    def _interrupted_conversation(self, job: _ConversationJob, status: DecisionStatus) -> None:
        self._record_conversation(job, status)

    def _record(self, job: _Job, status: DecisionStatus, decision: SocialDecision | None = None) -> None:
        self._trace_decision(job, status, decision)
        self._on_result(DecisionRecord(
            job.decision_id, job.candidate.key, job.candidate.rule, status, job.revision,
            job.messages, job.chars, job.payload_bytes, int(job.started is not None),
            0.0 if job.started is None else self._clock() - job.started, job.usage, decision, len(self._jobs),
        ))

    def _record_conversation(
        self, job: _ConversationJob, status: DecisionStatus, decision: ConversationDecision | None = None,
    ) -> None:
        self._trace_decision(job, status, decision)
        if self._on_conversation_result is not None:
            self._on_conversation_result(ConversationDecisionRecord(
                job.decision_id, job.candidate.candidate_id, job.candidate.group_key, status, job.model_status,
                job.revision, job.messages, job.chars, job.payload_bytes, int(job.started is not None),
                0.0 if job.started is None else self._clock() - job.started, job.usage, decision, len(self._jobs),
                self._conversation_by_group[job.candidate.group_key], len(self._conversation_attempts),
                self._mode, job.candidate.candidate_type,
                self._conversation_id(job.candidate),
            ))

    def _conversation_id(self, candidate: ObservationCandidate) -> str | None:
        return None

    def _trace(
        self, job: _Job | _ConversationJob, stage: str, outcome: str, reason: str, *,
        phase: str | None = None, timings_ms: dict[str, float] | None = None,
    ) -> None:
        telemetry = self._telemetry
        if telemetry is None:
            return
        candidate = job.candidate
        if isinstance(job, _ConversationJob):
            key, path = candidate.group_key, candidate.candidate_type
            candidate_id = candidate.candidate_id
            conversation_id = self._conversation_id(candidate) or getattr(job, "opened_conversation_id", None)
        else:
            key, path = candidate.key, "open_request"
            candidate_id = telemetry.legacy_candidate_id(candidate)
            conversation_id = None
        telemetry.emit(
            self._mode, path, stage, outcome, reason, key=key,
            candidate_id=candidate_id, decision_id=job.decision_id, conversation_id=conversation_id,
            phase=phase, timings_ms=timings_ms,
        )

    @staticmethod
    def _milliseconds(end: float, start: float) -> float:
        return (end - start) * 1000

    def _trace_trigger_mismatch(self, candidate: ObservationCandidate, snapshot: GroupContextSnapshot) -> str:
        if self._telemetry is None or snapshot.key != candidate.group_key or snapshot.revision < candidate.context_revision:
            return "context_stale"
        stored = {message.message_id: message for message in snapshot.messages}
        if any(message_id not in stored for message_id in candidate.trigger_message_ids):
            return "target_missing"
        if any(stored[message_id] is not original() for message_id, original in zip(
            candidate.trigger_message_ids, candidate._trigger_refs,
        )):
            return "target_replaced"
        return "context_stale"

    def _trace_checkpoint(self, job: _Job | _ConversationJob, status: DecisionStatus | None = None) -> None:
        if self._telemetry is None:
            return
        if status is None:
            self._trace(job, "context", "accepted", "accepted", phase=job.phase)
        elif not job.failed_checkpoint:
            job.failed_checkpoint = True
            self._trace(job, "context", "rejected", job.diagnostic_reason or status, phase=job.phase)

    def _trace_classification_end(
        self, job: _Job | _ConversationJob, status: DecisionStatus | None, *, truncated: bool = False,
    ) -> None:
        if self._telemetry is not None and job.started is not None:
            reason = status or ("output_truncated" if truncated else "returned")
            self._trace(
                job, "classification", "returned" if status is None else "rejected", reason,
                timings_ms={"classification": self._milliseconds(self._clock(), job.started)},
            )

    def _trace_decision(
        self, job: _Job | _ConversationJob, status: DecisionStatus, decision: SocialDecision | ConversationDecision | None,
    ) -> None:
        if self._telemetry is None or status == DecisionStatus.STARTED:
            return
        if job.invalidated is not None:
            self._trace_checkpoint(job, status)
        if job.started is None:
            self._trace(job, "classification_gate", "rejected", job.diagnostic_reason or status)
        elif decision is None:
            self._trace(job, "classification_result", "rejected", job.diagnostic_reason or status)
        else:
            self._trace(job, "classification_result", decision.action.value, decision.reason.value)
        if self._mode == "shadow":
            if decision is not None:
                status = "shadow" if decision.action == "respond" else "silent"
            self._trace_final(job, status)

    def _trace_final(self, job: _Job | _ConversationJob, status: str) -> None:
        if self._telemetry is None or job.trace_finalized or status == DecisionStatus.DUPLICATE:
            return
        job.trace_finalized = True
        outcome = {
            "delivery_ok": "confirmed", "delivery_failed": "failed", "delivery_uncertain": "uncertain",
            "silent": "silent", "shadow": "shadow", "disabled": "local_only",
            "cancelled": "cancelled", "cancelled_before_send": "cancelled",
        }.get(status, "rejected")
        if status == "delivery_failed" and not getattr(getattr(job, "action", None), "attempted", False):
            outcome = "rejected"
        timings = {"total": self._milliseconds(self._clock(), job.candidate.created_at)}
        if isinstance(job, _ConversationJob) and job.candidate.candidate_type == "conversation_continuation":
            timings["continuation_total"] = timings["total"]
        self._trace(job, "final", outcome, job.diagnostic_reason or status, timings_ms=timings)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._freshness_shadow is not None:
            self._freshness_shadow.close()
        tasks = [task for _, task in self._jobs.values()]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._jobs.clear()
            self._explicit.clear()
            self._consumed.clear()
            self._conversation_consumed.clear()
            self._conversation_attempts.clear()
            self._conversation_by_group.clear()
            await self._client.aclose()
