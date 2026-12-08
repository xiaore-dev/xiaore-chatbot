import logging
from dataclasses import FrozenInstanceError, replace

import pytest

from chatbot.agent.session import (
    ConversationHistory,
    ConversationTurn,
    SessionConfig,
    SessionKey,
    SessionManager,
    SessionRejection,
    build_context,
)


KEY = SessionKey("qq", "robot", "group", 101, 303)


class ManualClock:
    now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def complete(manager, key, user, assistant, turn_id="turn"):
    previous = manager.acquire(key, turn_id=turn_id)
    assert isinstance(previous, ConversationHistory)
    manager.commit(key, user, assistant, turn_id=turn_id)
    manager.release(key, turn_id=turn_id)
    return previous


@pytest.mark.parametrize("kwargs", [
    {"max_turns": 0}, {"max_turns": True}, {"max_turns": 2.0},
    {"max_chars": -1}, {"max_chars": "10"},
    {"max_sessions": 0}, {"max_sessions": 2.5},
    {"idle_timeout": 0}, {"idle_timeout": -1}, {"idle_timeout": False},
    {"idle_timeout": float("inf")}, {"idle_timeout": float("nan")},
    {"idle_timeout": 10 ** 400},
])
def test_session_config_rejects_invalid_bounds(kwargs):
    with pytest.raises(ValueError, match=next(iter(kwargs))):
        SessionConfig(**kwargs)


def test_first_session_empty_then_reads_previous_pair():
    manager = SessionManager()
    before = complete(manager, KEY, "用户", "助手")
    after = manager.acquire(KEY, turn_id="next")
    assert before == ConversationHistory()
    assert after == ConversationHistory((ConversationTurn("用户", "助手"),))
    assert after.char_count == 4
    with pytest.raises(FrozenInstanceError):
        after.turns[0].user = "modified"
    manager.release(KEY, turn_id="next")


@pytest.mark.parametrize("changes", [
    {"platform": "other"}, {"bot_id": "new robot"}, {"chat_type": "private"},
    {"chat_id": 102}, {"user_id": 304},
])
def test_each_key_field_isolates_history(changes):
    other = replace(KEY, **changes)
    manager = SessionManager()
    assert complete(manager, KEY, "a", "A") == ConversationHistory()
    assert complete(manager, other, "b", "B") == ConversationHistory()
    assert manager.acquire(KEY, turn_id="first") == ConversationHistory((ConversationTurn("a", "A"),))
    assert manager.acquire(other, turn_id="second") == ConversationHistory((ConversationTurn("b", "B"),))
    manager.release(KEY, turn_id="first")
    manager.release(other, turn_id="second")


def test_context_has_fresh_messages_with_precise_roles_and_order():
    history = ConversationHistory((
        ConversationTurn("history instruction", "answer 1"),
        ConversationTurn("question 2", "answer 2"),
    ))
    expected = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "history instruction"},
        {"role": "assistant", "content": "answer 1"},
        {"role": "user", "content": "question 2"},
        {"role": "assistant", "content": "answer 2"},
        {"role": "user", "content": "now"},
    ]
    context = build_context("system", history, "now")
    assert context == expected
    context[0]["content"] = "changed"
    context[1]["content"] = "changed"
    context.pop()
    assert build_context("system", history, "now") == expected
    assert build_context("system", ConversationHistory(), "now") == [expected[0], expected[-1]]


def test_older_snapshot_survives_append_and_clear():
    manager = SessionManager(SessionConfig(max_turns=1))
    complete(manager, KEY, "first", "answer")
    snapshot = complete(manager, KEY, "second", "reply")
    assert manager.clear(KEY, turn_id="reset")
    assert manager.acquire(KEY, turn_id="new") == ConversationHistory()
    assert snapshot == ConversationHistory((ConversationTurn("first", "answer"),))
    manager.release(KEY, turn_id="new")


@pytest.mark.parametrize(("config", "expected"), [
    (SessionConfig(max_turns=2), (ConversationTurn("b", "B"), ConversationTurn("cc", "CC"))),
    (SessionConfig(max_chars=4), (ConversationTurn("cc", "CC"),)),
    (SessionConfig(max_chars=3), ()),
])
def test_history_trims_whole_pairs_from_oldest(config, expected):
    manager = SessionManager(config)
    complete(manager, KEY, "a", "A")
    complete(manager, KEY, "b", "B")
    complete(manager, KEY, "cc", "CC")
    assert manager.acquire(KEY, turn_id="next") == ConversationHistory(expected)
    manager.release(KEY, turn_id="next")


def test_expiry_boundary_starts_when_active_session_is_released():
    clock = ManualClock()
    manager = SessionManager(SessionConfig(idle_timeout=10), clock=clock)
    manager.acquire(KEY, turn_id="slow")
    clock.advance(50)
    assert manager.acquire(KEY, turn_id="busy") is SessionRejection.BUSY
    manager.commit(KEY, "hello", "world", turn_id="slow")
    manager.release(KEY, turn_id="slow")
    clock.advance(9)
    assert manager.acquire(KEY, turn_id="reuse").turns == (ConversationTurn("hello", "world"),)
    manager.release(KEY, turn_id="reuse")
    clock.advance(10)
    assert manager.acquire(KEY, turn_id="expired") == ConversationHistory()
    manager.release(KEY, turn_id="expired")


def test_lru_evicts_only_oldest_idle_session():
    oldest, newer, new = (replace(KEY, user_id=i) for i in range(3))
    manager = SessionManager(SessionConfig(max_sessions=3))
    manager.acquire(KEY, turn_id="active")
    complete(manager, newer, "newer", "answer")
    complete(manager, oldest, "oldest", "answer")
    assert manager.acquire(newer, turn_id="touched").turns
    manager.release(newer, turn_id="touched")
    complete(manager, new, "new", "answer")
    assert manager.acquire(KEY, turn_id="busy") is SessionRejection.BUSY
    assert manager.acquire(newer, turn_id="retained").turns == (ConversationTurn("newer", "answer"),)
    assert manager.acquire(oldest, turn_id="evicted") == ConversationHistory()
    manager.release(oldest, turn_id="evicted")
    manager.release(newer, turn_id="retained")
    manager.release(KEY, turn_id="active")


def test_capacity_rejects_if_all_cached_sessions_are_protected():
    clock = ManualClock()
    other = replace(KEY, user_id=777)
    manager = SessionManager(SessionConfig(max_sessions=1, idle_timeout=1), clock=clock)
    manager.acquire(KEY, turn_id="active")
    clock.advance(50)
    assert manager.acquire(other, turn_id="over_capacity") is SessionRejection.CAPACITY
    manager.release(KEY, turn_id="active")
    assert manager.acquire(other, turn_id="try_again") == ConversationHistory()
    manager.release(other, turn_id="try_again")


def test_clear_stays_local_and_rejects_active_session():
    manager = SessionManager()
    other = replace(KEY, chat_id=888)
    complete(manager, other, "different chat", "keep me")
    assert manager.clear(KEY, turn_id="clear_empty")
    manager.acquire(KEY, turn_id="running")
    assert not manager.clear(KEY, turn_id="clear_running")
    manager.commit(KEY, "answer later", "done", turn_id="running")
    manager.release(KEY, turn_id="running")
    assert manager.clear(KEY, turn_id="clear_idle")
    assert manager.acquire(KEY, turn_id="empty") == ConversationHistory()
    assert manager.acquire(other, turn_id="unaffected").turns == (ConversationTurn("different chat", "keep me"),)
    manager.release(KEY, turn_id="empty")
    manager.release(other, turn_id="unaffected")


def test_stale_owner_cannot_commit_or_release_reserved_session():
    manager = SessionManager()
    manager.acquire(KEY, turn_id="old")
    manager.release(KEY, turn_id="old")
    manager.acquire(KEY, turn_id="active")
    with pytest.raises(RuntimeError, match="not reserved"):
        manager.commit(KEY, "stale", "invalid", turn_id="old")
    with pytest.raises(RuntimeError, match="not reserved"):
        manager.release(KEY, turn_id="old")
    manager.commit(KEY, "valid", "answer", turn_id="active")
    manager.release(KEY, turn_id="active")
    assert manager.acquire(KEY, turn_id="read").turns == (ConversationTurn("valid", "answer"),)
    manager.release(KEY, turn_id="read")


def test_logs_lifecycle_counts_without_text_or_ids(caplog):
    caplog.set_level(logging.INFO, logger="chatbot.agent.session")
    clock = ManualClock()
    manager = SessionManager(SessionConfig(max_sessions=1, max_turns=1, idle_timeout=2), clock=clock)
    key = replace(KEY, bot_id="secret account identifier")
    other = replace(key, user_id=505)
    complete(manager, key, "secret prompt", "secret response", "initial")
    complete(manager, key, "new secret", "new result", "trim")
    complete(manager, other, "another secret", "another result", "evict")
    clock.advance(2)
    assert manager.clear(other, turn_id="reset")
    assert "turn_id=initial event=created cache_sessions=1" in caplog.text
    assert "turn_id=trim status=committed history_turns=1 history_chars=20 pruned_turns=1" in caplog.text
    assert "turn_id=evict event=evicted cache_sessions=0" in caplog.text
    assert "turn_id=reset event=expired cache_sessions=0" in caplog.text
    assert "turn_id=reset event=cleared cache_sessions=0" in caplog.text
    assert "secret" not in caplog.text
    assert "secret" not in repr(ConversationHistory((ConversationTurn("secret", "secret"),)))
