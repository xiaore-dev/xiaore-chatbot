"""Run active candidates on the bounded social runtime, without an Agent session."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from uuid import uuid4

from .action_gate import ActionGate, ActionGateResult, ActiveConfig
from .agent.llm_client import LLMClient, TokenUsage
from .decision_runtime import DecisionRecord, DecisionStatus, ShadowRuntime, _Job
from .group_context import GroupContextSnapshot, GroupKey
from .perception import NormalizedMessage
from .social_decision import DecisionAction, DecisionConfig, SocialDecision
from .social_gate import SocialCandidate
from .social_reply import ReplyResult, ReplyStatus, SocialReplyGenerator, validate_reply_text


class DeliveryStatus(StrEnum):
    OK = "delivery_ok"
    FAILED = "delivery_failed"
    UNCERTAIN = "delivery_uncertain"
    CANCELLED = "cancelled_before_send"
    BLOCKED = "blocked_by_explicit_task"


# The sender must call admit immediately before entering the transport.
SendText = Callable[[GroupKey, str, Callable[[], bool]], Awaitable[DeliveryStatus]]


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


@dataclass(slots=True)
class _ActiveJob(_Job):
    social_action_id: str = field(default_factory=lambda: uuid4().hex)
    snapshot_revision: int | None = None
    decision_recorded: bool = False
    gate: ActionGateResult | None = None
    reply: ReplyResult | None = field(default=None, repr=False)
    reply_started: float | None = None
    attempted: bool = False


class ActiveRuntime(ShadowRuntime):
    _mode = "active"

    def __init__(
        self, config: DecisionConfig, client: LLMClient, *,
        active: ActiveConfig, reply: SocialReplyGenerator,
        send: SendText, on_action: Callable[[ActionRecord], None],
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        authorized: Callable[[GroupKey], bool], conflicting: Callable[[GroupKey], bool],
        on_result: Callable[[DecisionRecord], None],
        clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(
            config, client, snapshot=snapshot,
            authorized=lambda key: key.chat_id in active.group_allowlist and authorized(key),
            conflicting=conflicting, on_result=on_result, clock=clock,
        )
        self._active_config = active
        self._gate = ActionGate(active, decision_ttl=config.candidate_ttl, clock=self._clock)
        self._reply = reply
        self._send = send
        self._on_action = on_action
        self._sleep = sleep

    def _new_job(self, candidate: SocialCandidate) -> _ActiveJob:
        return _ActiveJob(candidate, revision=candidate.context_revision)

    @property
    def _replay_ttl(self) -> float:
        return max(self.config.candidate_ttl, self._active_config.max_age_seconds)

    def _offer_conflict(self, key: GroupKey) -> DecisionStatus | None:
        return DecisionStatus.SUPERSEDED if self._has_conflict(key) else None

    def prune(self) -> None:
        super().prune()
        self._gate.prune()

    def context_changed(self, key: GroupKey) -> None:
        entry = self._jobs.get(key)
        if entry is not None:
            job, _ = entry
            assert isinstance(job, _ActiveJob)
            if job.snapshot_revision is not None:
                self._invalidate(key, DecisionStatus.STALE_CONTEXT)

    def _invalidate(self, key: GroupKey, status: DecisionStatus) -> None:
        if (entry := self._jobs.get(key)) is not None:
            job, _ = entry
            assert isinstance(job, _ActiveJob)
            if not job.attempted:
                super()._invalidate(key, status)

    def _remaining(self, job: _ActiveJob, limit: float) -> float:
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
            return DecisionStatus.UNAUTHORIZED, None
        if self._remaining(job, self._active_config.max_age_seconds) <= 0:
            return DecisionStatus.EXPIRED, None
        assert snapshot is not None
        if job.snapshot_revision is not None and snapshot.revision != job.snapshot_revision:
            return DecisionStatus.STALE_CONTEXT, None
        return None, snapshot

    async def _run(self, job: _ActiveJob, message: NormalizedMessage) -> None:
        decision_lifetime = min(self.config.candidate_ttl, self._active_config.max_age_seconds)
        settle_remaining = self._remaining(job, self._active_config.settle_seconds)
        if settle_remaining > 0:
            await self._sleep(min(settle_remaining, max(0, self._remaining(job, decision_lifetime))))
        status, context = self._prepare(job, message)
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
        if invalidated is not None or decision is None:
            self._record(job, invalidated or status)
            return

        self._record(job, status, decision)
        if decision.action == DecisionAction.SILENT:
            self._report(job, "silent")
            return
        job.gate = self._evaluate(job, decision, decided_at)
        if not job.gate.allowed:
            self._report(job, job.gate.reason)
            return

        job.reply_started = self._clock()
        job.reply = await self._reply.generate(
            context, remaining_seconds=self._remaining(job, self._active_config.max_age_seconds),
        )
        status, _ = self._check(job, message, decision_phase=False)
        if status is not None:
            self._report(job, self._action_status(status))
        elif job.reply.status != ReplyStatus.SEND:
            self._report(job, job.reply.status)
        else:
            await self._deliver(job, message, decision, decided_at)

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

    async def _deliver(
        self, job: _ActiveJob, message: NormalizedMessage, decision: SocialDecision, decided_at: float,
    ) -> None:
        assert job.reply is not None and job.reply.text is not None
        status: str | None = None
        try:
            text = validate_reply_text(job.reply.text, max_reply_chars=self._active_config.max_reply_chars)
        except ValueError:
            self._report(job, ReplyStatus.INVALID_OUTPUT)
            return

        def admit() -> bool:
            nonlocal status
            if job.attempted:
                return False
            invalidated, _ = self._check(job, message, decision_phase=False)
            if invalidated is not None:
                status = self._action_status(invalidated)
                return False
            # This check and attempt registration share one event-loop step with
            # explicit admission and the transport entry. No caller waits for a slot.
            job.gate = self._evaluate(job, decision, decided_at, record_attempt=True)
            if not job.gate.allowed:
                status = job.gate.reason
                return False
            job.attempted = True
            return True

        delivery = await self._send(job.candidate.key, text, admit)
        if status is not None:
            delivery_status = status
        elif job.attempted or delivery == DeliveryStatus.FAILED:
            delivery_status = delivery
        else:
            delivery_status = DeliveryStatus.CANCELLED
        self._report(job, delivery_status)

    def _record(self, job: _ActiveJob, status: DecisionStatus, decision: SocialDecision | None = None) -> None:
        super()._record(job, status, decision)
        job.decision_recorded = True
        if status != DecisionStatus.DECIDED:
            self._report(job, self._action_status(status))

    def _interrupted(self, job: _ActiveJob, status: DecisionStatus) -> None:
        job.invalidated = status
        if job.decision_recorded:
            self._report(job, DeliveryStatus.UNCERTAIN if job.attempted else self._action_status(status))
        else:
            self._record(job, status)

    @staticmethod
    def _action_status(status: DecisionStatus) -> str:
        if status == DecisionStatus.SUPERSEDED:
            return DeliveryStatus.BLOCKED
        if status == DecisionStatus.CANCELLED:
            return DeliveryStatus.CANCELLED
        return status

    def _report(self, job: _ActiveJob, status: str) -> None:
        reply = job.reply
        self._on_action(ActionRecord(
            job.decision_id, job.social_action_id, job.candidate.key, job.candidate.rule, job.revision,
            status, job.gate, reply.status if reply else None, reply.usage if reply else None,
            len(reply.text or "") if reply else 0,
            reply.model_calls if reply else int(job.reply_started is not None),
            reply.latency if reply else 0.0 if job.reply_started is None else self._clock() - job.reply_started,
            job.attempted, job.invalidated,
        ))

    async def aclose(self) -> None:
        if self._closed:
            return
        try:
            await super().aclose()
        finally:
            self._gate.clear()
            await self._reply.aclose()
