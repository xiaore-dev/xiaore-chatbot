"""Coalesce ordinary group messages into local-only observation candidates."""

import asyncio
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from typing import Literal
from unicodedata import category
from uuid import uuid4
from weakref import ReferenceType, ref

from .buffer_runtime import TimerLoop, _TimerHandle
from .group_context import GroupContextSnapshot, GroupKey
from .observation_config import ObservationConfig, ObservationPlan, ObservationTiming
from .perception import NormalizedMessage
from .social_gate import CandidatePolicy


_HOUR = 3600.0

type FinishReason = Literal["quiet", "deadline", "capacity", "addressed_to_bot"]
type CancelReason = Literal[
    "explicit_task", "open_request", "unauthorized", "stale_context", "state_expired", "shutdown",
]
type BudgetReason = Literal["cooldown", "group_rate_limited", "global_rate_limited", "budget_capacity"]
type EventReason = FinishReason | CancelReason | BudgetReason | Literal[
    "eligible", "invalid_message", "private", "self_message", "other_bot", "not_plain_text",
    "command", "truncated", "duplicate", "pending_capacity", "insufficient_messages",
]
type EventStatus = Literal["created", "merged", "candidate", "discarded", "cancelled", "rejected"]


@dataclass(frozen=True, slots=True)
class ObservationCandidate:
    candidate_id: str
    group_key: GroupKey = field(repr=False)
    trigger_message_ids: tuple[int, ...] = field(repr=False)
    context_revision: int
    distinct_speaker_count: int
    batch_started_at: float
    created_at: float
    _trigger_refs: tuple[ReferenceType[NormalizedMessage], ...] = field(default=(), repr=False, compare=False)
    addressed_message_id: int | None = field(default=None, repr=False)
    candidate_type: Literal["general_conversation"] = field(default="general_conversation", init=False)

    @property
    def message_count(self) -> int:
        return len(self.trigger_message_ids)

    def matches(self, snapshot: GroupContextSnapshot) -> bool:
        return (
            snapshot.key == self.group_key and snapshot.revision >= self.context_revision
            and bool(self.trigger_message_ids) and len(self.trigger_message_ids) == len(self._trigger_refs)
            and (self.addressed_message_id is None or self.addressed_message_id in self.trigger_message_ids)
            and _retains_triggers(snapshot, zip(self.trigger_message_ids, self._trigger_refs))
        )


@dataclass(frozen=True, slots=True)
class ObservationEvent:
    status: EventStatus
    reason: EventReason
    key: GroupKey = field(repr=False)
    message_count: int
    distinct_speaker_count: int
    waited_seconds: float
    pending_groups: int
    group_used: int
    global_used: int
    budget_groups: int
    candidate: ObservationCandidate | None = field(default=None, repr=False)
    batch_id: str | None = None
    plan: ObservationPlan | None = None


@dataclass(slots=True)
class _ConversationState:
    started_at: float
    updated_at: float
    timing: ObservationTiming
    plan: ObservationPlan | None
    batch_id: str | None
    messages: dict[int, ReferenceType[NormalizedMessage]] = field(default_factory=dict, repr=False)
    speakers: set[int] = field(default_factory=set, repr=False)
    timer_token: object | None = None
    timer: _TimerHandle | None = None


def _message_rejection(
    message: NormalizedMessage, *, revision: int, truncated: bool, other_bot: bool,
) -> EventReason | None:
    if message.chat_type != "group":
        return "private"
    if str(message.sender_id) == message.bot_id:
        return "self_message"
    if other_bot:
        return "other_bot"
    if message.mentions or message.reply_to is not None or not message.segment_types or any(
        kind != "text" for kind in message.segment_types
    ):
        return "not_plain_text"
    if truncated:
        return "truncated"
    text = message.text
    if (
        type(revision) is not int or revision <= 0 or not isinstance(text, str) or not text.strip()
        or any(category(char) in {"Cc", "Cs"} and char not in "\t\r\n" for char in text)
    ):
        return "invalid_message"
    if text.lstrip().startswith("/"):
        return "command"
    if CandidatePolicy.match(message) is not None:
        return "open_request"
    return None


def _retains_triggers(
    snapshot: GroupContextSnapshot, triggers: Iterable[tuple[int, ReferenceType[NormalizedMessage]]],
) -> bool:
    live = {message.message_id: message for message in snapshot.messages}
    # Another event with the same ID cannot take the original trigger's place.
    return all((message := reference()) is not None and live.get(message_id) is message
               for message_id, reference in triggers)


class ObservationScheduler:
    """Own one pending window per group. Mutations and accounting run without awaits."""

    def __init__(
        self, config: ObservationConfig, *,
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        authorized: Callable[[GroupKey], bool],
        conflicting: Callable[[GroupKey], bool],
        on_event: Callable[[ObservationEvent], None],
        open_request_inflight: Callable[[GroupKey], bool] | None = None,
        loop: TimerLoop | None = None,
        timing_policy: Callable[[GroupKey], ObservationPlan | None] | None = None,
        trace_fixed_timing: bool = False,
    ) -> None:
        self.config = config
        self._snapshot = snapshot
        self._authorized = authorized
        self._conflicting = conflicting
        self._open_request_inflight = open_request_inflight
        self._on_event = on_event
        self._loop = loop if loop is not None else asyncio.get_running_loop()
        self._fixed_timing = ObservationTiming.from_config(config)
        self._timing_policy = timing_policy
        self._trace_fixed_timing = trace_fixed_timing
        self._pending: dict[GroupKey, _ConversationState] = {}
        self._priority: Counter[GroupKey] = Counter()
        self._priority_overflow = 0
        # Keep the quota ledger independent of transient conversation state.
        self._groups: dict[GroupKey, deque[float]] = {}
        self._admissions: deque[tuple[float, GroupKey]] = deque()
        self._closed = False

    def _allowed(self, key: GroupKey) -> bool:
        return (
            not self._closed and self.config.enabled and key.chat_id in self.config.group_allowlist
            and self._authorized(key)
        )

    def _conflict(self, key: GroupKey) -> CancelReason | None:
        if self._priority_overflow or self._priority[key] or self._conflicting(key):
            return "explicit_task"
        if self._open_request_inflight is not None and self._open_request_inflight(key):
            return "open_request"
        return None

    def begin_explicit(self, key: GroupKey) -> Callable[[], None] | None:
        if not self._allowed(key):
            return None
        if key not in self._priority and len(self._priority) >= self.config.max_tracked_groups:
            # No extra per-group state. Pause local observations until excess work drains.
            self._priority_overflow += 1
            for pending_key in tuple(self._pending):
                self.cancel(pending_key)
            return self._end_priority_overflow
        self._priority[key] += 1
        self.cancel(key)
        return partial(self._end_explicit, key)

    def _end_explicit(self, key: GroupKey) -> None:
        if self._priority[key] <= 1:
            self._priority.pop(key, None)
        else:
            self._priority[key] -= 1

    def _end_priority_overflow(self) -> None:
        if self._priority_overflow:
            self._priority_overflow -= 1

    def is_direct_address(
        self, message: NormalizedMessage, *, revision: int, truncated: bool, other_bot: bool,
    ) -> bool:
        return self.config.matches_direct_address(message.text) and _message_rejection(
            message, revision=revision, truncated=truncated, other_bot=other_bot,
        ) is None

    def offer(
        self, message: NormalizedMessage, *, revision: int, truncated: bool = False, other_bot: bool = False,
        explicit_pending: bool = False,
    ) -> None:
        if self._closed or not self.config.enabled:
            return
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        if not self._allowed(key):
            self.cancel(key, "unauthorized")
            self._report("rejected", "unauthorized", key)
            return

        reason = _message_rejection(message, revision=revision, truncated=truncated, other_bot=other_bot)
        if reason is not None:
            if reason == "open_request":
                self.cancel(key, "open_request")
            self._report("rejected", reason, key)
            return
        if (conflict := "explicit_task" if explicit_pending else self._conflict(key)) is not None:
            self.cancel(key, conflict)
            self._report("rejected", conflict, key)
            return

        direct_address = self.config.matches_direct_address(message.text)
        now = self._loop.time()
        state = self._pending.get(key)
        if state is not None and message.message_id in state.messages:
            self._report("rejected", "duplicate", key, state)
            return
        if state is not None:
            due = self._due(state, now)
            if due == "state_expired":
                self.cancel(key, due)
                state = None
            elif due is not None:
                self._finish(key, due)
                state = None

        status: EventStatus = "merged"
        if state is None:
            plan = None if direct_address else self._resolve_timing(key)
            if plan is None and self._trace_fixed_timing:
                plan = ObservationPlan(self._fixed_timing, None, None, "direct_address" if direct_address else "fixed")
            timing = plan.timing if plan is not None else self._fixed_timing
            if (budget := self._budget_reason(key, now, timing.cooldown_seconds, direct_address=direct_address)) is not None:
                self._report("rejected", budget, key)
                return
            if len(self._pending) >= min(self.config.max_pending_groups, self.config.max_tracked_groups):
                self._report("rejected", "pending_capacity", key)
                return
            state = _ConversationState(now, now, timing, plan, uuid4().hex if plan is not None else None)
            self._pending[key] = state
            status = "created"
        state.messages[message.message_id] = ref(message)
        state.speakers.add(message.sender_id)
        state.updated_at = now
        self._report(status, "eligible", key, state)
        if direct_address:
            self._finish(key, "addressed_to_bot", addressed_message_id=message.message_id)
        elif len(state.messages) >= self.config.max_messages:
            self._finish(key, "capacity")
        elif state.timer is None:
            self._schedule(key, state)

    def _resolve_timing(self, key: GroupKey) -> ObservationPlan | None:
        if self._timing_policy is None:
            return None
        try:
            plan = self._timing_policy(key)
            if plan is None or plan.timing.within(self.config):
                return plan
        except Exception:
            pass
        return ObservationPlan(self._fixed_timing, None, None, "policy_error")

    def cancel(self, key: GroupKey, reason: CancelReason = "explicit_task") -> None:
        if (state := self._take(key)) is not None:
            self._report("cancelled", reason, key, state)

    def context_changed(self, key: GroupKey) -> None:
        state = self._pending.get(key)
        if state is not None and self._valid_snapshot(key, state) is None:
            self.cancel(key, "stale_context")

    def prune(self) -> None:
        now = self._loop.time()
        self._prune_budget(now)
        for key, state in tuple(self._pending.items()):
            if not self._allowed(key):
                self.cancel(key, "unauthorized")
            elif (conflict := self._conflict(key)) is not None:
                self.cancel(key, conflict)
            elif now >= state.updated_at + self.config.state_ttl:
                self.cancel(key, "state_expired")
            else:
                self.context_changed(key)

    def close(self) -> None:
        self._closed = True
        for key in tuple(self._pending):
            self.cancel(key, "shutdown")
        self._priority.clear()
        self._priority_overflow = 0
        self._groups.clear()
        self._admissions.clear()

    def _due(self, state: _ConversationState, now: float) -> FinishReason | Literal["state_expired"] | None:
        if now >= state.updated_at + self.config.state_ttl:
            return "state_expired"
        if now >= state.started_at + state.timing.max_wait_seconds:
            return "deadline"
        if now >= state.updated_at + state.timing.quiet_seconds:
            return "quiet"
        return None

    def _schedule(self, key: GroupKey, state: _ConversationState) -> None:
        deadline = min(
            state.updated_at + state.timing.quiet_seconds, state.started_at + state.timing.max_wait_seconds,
            state.updated_at + self.config.state_ttl,
        )
        token = state.timer_token = object()
        state.timer = self._loop.call_at(deadline, partial(self._timer_fired, key, token))

    def _timer_fired(self, key: GroupKey, token: object) -> None:
        state = self._pending.get(key)
        if self._closed or state is None or state.timer_token is not token:
            return
        state.timer = None
        state.timer_token = None
        if not self._allowed(key):
            self.cancel(key, "unauthorized")
        elif (conflict := self._conflict(key)) is not None:
            self.cancel(key, conflict)
        else:
            due = self._due(state, self._loop.time())
            if due is None:
                # A later message moved the quiet deadline; rearm the same window.
                self._schedule(key, state)
            elif due == "state_expired":
                self.cancel(key, due)
            else:
                self._finish(key, due)

    def _take(self, key: GroupKey) -> _ConversationState | None:
        state = self._pending.pop(key, None)
        if state is not None and state.timer is not None:
            state.timer.cancel()
        return state

    def _valid_snapshot(self, key: GroupKey, state: _ConversationState) -> GroupContextSnapshot | None:
        snapshot = self._snapshot(key)
        if snapshot is None or snapshot.key != key or not _retains_triggers(snapshot, state.messages.items()):
            return None
        return snapshot

    def _finish(self, key: GroupKey, reason: FinishReason, *, addressed_message_id: int | None = None) -> None:
        state = self._take(key)
        if state is None:
            return
        if not self._allowed(key):
            self._report("cancelled", "unauthorized", key, state)
        elif (conflict := self._conflict(key)) is not None:
            self._report("cancelled", conflict, key, state)
        elif addressed_message_id is None and len(state.messages) < state.timing.min_messages:
            self._report("discarded", "insufficient_messages", key, state)
        elif (snapshot := self._valid_snapshot(key, state)) is None:
            self._report("cancelled", "stale_context", key, state)
        else:
            now = self._loop.time()
            if (budget := self._budget_reason(
                key, now, state.timing.cooldown_seconds, direct_address=addressed_message_id is not None,
            )) is not None:
                self._report("discarded", budget, key, state)
                return
            self._groups.setdefault(key, deque()).append(now)
            self._admissions.append((now, key))
            candidate = ObservationCandidate(
                uuid4().hex, key, tuple(state.messages), snapshot.revision, len(state.speakers),
                state.started_at, now, _trigger_refs=tuple(state.messages.values()),
                addressed_message_id=addressed_message_id,
            )
            self._report("candidate", reason, key, state, candidate)

    def _budget_reason(
        self, key: GroupKey, now: float, cooldown_seconds: float, *, direct_address: bool,
    ) -> BudgetReason | None:
        self._prune_budget(now)
        group = self._groups.get(key)
        if group is not None:
            if not direct_address and now - group[-1] < cooldown_seconds:
                return "cooldown"
            if len(group) >= self.config.max_per_group_hour:
                return "group_rate_limited"
        if len(self._admissions) >= self.config.max_global_hour:
            return "global_rate_limited"
        if group is None and len(self._groups) >= self.config.max_tracked_groups:
            return "budget_capacity"
        return None

    def _prune_budget(self, now: float) -> None:
        while self._admissions and now - self._admissions[0][0] >= _HOUR:
            _, key = self._admissions.popleft()
            group = self._groups[key]
            group.popleft()
            if not group:
                del self._groups[key]

    def _report(
        self, status: EventStatus, reason: EventReason, key: GroupKey, state: _ConversationState | None = None,
        candidate: ObservationCandidate | None = None,
    ) -> None:
        self._on_event(ObservationEvent(
            status, reason, key, len(state.messages) if state else 0, len(state.speakers) if state else 0,
            self._loop.time() - state.started_at if state else 0.0, len(self._pending),
            len(self._groups.get(key, ())), len(self._admissions), len(self._groups), candidate,
            batch_id=state.batch_id if state else None, plan=state.plan if state else None,
        ))
