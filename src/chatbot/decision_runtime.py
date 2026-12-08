"""Own bounded social decisions for one event loop."""

import asyncio
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from uuid import uuid4

from .agent.errors import LLMResponseError, LLMTimeoutError
from .agent.llm_client import LLMClient, TokenUsage
from .group_context import GroupContextSnapshot, GroupKey
from .perception import NormalizedMessage
from .social_context import SocialContext
from .social_decision import DECISION_PROMPT, DecisionConfig, SocialDecision, build_decision_context, validate_decision
from .social_gate import CandidateRule, SocialCandidate


class DecisionStatus(StrEnum):
    DECIDED = "decided"
    TIMEOUT = "timeout"
    INVALID_OUTPUT = "invalid_output"
    UNAUTHORIZED = "unauthorized"
    EXPIRED = "expired"
    WINDOW_EVICTED = "window_evicted"
    BUSY = "busy"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"
    MODEL_ERROR = "model_error"
    INVALID_CONTEXT = "invalid_context"
    DUPLICATE = "duplicate"
    STALE_CONTEXT = "stale_context"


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


@dataclass(slots=True)
class _Job:
    candidate: SocialCandidate
    decision_id: str = field(default_factory=lambda: uuid4().hex)
    invalidated: DecisionStatus | None = None
    revision: int = 0
    messages: int = 0
    chars: int = 0
    payload_bytes: int = 0
    started: float | None = None
    usage: TokenUsage | None = None


class ShadowRuntime:
    _mode = "shadow"

    def __init__(
        self, config: DecisionConfig, client: LLMClient, *,
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        authorized: Callable[[GroupKey], bool],
        conflicting: Callable[[GroupKey], bool],
        on_result: Callable[[DecisionRecord], None],
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.config = config
        self._client = client
        self._snapshot = snapshot
        self._authorized = authorized
        self._conflicting = conflicting
        self._on_result = on_result
        self._clock = clock
        self._jobs: dict[GroupKey, tuple[_Job, asyncio.Task[None]]] = {}
        self._explicit: Counter[GroupKey] = Counter()
        self._consumed: OrderedDict[tuple[GroupKey, int], float] = OrderedDict()
        self._closed = False

    def offer(self, candidate: SocialCandidate, message: NormalizedMessage, *, truncated: bool = False) -> None:
        if self._closed or self.config.mode != self._mode:
            return
        job = self._new_job(candidate)
        now = self._clock()
        if now - candidate.created_at >= self.config.candidate_ttl:
            self._record(job, DecisionStatus.EXPIRED)
            return
        self.prune()
        identity = (candidate.key, candidate.message_id)
        if identity in self._consumed:
            self._record(job, DecisionStatus.DUPLICATE)
            return
        # Refuse new work at capacity so replay protection is never evicted early.
        if len(self._consumed) >= 4096:
            self._record(job, DecisionStatus.BUSY)
            return
        self._consumed[identity] = now + self._replay_ttl
        if not self._authorized(candidate.key):
            self._record(job, DecisionStatus.UNAUTHORIZED)
        elif (conflict := self._offer_conflict(candidate.key)) is not None:
            self._record(job, conflict)
        elif len(self._jobs) >= self.config.max_inflight or candidate.key in self._jobs:
            self._record(job, DecisionStatus.BUSY)
        elif truncated:
            self._record(job, DecisionStatus.INVALID_CONTEXT)
        else:
            task = asyncio.create_task(self._run(job, message), name=f"chatbot-social-{self._mode}")
            self._jobs[candidate.key] = job, task
            task.add_done_callback(lambda finished: self._finish(job, finished))

    def _new_job(self, candidate: SocialCandidate) -> _Job:
        return _Job(candidate, revision=candidate.context_revision)

    @property
    def _replay_ttl(self) -> float:
        return self.config.candidate_ttl

    def _offer_conflict(self, key: GroupKey) -> DecisionStatus | None:
        return DecisionStatus.BUSY if self._has_conflict(key) else None

    def prune(self) -> None:
        now = self._clock()
        while self._consumed and next(iter(self._consumed.values())) <= now:
            self._consumed.popitem(last=False)

    def begin_explicit(self, key: GroupKey) -> None:
        if self._closed:
            return
        self._explicit[key] += 1
        self._invalidate(key, DecisionStatus.SUPERSEDED)

    def _invalidate(self, key: GroupKey, status: DecisionStatus) -> None:
        if (entry := self._jobs.get(key)) is not None:
            job, task = entry
            if job.invalidated is None and not task.done():
                job.invalidated = status
                task.cancel()

    def end_explicit(self, key: GroupKey) -> None:
        if self._explicit[key] <= 1:
            self._explicit.pop(key, None)
        else:
            self._explicit[key] -= 1

    def _has_conflict(self, key: GroupKey) -> bool:
        return bool(self._explicit[key]) or self._conflicting(key)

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
            return DecisionStatus.EXPIRED, None
        if self._has_conflict(candidate.key):
            return DecisionStatus.SUPERSEDED, None
        snapshot = self._snapshot(candidate.key)
        if snapshot is None or not any(item is message for item in snapshot.messages):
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

    async def _run(self, job: _Job, message: NormalizedMessage) -> None:
        status, context = self._prepare(job, message)
        if status is not None:
            self._record(job, status)
            return
        assert context is not None
        status, decision = await self._decide(job, context, self.config.timeout_seconds)
        invalidated, _ = self._check(job, message)
        self._record(job, invalidated or status, None if invalidated else decision)

    async def _decide(
        self, job: _Job, context: SocialContext, timeout_seconds: float,
    ) -> tuple[DecisionStatus, SocialDecision | None]:
        job.revision, job.messages, job.chars = context.revision, context.message_count, context.char_count
        job.payload_bytes = context.serialized_bytes
        job.started = self._clock()
        decision = None
        try:
            async with asyncio.timeout(timeout_seconds) as deadline:
                response = await self._client.chat([
                    {"role": "system", "content": DECISION_PROMPT},
                    {"role": "user", "content": context.payload},
                ])
            if deadline.expired():
                raise TimeoutError
        except asyncio.CancelledError:
            raise
        except (TimeoutError, LLMTimeoutError):
            status = DecisionStatus.TIMEOUT
        except LLMResponseError:
            status = DecisionStatus.INVALID_OUTPUT
        except Exception:
            status = DecisionStatus.MODEL_ERROR
        else:
            job.usage = response.usage
            try:
                decision = validate_decision(response, max_output_tokens=self.config.max_output_tokens)
            except (ValueError, RecursionError):
                status = DecisionStatus.INVALID_OUTPUT
            else:
                status = DecisionStatus.DECIDED
        return status, decision

    def _finish(self, job: _Job, task: asyncio.Task[None]) -> None:
        self._jobs.pop(job.candidate.key, None)
        if task.cancelled():
            self._interrupted(job, job.invalidated or DecisionStatus.CANCELLED)
        elif task.exception() is not None:
            self._interrupted(job, DecisionStatus.MODEL_ERROR)

    def _interrupted(self, job: _Job, status: DecisionStatus) -> None:
        self._record(job, status)

    def _record(self, job: _Job, status: DecisionStatus, decision: SocialDecision | None = None) -> None:
        self._on_result(DecisionRecord(
            job.decision_id, job.candidate.key, job.candidate.rule, status, job.revision,
            job.messages, job.chars, job.payload_bytes, int(job.started is not None),
            0.0 if job.started is None else self._clock() - job.started, job.usage, decision, len(self._jobs),
        ))

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        tasks = [task for _, task in self._jobs.values()]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._jobs.clear()
            self._explicit.clear()
            self._consumed.clear()
            await self._client.aclose()
