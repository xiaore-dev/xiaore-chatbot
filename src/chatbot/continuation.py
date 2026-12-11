"""Bounded state for follow-ups to confirmed outbound group conversation replies."""

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Literal
from unicodedata import category, normalize
from uuid import uuid4
from weakref import ref

from .group_context import GroupContextSnapshot, GroupKey, _valid_key
from .observation_runtime import ObservationCandidate
from .perception import (
    NormalizedMessage, SocialConfigurationError, read_social_allowlist, read_social_flag, read_social_number,
)
from .social_gate import CandidatePolicy


_PREFIX = "SOCIAL_CONVERSATION_CONTINUATION_"
_MAX_ID = 2**63 - 1
_MIN_ID = -(2**63)
_MAX_OUTBOUND_CHARS = 300
_MAX_PARTICIPANTS = 12


@dataclass(frozen=True, slots=True)
class ContinuationConfig:
    enabled: bool = False
    group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    decision_transfer_group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    reply_transfer_group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    active_group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    window_seconds: float = 15.0
    max_age_seconds: float = 60.0
    max_turns: int = 3
    max_evaluations: int = 3
    cooldown_seconds: float = 3.0
    max_groups: int = 64

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError(f"{_PREFIX}ENABLED 必须是布尔值")
        for name, groups in (
            ("GROUP_ALLOWLIST", self.group_allowlist),
            ("DECISION_TRANSFER_GROUP_ALLOWLIST", self.decision_transfer_group_allowlist),
            ("REPLY_TRANSFER_GROUP_ALLOWLIST", self.reply_transfer_group_allowlist),
            ("ACTIVE_GROUP_ALLOWLIST", self.active_group_allowlist),
        ):
            if type(groups) is not frozenset or len(groups) > 256 or any(
                type(group) is not int or not 0 < group <= _MAX_ID for group in groups
            ):
                raise SocialConfigurationError(f"{_PREFIX}{name} 必须包含至多 256 个有效群号")
        for name, value, minimum, maximum in (
            ("WINDOW_SECONDS", self.window_seconds, 0.1, 60),
            ("MAX_AGE_SECONDS", self.max_age_seconds, 0.1, 120),
            ("COOLDOWN_SECONDS", self.cooldown_seconds, 0, 60),
        ):
            if type(value) not in (int, float) or not minimum <= value <= maximum:
                raise SocialConfigurationError(f"{_PREFIX}{name} 必须在 {minimum} 到 {maximum} 秒之间")
        for name, value, maximum in (
            ("MAX_TURNS", self.max_turns, 10), ("MAX_EVALUATIONS", self.max_evaluations, 10),
            ("MAX_GROUPS", self.max_groups, 256),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise SocialConfigurationError(f"{_PREFIX}{name} 必须是 1 到 {maximum} 的整数")
        if self.window_seconds > self.max_age_seconds:
            raise SocialConfigurationError(f"{_PREFIX}WINDOW_SECONDS 不能超过接话整段时限")
        if self.max_turns > self.max_evaluations:
            raise SocialConfigurationError(f"{_PREFIX}MAX_TURNS 不能超过接话评估次数上限")

    @property
    def allowed_groups(self) -> frozenset[int]:
        return (
            self.group_allowlist & self.decision_transfer_group_allowlist
            & self.reply_transfer_group_allowlist & self.active_group_allowlist
        )

    def allows(self, key: GroupKey) -> bool:
        return (
            self.enabled and key.chat_id in self.group_allowlist
            and key.chat_id in self.decision_transfer_group_allowlist
            and key.chat_id in self.reply_transfer_group_allowlist
            and key.chat_id in self.active_group_allowlist
        )

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "ContinuationConfig":
        defaults = cls()

        def number[N: (float, int)](name: str, default: N, convert: type[N]) -> N:
            return read_social_number(settings, f"{_PREFIX}{name}", default, convert)

        return cls(
            enabled=read_social_flag(settings, f"{_PREFIX}ENABLED"),
            group_allowlist=read_social_allowlist(settings, f"{_PREFIX}GROUP_ALLOWLIST"),
            decision_transfer_group_allowlist=read_social_allowlist(
                settings, f"{_PREFIX}DECISION_TRANSFER_GROUP_ALLOWLIST",
            ),
            reply_transfer_group_allowlist=read_social_allowlist(settings, f"{_PREFIX}REPLY_TRANSFER_GROUP_ALLOWLIST"),
            active_group_allowlist=read_social_allowlist(settings, f"{_PREFIX}ACTIVE_GROUP_ALLOWLIST"),
            window_seconds=number("WINDOW_SECONDS", defaults.window_seconds, float),
            max_age_seconds=number("MAX_AGE_SECONDS", defaults.max_age_seconds, float),
            max_turns=number("MAX_TURNS", defaults.max_turns, int),
            max_evaluations=number("MAX_EVALUATIONS", defaults.max_evaluations, int),
            cooldown_seconds=number("COOLDOWN_SECONDS", defaults.cooldown_seconds, float),
            max_groups=number("MAX_GROUPS", defaults.max_groups, int),
        )


@dataclass(frozen=True, slots=True)
class ContinuationAnchor:
    conversation_id: str
    generation: int
    started_at: float
    confirmed_at: float
    window_deadline: float
    hard_deadline: float
    message_id: int = field(repr=False)
    text: str = field(repr=False)
    participants: frozenset[int] = field(repr=False)
    successful_turns: int


@dataclass(frozen=True, slots=True, kw_only=True)
class ContinuationCandidate(ObservationCandidate):
    anchor: ContinuationAnchor = field(repr=False)
    sender_id: int = field(repr=False)
    quoted: bool
    candidate_type: Literal["conversation_continuation"] = field(default="conversation_continuation", init=False)


@dataclass(frozen=True, slots=True)
class ContinuationEvent:
    kind: str
    reason: str
    key: GroupKey = field(repr=False)
    conversation_id: str
    candidate_id: str | None
    successful_turns: int
    evaluations: int
    send_attempts: int
    remaining_seconds: float
    quoted: bool | None


@dataclass(slots=True)
class _Evaluation:
    candidate: ContinuationCandidate = field(repr=False)
    attempted: bool = False
    finished: bool = False


@dataclass(slots=True)
class _Window:
    anchor: ContinuationAnchor = field(repr=False)
    evaluations: dict[int, _Evaluation] = field(default_factory=dict, repr=False)
    rejections: set[str] = field(default_factory=set, repr=False)
    send_attempts: int = 0


def _valid_receipt(message_id: object, text: object) -> bool:
    return (
        type(message_id) is int and _MIN_ID <= message_id <= _MAX_ID
        and type(text) is str and len(text) <= _MAX_OUTBOUND_CHARS and bool(text.strip())
    )


def _message_kind(message: NormalizedMessage, *, truncated: bool, other_bot: bool) -> str:
    if str(message.sender_id) == message.bot_id or other_bot:
        return "other_bot"
    text = message.text
    if truncated or type(text) is not str or not text.strip() or any(
        category(char) in {"Cc", "Cs"} and char not in "\t\r\n" for char in text
    ):
        return "invalid_text"
    plain = normalize("NFKC", text).casefold()
    if plain.lstrip().startswith("/") or "[cq:" in plain:
        return "invalid_text"
    kinds = message.segment_types
    if kinds and all(kind == "text" for kind in kinds) and not message.mentions and message.reply_to is None:
        return "open_request" if CandidatePolicy.match(message) is not None else "plain"
    if len(kinds) >= 2 and kinds[0] == "reply" and message.reply_to is not None:
        text_start = 2 if kinds[1] == "at" and message.mentions == (message.bot_id,) else 1
        if (text_start == 2 or not message.mentions) and len(kinds) > text_start and all(
            kind == "text" for kind in kinds[text_start:]
        ):
            plain_message = replace(message, segment_types=("text",), mentions=(), reply_to=None)
            return "open_request" if CandidatePolicy.match(plain_message) is not None else "quote"
    return "invalid_segments"


class ContinuationStateManager:
    """Own one expiring window per group, with synchronous state and quota updates."""

    def __init__(
        self, config: ContinuationConfig, *, authorized: Callable[[GroupKey], bool],
        clock: Callable[[], float] = monotonic, on_event: Callable[[ContinuationEvent], None] | None = None,
        on_rejection: Callable[[str], None] | None = None,
    ) -> None:
        self._config = config
        self._allowed_groups = config.allowed_groups
        self._authorized = authorized
        self._clock = clock
        self._on_event = on_event
        self._on_rejection = on_rejection
        self._windows: dict[GroupKey, _Window] = {}
        self._receipts: set[tuple[GroupKey, int]] = set()
        self._receipt_order: deque[tuple[float, GroupKey, int]] = deque()
        self._receipt_capacity = 2 * config.max_groups * (config.max_turns + 1)
        self._closed = False

    @property
    def config(self) -> ContinuationConfig:
        return self._config

    def get(self, key: GroupKey) -> ContinuationAnchor | None:
        state = self._current(key, self._clock())
        return state.anchor if state is not None else None

    def observed_anchor(self, key: GroupKey) -> ContinuationAnchor | None:
        """Inspect retained state for diagnostics without performing a validity check."""
        state = self._windows.get(key)
        return state.anchor if state is not None else None

    def open(self, key: GroupKey, message_id: int, text: str, participants: frozenset[int]) -> bool:
        if (
            type(key) is not GroupKey or not _valid_key(key) or not self.allows(key)
            or not _valid_receipt(message_id, text) or type(participants) is not frozenset
            or not 1 <= len(participants) <= _MAX_PARTICIPANTS or any(
                type(sender) is not int or not 0 < sender <= _MAX_ID or str(sender) == key.bot_id
                for sender in participants
            )
        ):
            return False
        self.prune()
        if key not in self._windows and len(self._windows) >= self._config.max_groups:
            self._report("rejected", "capacity", key, None)
            return False
        now = self._clock()
        if not self._remember_receipt(key, message_id, now):
            return False
        self.cancel(key, "replaced")
        state = _Window(ContinuationAnchor(
            conversation_id=uuid4().hex, generation=0, started_at=now, confirmed_at=now,
            window_deadline=now + self._config.window_seconds, hard_deadline=now + self._config.max_age_seconds,
            message_id=message_id, text=text, participants=participants, successful_turns=0,
        ))
        self._windows[key] = state
        self._report("opened", "delivery_ok", key, state)
        return True

    def offer(
        self, message: NormalizedMessage, snapshot: GroupContextSnapshot, *,
        truncated: bool = False, other_bot: bool = False, verified_reference: bool = False,
    ) -> tuple[ContinuationCandidate | None, bool]:
        """Consume at most one admitted local evaluation per stored inbound event."""
        key = snapshot.key
        if message.chat_type != "group" or key != GroupKey(message.platform, message.bot_id, message.chat_id):
            return None, False
        now = self._clock()
        state = self._current(key, now)
        if state is None:
            return None, False
        kind = _message_kind(message, truncated=truncated, other_bot=other_bot)
        if kind not in ("plain", "quote"):
            self._reject(key, state, kind)
            return None, False
        if (
            type(snapshot.revision) is not int or snapshot.revision <= 0
            or next((item for item in reversed(snapshot.messages) if item.message_id == message.message_id), None)
            is not message
        ):
            self._reject(key, state, "stale_context")
            return None, False
        anchor = state.anchor
        quoted = kind == "quote"
        if quoted and (
            verified_reference is not True or message.reply_to != anchor.message_id or message.message_id == anchor.message_id
        ):
            self._reject(key, state, "invalid_reference")
            return None, False
        if message.sender_id not in anchor.participants:
            if not quoted or len(anchor.participants) >= _MAX_PARTICIPANTS:
                self._reject(key, state, "participant_limit" if quoted else "not_participant")
                return None, False
        if message.message_id in state.evaluations:
            self._reject(key, state, "duplicate")
            return None, True
        if len(state.evaluations) >= self._config.max_evaluations:
            self._reject(key, state, "evaluation_limit")
            return None, True
        candidate = ContinuationCandidate(
            uuid4().hex, key, (message.message_id,), snapshot.revision, 1, now, now, (ref(message),),
            anchor=anchor, sender_id=message.sender_id, quoted=quoted,
        )
        state.evaluations[message.message_id] = _Evaluation(candidate)
        self._report("candidate", "quoted_reply" if quoted else "participant", key, state, candidate)
        return candidate, True

    def valid(self, candidate: ContinuationCandidate) -> bool:
        state = self._current(candidate.group_key, self._clock())
        entry = self._entry(state, candidate)
        return entry is not None and not entry.finished

    def begin_send(self, candidate: ContinuationCandidate) -> bool:
        """Record the attempt immediately after the shared synchronous wire admission."""
        state = self._windows.get(candidate.group_key)
        entry = self._entry(state, candidate)
        if state is None or entry is None or entry.attempted or entry.finished:
            return False
        entry.attempted = True
        state.send_attempts += 1
        return True

    def confirm(self, candidate: ContinuationCandidate, message_id: int, text: str) -> bool:
        key = candidate.group_key
        now = self._clock()
        state = self._current(key, now)
        entry = self._entry(state, candidate)
        if state is None or entry is None or not entry.attempted or entry.finished:
            return False
        if not _valid_receipt(message_id, text) or not self._remember_receipt(key, message_id, now):
            self.cancel(key, "invalid_receipt")
            return False
        entry.finished = True
        anchor = state.anchor
        state.anchor = replace(
            anchor, generation=anchor.generation + 1, confirmed_at=now,
            window_deadline=min(now + self._config.window_seconds, anchor.hard_deadline),
            message_id=message_id, text=text, participants=anchor.participants | {candidate.sender_id},
            successful_turns=anchor.successful_turns + 1,
        )
        self._report("updated", "delivery_ok", key, state, candidate)
        if state.anchor.successful_turns >= self._config.max_turns:
            self.cancel(key, "turn_limit")
        elif len(state.evaluations) >= self._config.max_evaluations:
            self.cancel(key, "evaluation_limit")
        return True

    def finish(self, candidate: ContinuationCandidate) -> None:
        key = candidate.group_key
        state = self._current(key, self._clock())
        entry = self._entry(state, candidate)
        if state is None or entry is None:
            return
        entry.finished = True
        if len(state.evaluations) >= self._config.max_evaluations and all(
            item.finished for item in state.evaluations.values()
        ):
            self.cancel(key, "evaluation_limit")

    def cancel(self, key: GroupKey, reason: str) -> None:
        state = self._windows.pop(key, None)
        if state is not None:
            self._report("closed", reason, key, state)

    def prune(self) -> None:
        now = self._clock()
        for key in tuple(self._windows):
            self._current(key, now)
        self._prune_receipts(now)

    def close(self) -> None:
        self._closed = True
        self.clear("shutdown")
        self._receipts.clear()
        self._receipt_order.clear()

    def clear(self, reason: str) -> None:
        for key in tuple(self._windows):
            self.cancel(key, reason)

    def allows(self, key: GroupKey) -> bool:
        return (
            not self._closed and self._config.enabled and key.chat_id in self._allowed_groups
            and self._authorized(key)
        )

    def _current(self, key: GroupKey, now: float) -> _Window | None:
        state = self._windows.get(key)
        if state is None:
            return None
        if not self.allows(key):
            self.cancel(key, "unauthorized")
        elif now >= state.anchor.hard_deadline:
            self.cancel(key, "hard_deadline")
        elif now >= state.anchor.window_deadline:
            self.cancel(key, "window_expired")
        else:
            return state
        return None

    @staticmethod
    def _entry(state: _Window | None, candidate: ContinuationCandidate) -> _Evaluation | None:
        if state is None or state.anchor is not candidate.anchor or len(candidate.trigger_message_ids) != 1:
            return None
        entry = state.evaluations.get(candidate.trigger_message_ids[0])
        return entry if entry is not None and entry.candidate is candidate else None

    def _remember_receipt(self, key: GroupKey, message_id: int, now: float) -> bool:
        self._prune_receipts(now)
        identity = key, message_id
        if identity in self._receipts or len(self._receipts) >= self._receipt_capacity:
            self._report("rejected", "duplicate_receipt" if identity in self._receipts else "receipt_capacity",
                         key, self._windows.get(key))
            return False
        self._receipts.add(identity)
        self._receipt_order.append((now, key, message_id))
        return True

    def _prune_receipts(self, now: float) -> None:
        while self._receipt_order and now - self._receipt_order[0][0] >= self._config.max_age_seconds:
            _, key, message_id = self._receipt_order.popleft()
            self._receipts.remove((key, message_id))

    def _reject(self, key: GroupKey, state: _Window, reason: str) -> None:
        if self._on_rejection is not None:
            try:
                self._on_rejection(reason)
            except Exception:
                pass
        # Record common rejection reasons at most once per window, even in busy groups.
        if reason not in state.rejections:
            state.rejections.add(reason)
            self._report("rejected", reason, key, state)

    def _report(
        self, kind: str, reason: str, key: GroupKey, state: _Window | None,
        candidate: ContinuationCandidate | None = None,
    ) -> None:
        if self._on_event is None:
            return
        anchor = state.anchor if state is not None else None
        self._on_event(ContinuationEvent(
            kind, reason, key, anchor.conversation_id if anchor is not None else "none",
            candidate.candidate_id if candidate is not None else None,
            anchor.successful_turns if anchor is not None else 0,
            len(state.evaluations) if state is not None else 0, state.send_attempts if state is not None else 0,
            max(0.0, anchor.window_deadline - self._clock()) if anchor is not None else 0.0,
            candidate.quoted if candidate is not None else None,
        ))
