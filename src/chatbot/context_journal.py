"""Bounded, in-memory evidence of D2 mutations. The journal never owns message text."""

from collections import deque
from dataclasses import dataclass, field
from uuid import uuid4
from weakref import ReferenceType, ref

from .context_delta import MAX_CONTEXT_CHANGES, ChangeKind, ContextChange, ContextPoint, DeltaStatus, build_context_delta
from .group_context import GroupContextSnapshot, GroupKey
from .perception import NormalizedMessage


@dataclass(frozen=True, slots=True)
class _Frame:
    key: GroupKey = field(repr=False)
    instance: str = field(repr=False)
    cursor: int
    revision: int
    expires_at: float
    messages: tuple[ReferenceType[NormalizedMessage], ...] = field(repr=False)

    def point(self, run_id: str) -> ContextPoint | None:
        messages = tuple(reference() for reference in self.messages)
        if any(message is None for message in messages):
            return None
        return ContextPoint(GroupContextSnapshot(self.key, messages, self.revision), run_id, self.instance, self.cursor)


@dataclass(frozen=True, slots=True)
class _Change:
    before: _Frame
    after: _Frame
    kind: ChangeKind


@dataclass(slots=True)
class _History:
    current: _Frame
    changes: deque[_Change]


@dataclass(frozen=True, slots=True)
class JournalEvidence:
    current: ContextPoint | None = field(repr=False)
    local_status: DeltaStatus
    changes: tuple[ContextChange, ...] = field(default=(), repr=False)
    platform_verified: bool = False


class ContextChangeJournal:
    """Collect over the D2 lifecycle. Platform coverage is supplied separately.

    Only a trusted synthetic input source currently attests platform coverage.
    The QQ plugin always constructs this with the default unverified coverage.
    """

    def __init__(self, *, max_changes: int = MAX_CONTEXT_CHANGES, platform_verified: bool = False) -> None:
        if type(max_changes) is not int or not 1 <= max_changes <= MAX_CONTEXT_CHANGES:
            raise ValueError("Invalid journal capacity")
        self._max_changes = max_changes
        self._platform_verified = platform_verified is True
        self._run_id = uuid4().hex
        self._groups: dict[GroupKey, _History] = {}

    def record(
        self, key: GroupKey, mutation: str, snapshot: GroupContextSnapshot | None, expires_at: float,
    ) -> None:
        if snapshot is None:
            self._groups.pop(key, None)
            return
        history = self._groups.get(key)
        if history is None or mutation == "created":
            self._groups[key] = _History(
                _Frame(key, uuid4().hex, 0, snapshot.revision, expires_at, tuple(map(ref, snapshot.messages))),
                deque(maxlen=self._max_changes),
            )
            return
        before = history.current
        after = _Frame(key, before.instance, before.cursor + 1, snapshot.revision, expires_at,
                       tuple(map(ref, snapshot.messages)))
        kind = {
            "appended": ChangeKind.APPEND,
            "capacity": ChangeKind.CAPACITY,
            "expired": ChangeKind.EXPIRY,
            "metadata": ChangeKind.METADATA,
        }[mutation]
        history.changes.append(_Change(before, after, kind))
        history.current = after

    def boundary(self, bot_id: str, key: GroupKey | None = None) -> None:
        """End evidence at a connection transition or an observed ambiguous notice."""
        if key is not None:
            self._groups.pop(key, None)
        else:
            for known in tuple(self._groups):
                if known.platform == "qq" and known.bot_id == bot_id:
                    del self._groups[known]

    def observe_duplicate(self, message: NormalizedMessage, now: float) -> None:
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        point = self.checkpoint(key, now)
        if point is not None and any(
            previous.message_id == message.message_id and previous != message for previous in point.snapshot.messages
        ):
            self.boundary(message.bot_id, key)

    def checkpoint(self, key: GroupKey, now: float) -> ContextPoint | None:
        history = self._groups.get(key)
        if history is None or now >= history.current.expires_at:
            return None
        return history.current.point(self._run_id)

    def stamp(self, key: GroupKey, now: float) -> tuple[str, int] | None:
        history = self._groups.get(key)
        if history is None or now >= history.current.expires_at:
            return None
        return history.current.instance, history.current.cursor

    def evidence(self, original: ContextPoint, now: float) -> JournalEvidence:
        key = original.snapshot.key
        current = self.checkpoint(key, now)
        if current is None:
            return JournalEvidence(None, DeltaStatus.SNAPSHOT_UNAVAILABLE)
        if original.run_id != current.run_id or original.group_instance != current.group_instance:
            return JournalEvidence(current, DeltaStatus.SCOPE_MISMATCH)
        if original.cursor == current.cursor:
            status = build_context_delta(original, current, source_verified=True).status
            return JournalEvidence(current, status, platform_verified=self._platform_verified)
        changes = tuple(change for change in self._groups[key].changes if change.after.cursor > original.cursor)
        if not changes or changes[0].before.cursor != original.cursor:
            return JournalEvidence(current, DeltaStatus.CHAIN_DISCONTINUOUS)
        points = [original]
        for change in changes:
            point = change.after.point(self._run_id)
            if point is None:
                return JournalEvidence(current, DeltaStatus.CHAIN_DISCONTINUOUS)
            points.append(point)
        verified = tuple(
            ContextChange(before, after, change.kind)
            for before, after, change in zip(points, points[1:], changes)
        )
        # The caller's baseline must also match the actual journal frame.
        first = changes[0].before
        if original.snapshot.revision != first.revision or len(original.snapshot.messages) != len(first.messages) or any(
            message is not reference() for message, reference in zip(original.snapshot.messages, first.messages)
        ):
            return JournalEvidence(current, DeltaStatus.CHAIN_DISCONTINUOUS)
        status = build_context_delta(original, current, verified, source_verified=True).status
        return JournalEvidence(current, status, verified if status is DeltaStatus.COMPLETE else (), self._platform_verified)

    def clear(self) -> None:
        self._groups.clear()
