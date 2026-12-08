import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from sys import float_info
from time import monotonic


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionKey:
    platform: str
    bot_id: str
    chat_type: str
    chat_id: int
    user_id: int


@dataclass(frozen=True)
class SessionConfig:
    max_turns: int = 8
    max_chars: int = 12000
    idle_timeout: float = 1800.0
    max_sessions: int = 256

    def __post_init__(self) -> None:
        for name in ("max_turns", "max_chars", "max_sessions"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
        if type(self.idle_timeout) not in (int, float) or not 0 < self.idle_timeout <= float_info.max:
            raise ValueError("idle_timeout must be a finite positive number of seconds.")


@dataclass(frozen=True)
class ConversationTurn:
    user: str = field(repr=False)
    assistant: str = field(repr=False)

    @property
    def char_count(self) -> int:
        return len(self.user) + len(self.assistant)


@dataclass(frozen=True)
class ConversationHistory:
    turns: tuple[ConversationTurn, ...] = field(default=(), repr=False)

    @property
    def char_count(self) -> int:
        return sum(turn.char_count for turn in self.turns)


class SessionRejection(StrEnum):
    BUSY = "busy"
    CAPACITY = "capacity"


@dataclass
class _CachedSession:
    history: ConversationHistory = field(default_factory=ConversationHistory)
    turn_id: str | None = None
    idle_since: float = 0.0


class SessionManager:
    """Keep bounded, in-memory history using synchronous operations on one event loop."""

    def __init__(
        self, config: SessionConfig = SessionConfig(), *, clock: Callable[[], float] = monotonic,
    ) -> None:
        self._config = config
        self._clock = clock
        self._sessions: OrderedDict[SessionKey, _CachedSession] = OrderedDict()

    def acquire(self, key: SessionKey, *, turn_id: str) -> ConversationHistory | SessionRejection:
        self._expire(turn_id)
        session = self._sessions.get(key)
        if session is None:
            if len(self._sessions) >= self._config.max_sessions:
                oldest_idle = next(
                    (key for key, cached in self._sessions.items() if cached.turn_id is None), None,
                )
                if oldest_idle is None:
                    self._log_event(turn_id, "capacity_rejected")
                    return SessionRejection.CAPACITY
                del self._sessions[oldest_idle]
                self._log_event(turn_id, "evicted")

            session = _CachedSession()
            self._sessions[key] = session
            self._log_event(turn_id, "created")
        if session.turn_id is not None:
            return SessionRejection.BUSY

        session.turn_id = turn_id
        return session.history

    def commit(self, key: SessionKey, user: str, assistant: str, *, turn_id: str) -> None:
        session = self._active_session(key, turn_id)
        candidates = (*session.history.turns, ConversationTurn(user, assistant))
        kept = []
        chars = 0
        for turn in reversed(candidates[-self._config.max_turns:]):
            turn_chars = turn.char_count
            if chars + turn_chars > self._config.max_chars:
                break
            kept.append(turn)
            chars += turn_chars

        session.history = ConversationHistory(tuple(reversed(kept)))
        logger.info(
            "agent_history turn_id=%s status=%s history_turns=%d history_chars=%d "
            "pruned_turns=%d cache_sessions=%d",
            turn_id, "committed" if kept else "oversized", len(kept), chars,
            len(candidates) - len(kept), len(self._sessions),
        )

    def release(self, key: SessionKey, *, turn_id: str) -> None:
        session = self._active_session(key, turn_id)
        session.idle_since = self._clock()
        session.turn_id = None
        self._sessions.move_to_end(key)

    def clear(self, key: SessionKey, *, turn_id: str) -> bool:
        self._expire(turn_id)
        session = self._sessions.get(key)
        if session is not None and session.turn_id is not None:
            return False
        self._sessions.pop(key, None)
        self._log_event(turn_id, "cleared")
        return True

    def _active_session(self, key: SessionKey, turn_id: str) -> _CachedSession:
        session = self._sessions.get(key)
        if session is None or session.turn_id != turn_id:
            raise RuntimeError("Session is not reserved for this turn.")
        return session

    def _expire(self, turn_id: str) -> None:
        now = self._clock()
        expired = [
            key for key, session in self._sessions.items()
            if session.turn_id is None and now - session.idle_since >= self._config.idle_timeout
        ]
        for key in expired:
            del self._sessions[key]
            self._log_event(turn_id, "expired")

    def _log_event(self, turn_id: str, event: str) -> None:
        logger.info(
            "agent_session turn_id=%s event=%s cache_sessions=%d", turn_id, event, len(self._sessions),
        )


def build_context(system_prompt: str, history: ConversationHistory, task: str) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": system_prompt}]
    for turn in history.turns:
        messages.append({"role": "user", "content": turn.user})
        messages.append({"role": "assistant", "content": turn.assistant})
    messages.append({"role": "user", "content": task})
    return messages
