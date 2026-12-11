from dataclasses import asdict
import json

import pytest

from chatbot.group_context import GroupKey
from chatbot.social_activity import ActivityFeedback, ActivityLevel, ActivityMeter, ActivitySnapshot


KEY = GroupKey("qq", "100", 200)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def activity():
    clock = Clock()
    return clock, ActivityMeter(clock=clock)


def record(meter, message_id, *, key=KEY, sender_id=300, **kwargs):
    flags = {"authorized": True, **kwargs}
    return meter.record_message(key, message_id=message_id, sender_id=sender_id, **flags)


def test_windows_use_monotonic_receive_time_and_expire_at_boundary(activity):
    clock, meter = activity
    assert record(meter, 1)
    clock.now = 1
    assert record(meter, 2, sender_id=400)
    clock.now = 60
    assert record(meter, 3)
    snapshot = meter.snapshot(KEY)
    assert (snapshot.messages_60s, snapshot.messages_300s) == (2, 3)
    assert snapshot.distinct_speakers_300s == 2
    assert snapshot.last_message_interval_seconds == 59

    clock.now = 300
    snapshot = meter.snapshot(KEY)
    assert (snapshot.messages_60s, snapshot.messages_300s) == (0, 2)
    assert snapshot.last_message_interval_seconds is None
    clock.now = 301
    assert meter.snapshot(KEY).messages_300s == 1
    assert meter.snapshot(KEY).distinct_speakers_300s == 1


@pytest.mark.parametrize("other_key", [
    GroupKey("qq", "100", 201), GroupKey("qq", "101", 200), GroupKey("other", "100", 200),
])
def test_group_platform_and_bot_are_isolated(activity, other_key):
    _, meter = activity
    assert record(meter, 1)
    assert record(meter, 1, key=other_key)
    assert meter.record_feedback(KEY, ActivityFeedback.SEND_ATTEMPT, authorized=True)
    assert meter.snapshot(KEY).messages_60s == meter.snapshot(other_key).messages_60s == 1
    assert meter.snapshot(KEY).feedback_300s.send_attempt == 1
    assert meter.snapshot(other_key).feedback_300s.send_attempt == 0
    assert len(meter) == 2


@pytest.mark.parametrize("kwargs", [
    {"authorized": False}, {"authorized": 1}, {"valid": False}, {"other_bot": True},
    {"sender_id": 100}, {"sender_id": 0}, {"sender_id": True}, {"sender_id": 2**63},
    {"key": GroupKey("qq", "100", 0)}, {"key": GroupKey("", "100", 200)},
])
def test_rejected_inbound_has_no_activity_state(activity, kwargs):
    _, meter = activity
    assert not record(meter, 1, **kwargs)
    assert len(meter) == 0


@pytest.mark.parametrize("message_id", [False, 2**63, -(2**63) - 1, "1", None])
def test_invalid_message_identity_is_never_counted(activity, message_id):
    _, meter = activity
    assert not record(meter, message_id)
    assert len(meter) == 0


def test_duplicate_event_cannot_refresh_or_replace_original(activity):
    clock, meter = activity
    assert record(meter, 1)
    clock.now = 299.9
    assert not record(meter, 1, sender_id=400)
    snapshot = meter.snapshot(KEY)
    assert snapshot.messages_300s == snapshot.distinct_speakers_300s == 1
    clock.now = 300
    assert meter.snapshot(KEY).messages_300s == 0
    clock.now = 600
    assert meter.prune() == 1


def test_burst_is_cold_until_samples_span_five_seconds(activity):
    clock, meter = activity
    assert meter.snapshot(KEY) == ActivitySnapshot()
    for index in range(40):
        assert record(meter, index)
    cold = meter.snapshot(KEY)
    assert cold.messages_60s == 40
    assert cold.level is ActivityLevel.LOW
    assert cold.fallback_reason == "cold_start"

    clock.now = 5
    assert record(meter, 41)
    warm = meter.snapshot(KEY)
    assert warm.level is ActivityLevel.HIGH
    assert warm.fallback_reason is None
    clock.now = 65
    idle = meter.snapshot(KEY)
    assert idle.level is ActivityLevel.LOW
    assert idle.fallback_reason == "no_recent_messages"
    assert idle.messages_300s == 41


@pytest.mark.parametrize("count, level", [
    (9, ActivityLevel.LOW), (10, ActivityLevel.MEDIUM),
    (39, ActivityLevel.MEDIUM), (40, ActivityLevel.HIGH),
])
def test_promotion_thresholds_from_enough_samples(activity, count, level):
    clock, meter = activity
    assert record(meter, 0)
    clock.now = 5
    for index in range(1, count):
        assert record(meter, index)
    snapshot = meter.snapshot(KEY)
    assert snapshot.level is level
    assert snapshot.fallback_reason is None


@pytest.mark.parametrize("enter, stay, drop, higher, lower", [
    (40, 36, 35, ActivityLevel.HIGH, ActivityLevel.MEDIUM),
    (10, 8, 7, ActivityLevel.MEDIUM, ActivityLevel.LOW),
])
def test_hysteresis_and_decay_do_not_depend_on_snapshot_calls(enter, stay, drop, higher, lower):
    clock = Clock()
    meters = [ActivityMeter(clock=clock), ActivityMeter(clock=clock)]

    def add(at, identifiers):
        clock.now = at
        for meter in meters:
            for identity in identifiers:
                assert record(meter, identity)

    add(0, range(enter - stay))
    add(1, range(enter - stay, enter - drop))
    add(5, range(enter - drop, enter - 1))
    add(10, range(enter - 1, enter))
    assert meters[0].snapshot(KEY).level == higher
    clock.now = 60
    assert meters[0].snapshot(KEY).messages_60s == stay
    assert meters[0].snapshot(KEY).level_reason == "hysteresis"
    clock.now = 61
    assert meters[0].snapshot(KEY).messages_60s == drop
    assert meters[0].snapshot(KEY).level == lower

    # At this instant the incoming event returns to the former hold threshold.
    # Both queried and unqueried meters must require the promotion threshold again.
    add(61, range(enter, enter + 1))
    assert all(meter.snapshot(KEY).level == lower for meter in meters)
    add(62, range(enter + 1, enter + enter - stay + 1))
    assert all(meter.snapshot(KEY).level == higher for meter in meters)


def test_capacity_overflow_marks_counts_as_lower_bounds_until_drop_expires():
    clock = Clock()
    meter = ActivityMeter(clock=clock, max_messages_per_group=3)
    for message_id in range(3):
        assert record(meter, message_id)
    clock.now = 1
    assert not record(meter, 10)
    assert meter.snapshot(KEY).messages_300s == 3
    assert meter.snapshot(KEY).message_window_truncated
    clock.now = 300
    assert record(meter, 11)
    assert meter.snapshot(KEY).messages_300s == 1
    assert meter.snapshot(KEY).message_window_truncated
    clock.now = 301
    assert not meter.snapshot(KEY).message_window_truncated


def test_repeated_speakers_and_distinct_speaker_cap(activity):
    _, meter = activity
    for message_id in range(65):
        assert record(meter, message_id)
    assert meter.snapshot(KEY).distinct_speakers_300s == 1
    for message_id in range(65, 130):
        assert record(meter, message_id, sender_id=400 + message_id)
    assert meter.snapshot(KEY).distinct_speakers_300s == 64
    assert meter.snapshot(KEY).messages_300s == 130


def test_inactive_ttl_and_lru_eviction_are_independent_of_reads():
    clock = Clock()
    meter = ActivityMeter(clock=clock, max_groups=2, state_ttl=300)
    first, second, third = (GroupKey("qq", "100", group_id) for group_id in (201, 202, 203))
    assert record(meter, 1, key=first)
    clock.now = 1
    assert record(meter, 1, key=second)
    assert meter.snapshot(first).messages_60s == 1
    clock.now = 2
    assert record(meter, 1, key=third)
    assert len(meter) == 2
    assert meter.snapshot(first) == ActivitySnapshot()

    clock.now = 301
    assert meter.prune() == 1
    assert meter.snapshot(second) == ActivitySnapshot()
    assert meter.snapshot(third).messages_300s == 1
    clock.now = 302
    assert len(meter) == 0


def test_feedback_distinguishes_model_suggestion_attempt_and_receipt(activity):
    clock, meter = activity
    assert record(meter, 1)
    assert meter.snapshot(KEY).confirmed_bot_share_300s == 0
    clock.now = 0.1
    for outcome in ActivityFeedback:
        if outcome is not ActivityFeedback.SEND_CONFIRMED:
            assert meter.record_feedback(KEY, outcome, authorized=True)
    snapshot = meter.snapshot(KEY)
    assert snapshot.model_calls_300s == 2
    assert snapshot.feedback_300s.respond == snapshot.feedback_300s.silent == 1
    assert snapshot.feedback_300s.send_attempt == 1
    assert snapshot.feedback_300s.send_confirmed == 0
    assert snapshot.last_send_attempt_at == 0.1
    assert snapshot.last_send_confirmed_at is None

    clock.now = 0.2
    assert meter.record_feedback(KEY, ActivityFeedback.SEND_CONFIRMED, authorized=True)
    snapshot = meter.snapshot(KEY)
    assert snapshot.last_send_attempt_at == 0.1
    assert snapshot.last_send_confirmed_at == 0.2
    assert snapshot.confirmed_bot_share_300s == 0.5
    assert set(asdict(snapshot.feedback_300s).values()) == {1}

    # The partially overlapping oldest one-second bucket is retained as documented.
    clock.now = 300.9
    assert meter.snapshot(KEY).feedback_300s.send_attempt == 1
    clock.now = 301
    snapshot = meter.snapshot(KEY)
    assert snapshot.feedback_300s.send_attempt == 0
    assert snapshot.last_send_attempt_at == 0.1
    assert snapshot.confirmed_bot_share_300s is None


def test_unauthorized_or_unrecognized_feedback_cannot_create_state(activity):
    _, meter = activity
    assert not meter.record_feedback(KEY, ActivityFeedback.CANDIDATE, authorized=False)
    assert not meter.record_feedback(KEY, "candidate", authorized=True)
    assert len(meter) == 0


def test_snapshot_contains_no_group_message_or_speaker_identity(activity):
    _, meter = activity
    identifiers = (723456789, 987654321, 651234567, 889900112)
    bot, group, message, sender = identifiers
    key = GroupKey("qq", str(bot), group)
    assert record(meter, message, key=key, sender_id=sender)
    rendered = json.dumps(asdict(meter.snapshot(key)))
    assert all(str(identifier) not in rendered for identifier in identifiers)


@pytest.mark.parametrize("kwargs", [
    {"max_groups": True}, {"max_groups": 0}, {"max_groups": 257},
    {"state_ttl": 299.9}, {"state_ttl": float("inf")}, {"state_ttl": float("nan")},
    {"max_messages_per_group": 2}, {"max_messages_per_group": 4097},
])
def test_configuration_rejects_unbounded_or_invalid_state_options(kwargs):
    with pytest.raises(ValueError):
        ActivityMeter(**kwargs)
