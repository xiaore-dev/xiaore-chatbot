import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from .group_context import GroupContextSnapshot, GroupKey
from .message_buffer import BufferedMessage, BufferUpdate, FrozenBatch, MessageBufferConfig, PendingTurn, PendingTurnManager


class _TimerHandle(Protocol):
    def cancel(self) -> None: ...


class TimerLoop(Protocol):
    def time(self) -> float: ...
    def call_at(self, when: float, callback: Callable[[], None], /) -> _TimerHandle: ...


@dataclass(frozen=True, slots=True)
class _Timer:
    token: object
    deadline: float
    handle: _TimerHandle


@dataclass(slots=True)
class _Job:
    batch: FrozenBatch
    started: bool = False
    task: asyncio.Task[None] | None = None


class BufferScheduler:
    """Own live timers and dispatched tasks for one application lifecycle."""

    def __init__(
        self,
        config: MessageBufferConfig,
        *,
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        dispatch: Callable[[FrozenBatch, GroupContextSnapshot], Awaitable[None]],
        on_update: Callable[[BufferUpdate, GroupKey | None], None],
        loop: TimerLoop | None = None,
    ) -> None:
        self._loop = loop if loop is not None else asyncio.get_running_loop()
        self._pending = PendingTurnManager(config, clock=self._loop.time)
        self._snapshot = snapshot
        self._dispatch = dispatch
        self._report = on_update
        self._timers: dict[GroupKey, _Timer] = {}
        self._jobs: dict[GroupKey, _Job] = {}
        # Bound ownership even if transport acknowledgements for busy replies stall.
        self._max_owned = config.max_pending_groups + 3
        self._closed = False

    def has_pending(self, key: GroupKey) -> bool:
        return self._pending.get(key) is not None

    def has_waiting(self, key: GroupKey) -> bool:
        job = self._jobs.get(key)
        return self.has_pending(key) or (job is not None and not job.started)

    def offer(self, part: BufferedMessage, *, source: Literal["mention"] | None) -> None:
        if self._closed:
            return
        message = part.message
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        if key in self._jobs:
            if source is not None:
                self._report(BufferUpdate("rejected", "dispatch_in_progress", self._jobs[key].batch.turn), key)
            return
        if (
            source is not None and not self.has_pending(key)
            and len(self._pending) + len(self._jobs) >= self._max_owned
        ):
            self._report(BufferUpdate("rejected", "scheduler_capacity"), key)
            return
        update = self._pending.offer(part, source=source)
        self._apply(update, key=key, exclude_from_snapshot=message.message_id)

    def cancel(self, key: GroupKey, sender_id: int) -> None:
        update = self._pending.cancel(key, sender_id)
        if update is not None:
            self._apply(update)
            return
        job = self._jobs.get(key)
        if (
            job is not None and not job.started and job.batch.turn.sender_id == sender_id
            and job.task is not None and not job.task.cancelling()
        ):
            job.task.cancel()
            self._report(BufferUpdate("cancelled", "explicit_command", job.batch.turn), key)

    def _apply(
        self, update: BufferUpdate, *, key: GroupKey | None = None, exclude_from_snapshot: int | None = None,
    ) -> None:
        if update.status != "ignored":
            self._report(update, update.turn.key if update.turn is not None else key)
        if update.batch is not None:
            batch = update.batch
            self._cancel_timer(batch.turn.key)
            if update.status != "frozen":
                self._report(BufferUpdate("frozen", batch.reason, batch.turn), batch.turn.key)
            snapshot = self._snapshot(batch.turn.key)
            if snapshot is None:
                self._report(BufferUpdate("discarded", "context_unavailable", batch.turn), batch.turn.key)
                return
            if exclude_from_snapshot is not None:
                snapshot = replace(snapshot, messages=tuple(
                    message for message in snapshot.messages if message.message_id != exclude_from_snapshot
                ))
            self._start_job(batch, snapshot)
        elif update.turn is not None:
            if update.status in {"created", "appended"}:
                self._ensure_timer(update.turn)
            elif update.status in {"discarded", "cancelled"}:
                self._cancel_timer(update.turn.key)

    def _ensure_timer(self, turn: PendingTurn) -> None:
        existing = self._timers.get(turn.key)
        if existing is not None and existing.deadline <= turn.deadline:
            return
        self._cancel_timer(turn.key)
        key, pending_turn_id, token = turn.key, turn.pending_turn_id, object()
        handle = self._loop.call_at(turn.deadline, lambda: self._timer_fired(key, pending_turn_id, token))
        self._timers[key] = _Timer(token, turn.deadline, handle)

    def _timer_fired(self, key: GroupKey, pending_turn_id: str, token: object) -> None:
        timer = self._timers.get(key)
        if self._closed or timer is None or timer.token is not token:
            return
        del self._timers[key]
        update = self._pending.freeze_due(key, pending_turn_id)
        if update is not None:
            self._apply(update)
        elif (turn := self._pending.get(key)) is not None and turn.pending_turn_id == pending_turn_id:
            self._ensure_timer(turn)

    def _cancel_timer(self, key: GroupKey) -> None:
        if (timer := self._timers.pop(key, None)) is not None:
            timer.handle.cancel()

    def _start_job(self, batch: FrozenBatch, snapshot: GroupContextSnapshot) -> None:
        key = batch.turn.key
        job = _Job(batch)
        self._jobs[key] = job
        task = asyncio.create_task(self._run_job(job, snapshot), name="chatbot-buffer-dispatch")
        job.task = task
        task.add_done_callback(lambda _: self._forget_job(job))

    async def _run_job(self, job: _Job, snapshot: GroupContextSnapshot) -> None:
        try:
            if self._closed:
                return
            job.started = True
            try:
                await self._dispatch(job.batch, snapshot)
            except Exception:
                self._report(BufferUpdate("discarded", "dispatch_error", job.batch.turn), job.batch.turn.key)
        finally:
            self._forget_job(job)

    def _forget_job(self, job: _Job) -> None:
        key = job.batch.turn.key
        if self._jobs.get(key) is job:
            del self._jobs[key]

    async def aclose(self) -> None:
        self._closed = True
        for key in tuple(self._timers):
            self._cancel_timer(key)
        for turn in self._pending.close():
            self._report(BufferUpdate("cancelled", "shutdown", turn), turn.key)
        tasks = []
        for job in self._jobs.values():
            if job.task is None or job.task.done():
                continue
            if not job.task.cancelling():
                self._report(BufferUpdate("cancelled", "shutdown", job.batch.turn), job.batch.turn.key)
                job.task.cancel()
            tasks.append(job.task)
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._jobs.clear()
