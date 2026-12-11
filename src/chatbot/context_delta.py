"""Offline evidence for changes between two retained group snapshots."""

from dataclasses import dataclass, field
from enum import StrEnum

from .group_context import GroupContextSnapshot, GroupKey, _MAX_RECORD_CHARS, _valid_key, _valid_message
from .perception import NormalizedMessage


MAX_CONTEXT_CHANGES = 16
_MAX_SNAPSHOT_MESSAGES = 256


class ChangeKind(StrEnum):
    APPEND = "append"
    METADATA = "metadata"
    CORRECTION = "correction"
    RECALL = "recall"
    EXPIRY = "expiry"
    CAPACITY = "capacity"
    TRUNCATED = "truncated"
    UNKNOWN = "unknown"


class DeltaStatus(StrEnum):
    COMPLETE = "complete"
    SNAPSHOT_UNAVAILABLE = "snapshot_unavailable"
    INVALID_SNAPSHOT = "invalid_snapshot"
    SCOPE_MISMATCH = "scope_mismatch"
    SOURCE_UNVERIFIED = "source_unverified"
    CAPACITY_EXCEEDED = "capacity_exceeded"
    CHAIN_DISCONTINUOUS = "chain_discontinuous"
    INVALID_CHANGE = "invalid_change"
    CHANGE_UNVERIFIABLE = "change_unverifiable"


@dataclass(frozen=True, slots=True)
class ContextPoint:
    """A snapshot bound to an instance of a group and a group-local cursor."""

    snapshot: GroupContextSnapshot = field(repr=False)
    run_id: str = field(repr=False)
    group_instance: str = field(repr=False)
    cursor: int


@dataclass(frozen=True, slots=True)
class ContextChange:
    before: ContextPoint = field(repr=False)
    after: ContextPoint = field(repr=False)
    kind: ChangeKind


@dataclass(frozen=True, slots=True)
class ContextDelta:
    original: ContextPoint = field(repr=False)
    current: ContextPoint | None = field(repr=False)
    status: DeltaStatus
    # Endpoint observations remain useful even when the intervening chain is unknown.
    observed_added_ids: tuple[int, ...] = field(default=(), repr=False)
    observed_removed_ids: tuple[int, ...] = field(default=(), repr=False)
    observed_replaced_ids: tuple[int, ...] = field(default=(), repr=False)
    verified_changes: tuple[ContextChange, ...] = field(default=(), repr=False)
    verified_appends: tuple[NormalizedMessage, ...] = field(default=(), repr=False)

    @property
    def verified_kinds(self) -> tuple[ChangeKind, ...]:
        return tuple(change.kind for change in self.verified_changes)


def _scope(point: ContextPoint) -> tuple[GroupKey, str, str]:
    return point.snapshot.key, point.run_id, point.group_instance


def _messages(point: ContextPoint) -> dict[int, NormalizedMessage] | None:
    if type(point) is not ContextPoint or type(point.snapshot) is not GroupContextSnapshot:
        return None
    snapshot = point.snapshot
    if (
        type(snapshot.key) is not GroupKey or not _valid_key(snapshot.key)
        or type(point.run_id) is not str or not 0 < len(point.run_id) <= 128
        or type(point.group_instance) is not str or not 0 < len(point.group_instance) <= 128
        or type(point.cursor) is not int or point.cursor < 0
        or type(snapshot.revision) is not int or snapshot.revision <= 0
        or type(snapshot.messages) is not tuple or not 0 < len(snapshot.messages) <= _MAX_SNAPSHOT_MESSAGES
    ):
        return None
    messages = {}
    key = snapshot.key
    for message in snapshot.messages:
        if (
            type(message) is not NormalizedMessage or message.chat_type != "group"
            or type(message.chat_id) is not int or type(message.platform) is not str or type(message.bot_id) is not str
            or (message.platform, message.bot_id, message.chat_id) != (key.platform, key.bot_id, key.chat_id)
            or not _valid_message(message, _MAX_RECORD_CHARS) or message.message_id in messages
        ):
            return None
        messages[message.message_id] = message
    return messages


def _same_messages(left: tuple[NormalizedMessage, ...], right: tuple[NormalizedMessage, ...]) -> bool:
    return len(left) == len(right) and all(old is new for old, new in zip(left, right))


def same_context_point(left: ContextPoint, right: ContextPoint) -> bool:
    """Compare already validated checkpoints, preserving message identity and order."""
    return (
        _scope(left) == _scope(right) and left.cursor == right.cursor
        and left.snapshot.revision == right.snapshot.revision
        and _same_messages(left.snapshot.messages, right.snapshot.messages)
    )


def _is_valid_transition(
    kind: ChangeKind, before: tuple[NormalizedMessage, ...], after: tuple[NormalizedMessage, ...],
    previous: dict[int, NormalizedMessage],
) -> bool:
    if kind is ChangeKind.METADATA:
        return _same_messages(before, after)
    if kind is ChangeKind.CORRECTION:
        return (
            len(before) == len(after)
            and all(old.message_id == new.message_id for old, new in zip(before, after))
            and sum(old is not new for old, new in zip(before, after)) == 1
        )
    if kind is ChangeKind.APPEND:
        return (
            len(after) == len(before) + 1 and _same_messages(before, after[:-1])
            and after[-1].message_id not in previous
        )
    if kind is ChangeKind.CAPACITY:
        # D2 trims the oldest prefix in the same operation that appends a message.
        return (
            len(after) <= len(before) and after[-1].message_id not in previous
            and _same_messages(before[len(before) - len(after) + 1:], after[:-1])
        )
    if kind is ChangeKind.EXPIRY:
        return len(after) < len(before) and _same_messages(before[-len(after):], after)
    if kind is ChangeKind.RECALL:
        remaining = {message.message_id for message in after}
        return len(after) == len(before) - 1 and _same_messages(
            tuple(message for message in before if message.message_id in remaining), after,
        )
    return False


def build_context_delta(
    original: ContextPoint,
    current: ContextPoint | None,
    changes: tuple[ContextChange, ...] = (),
    *,
    source_verified: bool = False,
) -> ContextDelta:
    """Validate a supplied local trail within its attested source coverage.

    A verified source must account for all relevant mutations between the two
    checkpoints, including a verified empty interval. The existing D2 snapshots
    alone supply no such attestation, and this function does not prove upstream coverage.
    """
    original_messages = _messages(original)
    current_messages = _messages(current) if current is not None else None
    if original_messages is None or (current is not None and current_messages is None):
        return ContextDelta(original, current, DeltaStatus.INVALID_SNAPSHOT)
    if current is None or current_messages is None:
        return ContextDelta(original, current, DeltaStatus.SNAPSHOT_UNAVAILABLE)
    if _scope(original) != _scope(current):
        return ContextDelta(original, current, DeltaStatus.SCOPE_MISMATCH)

    endpoint_diff = (
        tuple(message_id for message_id in current_messages if message_id not in original_messages),
        tuple(message_id for message_id in original_messages if message_id not in current_messages),
        tuple(
            message_id for message_id, message in original_messages.items()
            if message_id in current_messages and current_messages[message_id] is not message
        ),
    )
    status, appends = _verify_trail(original, current, changes, source_verified, original_messages)
    return ContextDelta(original, current, status, *endpoint_diff,
                        changes if status is DeltaStatus.COMPLETE else (), appends)


def _verify_trail(
    original: ContextPoint, current: ContextPoint, changes: tuple[ContextChange, ...],
    source_verified: bool, previous: dict[int, NormalizedMessage],
) -> tuple[DeltaStatus, tuple[NormalizedMessage, ...]]:
    if source_verified is not True:
        return DeltaStatus.SOURCE_UNVERIFIED, ()
    if type(changes) is not tuple:
        return DeltaStatus.INVALID_CHANGE, ()
    if len(changes) > MAX_CONTEXT_CHANGES:
        return DeltaStatus.CAPACITY_EXCEEDED, ()

    point = original
    appends = []
    for change in changes:
        if type(change) is not ContextChange or type(change.kind) is not ChangeKind:
            return DeltaStatus.INVALID_CHANGE, ()
        if _messages(change.before) is None or (updated := _messages(change.after)) is None:
            return DeltaStatus.INVALID_CHANGE, ()
        if (
            not same_context_point(point, change.before) or _scope(point) != _scope(change.after)
            or change.after.cursor != point.cursor + 1 or change.after.snapshot.revision <= point.snapshot.revision
        ):
            return DeltaStatus.CHAIN_DISCONTINUOUS, ()
        if change.kind in (ChangeKind.UNKNOWN, ChangeKind.TRUNCATED):
            return DeltaStatus.CHANGE_UNVERIFIABLE, ()
        if not _is_valid_transition(change.kind, point.snapshot.messages, change.after.snapshot.messages, previous):
            return DeltaStatus.INVALID_CHANGE, ()
        if change.kind in (ChangeKind.APPEND, ChangeKind.CAPACITY):
            appends.append(change.after.snapshot.messages[-1])
        point, previous = change.after, updated

    if not same_context_point(point, current):
        return DeltaStatus.CHAIN_DISCONTINUOUS, ()
    return DeltaStatus.COMPLETE, tuple(appends)
