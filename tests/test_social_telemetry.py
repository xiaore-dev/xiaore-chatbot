import json

import pytest

from chatbot.group_context import GroupKey
from chatbot.social_gate import SocialCandidate
from chatbot.social_telemetry import PREFIX, ParticipationTelemetry


KEY = GroupKey("qq", "9998891192", 887654326581)
REF = "ab" * 8
CANDIDATE = "cb" * 16


def unpack(lines):
    return [json.loads(line.removeprefix(PREFIX)) for line in lines]


def test_observer_emits_allowlisted_scalars_with_a_process_scoped_identity():
    lines = []
    observer = ParticipationTelemetry(lines.append, lambda key: REF, wall_clock=lambda: 123.5)
    candidate = SocialCandidate(KEY, 45, "open_help", 6, 0.8)
    first = observer.legacy_candidate_id(candidate)
    assert first == observer.legacy_candidate_id(candidate)
    assert ParticipationTelemetry(lines.append, lambda key: REF).legacy_candidate_id(candidate) != first
    observer.emit(
        "active", "open_request", "classification", "started", "raw group content and key",
        key=KEY, candidate_id=first, conversation_id="a private account or content",
        timings_ms={"classification": 12.34589, "not_an_allowed_label": 55, "total": float("nan")},
    )
    [event] = unpack(lines)
    assert event["version"] == event["seq"] == 1 and event["ts"] == 123.5
    assert event["path"] == "open_request" and event["mode"] == "active"
    assert event["flow_id"] == event["candidate_id"] == first and event["chat_ref"] == REF
    assert event["timings_ms"] == {"classification": 12.346}
    assert event["reason"] == "unknown" and "conversation_id" not in event
    assert all(value not in lines[0] for value in (KEY.bot_id, str(KEY.chat_id), "raw group", "private account"))


def test_aggregate_uses_monotonic_window_without_storing_group_or_candidate_ids():
    lines = []
    mono, wall = [10.0], [500.0]
    observer = ParticipationTelemetry(
        lines.append, lambda key: REF, clock=lambda: mono[0], wall_clock=lambda: wall[0],
    )
    for _ in range(300):
        observer.count("active", "group", "inbound", "accepted", "stored")
    assert not lines
    mono[0], wall[0] = 24.0, 1000.0
    observer.count("active", "group", "inbound", "rejected", "duplicate")
    assert not lines
    mono[0], wall[0] = 25.0, 1001.0
    observer.count("off", "group", "inbound", "accepted", "stored")
    observer.flush()
    observer.flush()
    events = unpack(lines)
    assert [(e["mode"], e["reason"], e["count"]) for e in events] == [
        ("active", "stored", 300), ("active", "duplicate", 1), ("off", "stored", 1),
    ]
    assert [e["since_ts"] for e in events] == [500, 500, 1001]
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert not any("chat_ref" in e or "flow_id" in e for e in events)


def test_aggregate_capacity_flushes_instead_of_evicting_counts(monkeypatch):
    monkeypatch.setattr("chatbot.social_telemetry._MAX_AGGREGATE_CELLS", 2)
    lines = []
    observer = ParticipationTelemetry(lines.append, lambda key: REF)
    for reason in ("stored", "normalized", "context_rejected", "duplicate", "context_unavailable"):
        observer.count("off", "group", "inbound", "accepted", reason)
    assert len(observer._counts) == 1
    observer.flush()
    assert len(unpack(lines)) == 5 and not observer._counts


@pytest.mark.parametrize("broken", ["sink", "chat_ref", "clock", "wall"])
def test_observation_failures_are_nonfatal(broken):
    def fail(*args):
        raise RuntimeError("observer or logging backend unavailable")

    lines = []
    observer = ParticipationTelemetry(
        fail if broken == "sink" else lines.append,
        fail if broken == "chat_ref" else lambda key: REF,
        clock=fail if broken == "clock" else lambda: 1.0,
        wall_clock=fail if broken == "wall" else lambda: 1000.0,
    )
    observer.count("off", "group", "inbound", "accepted", "stored")
    observer.flush()
    observer.emit("active", "open_request", "final", "confirmed", "delivery_ok", key=KEY, candidate_id=CANDIDATE)


def test_keyed_sink_failure_leaves_a_sequence_gap_when_logging_recovers():
    lines = []

    def sink(line):
        if not lines:
            lines.append(None)
            raise OSError
        lines.append(line)

    observer = ParticipationTelemetry(sink, lambda key: REF)
    observer.emit("active", "open_request", "delivery", "attempted", "started", candidate_id=CANDIDATE)
    observer.emit("active", "open_request", "delivery", "confirmed", "delivery_ok", candidate_id=CANDIDATE)
    assert unpack([lines[1]])[0]["seq"] == 2
