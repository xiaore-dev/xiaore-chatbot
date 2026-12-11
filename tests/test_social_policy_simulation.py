import json
import socket
from dataclasses import replace

import pytest

from chatbot.agent.llm_client import OpenAICompatibleClient
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.perception import NormalizedMessage
from chatbot.social_policy import ParticipationConfig, ParticipationProfile, preview_policy
from chatbot.social_policy_simulation import (
    _AdaptiveObservation, _Clock, _Inbound, _Replay, _Scenario, compare_scenarios, main,
)


@pytest.fixture(scope="module")
def defaults():
    return compare_scenarios(ParticipationProfile.BALANCED)


@pytest.fixture(scope="module")
def headroom():
    return compare_scenarios(ParticipationProfile.BALANCED, preset="headroom")


def test_comparison_is_repeatable_and_uses_only_prospective_limits(headroom):
    assert headroom == compare_scenarios(ParticipationProfile.BALANCED, preset="headroom")
    fixed, preview = (headroom["policies_at_start"][side] for side in ("fixed", "preview"))
    assert fixed["hard_limits"] == preview["hard_limits"]
    assert fixed["limits"]["sends"]["per_group"] == 12
    assert preview["limits"]["sends"]["per_group"] == 6
    assert preview["limits"]["classifications"]["per_group"] == 20
    assert preview["runtime_effective"] is headroom["runtime_effective"] is False


@pytest.mark.parametrize(("scenario", "expected_level"), [
    ("low_activity", "low"), ("medium_activity", "medium"), ("high_activity", "high"),
    ("one_speaker", "medium"), ("multi_group", "low"), ("burst", "medium"),
])
def test_synthetic_activity_produces_expected_levels_with_bounded_waits_and_state(defaults, scenario, expected_level):
    replay = defaults["scenarios"][scenario]["preview"]
    assert replay["activity_reads_by_level"][expected_level] > 0
    assert replay["observation_candidates"] > 0
    assert replay["batch_wait_seconds"]["max"] <= 5
    peak = replay["peak_state"]
    assert peak["pending_groups"] <= 64
    assert peak["pending_messages"] <= peak["pending_groups"] * 12
    assert peak["observation_ledger_entries"] <= 60
    assert peak["classification_ledger_entries"] <= 60
    assert peak["shared_send_ledger_entries"] <= 12


@pytest.mark.parametrize("side", ["fixed", "preview"])
def test_quiet_group_does_not_trigger_from_idle_time_and_activity_expires(defaults, side):
    replay = defaults["scenarios"]["quiet"][side]
    assert replay["observation_candidates"] == replay["model_call_upper_bound_for_replayed_candidates"] == 0
    assert replay["rejections"] == {"observation.insufficient_messages": 4}
    assert replay["activity_groups_at_end"] == 0


@pytest.mark.parametrize("side", ["fixed", "preview"])
def test_explicit_priority_discards_pending_and_blocks_new_observation(defaults, side):
    replay = defaults["scenarios"]["explicit_priority"][side]
    assert replay["observation_candidates"] == 1
    assert replay["rejections"] == {"observation.explicit_task": 4}


@pytest.mark.parametrize("experiment_enabled", [False, True])
def test_cooldown_does_not_queue_messages_or_schedule_new_windows(experiment_enabled):
    timeline = _Scenario(tuple(_Inbound(t) for t in (0, 0.2, 0.4, 3, 3.2, 3.4)), 90)
    replay = _Replay(timeline, ParticipationConfig(preview_enabled=experiment_enabled), headroom=False).run()
    assert replay["observation_candidates"] == 1
    assert replay["rejections"] == {"observation.cooldown": 3}
    assert replay["peak_state"]["pending_messages"] == 3


def test_pending_preview_keeps_start_timing_and_hard_deadline_after_activity_changes():
    clock = _Clock()
    key = GroupKey("qq", "998", 7)
    context = GroupContextManager(GroupContextConfig(enabled=True), clock=clock.time)
    events = []
    policy = preview_policy(experiment=ParticipationConfig(preview_enabled=True))
    first = replace(policy, timing=replace(policy.timing, min_messages=2, quiet_seconds=2, max_wait_seconds=3))
    later = replace(policy, timing=replace(policy.timing, min_messages=6, quiet_seconds=2, max_wait_seconds=5))
    observation = _AdaptiveObservation(clock, policy.limits.candidates, snapshot=context.snapshot, on_event=events.append)
    for identity, (at, settings) in enumerate(((0, first), (1.4, later), (2.8, later)), 1):
        clock.advance(at)
        incoming = NormalizedMessage("qq", key.bot_id, "group", key.chat_id, 1, identity, "合成", (), None, ("text",), 0)
        assert context.append(incoming)
        observation.offer(key, incoming, settings, explicit=False)
    clock.advance(3)
    event = events[-1]
    assert (event.status, event.reason, event.message_count, event.waited_seconds) == ("candidate", "deadline", 3, 3)
    assert list(observation.batch_timings.values()) == [first.timing]
    clock.advance(120)
    assert events[-1] is event


@pytest.mark.parametrize("side", ["fixed", "preview"])
def test_single_followup_uses_shared_send_ledger_with_ordinary_and_open_request(defaults, side):
    replay = defaults["scenarios"]["continuation"][side]
    assert replay["observation_candidates"] == replay["legacy_candidates"] == 1
    assert replay["continuation_candidates"] == 3
    assert replay["rejections"] == {"send.cooldown": 1, "send.group_rate_limited": 2}
    assert replay["hypothetical_send_attempts"] == replay["scripted_confirmations"] == 2
    assert replay["scripted_continuation_confirmations"] == 1


def test_headroom_profiles_compare_cooldown_quotas_and_model_upper_bound(headroom):
    fixed, balanced = (headroom["scenarios"]["quotas"][side] for side in ("fixed", "preview"))
    conservative = compare_scenarios(preset="headroom", scenario="quotas")["scenarios"]["quotas"]["preview"]
    social = compare_scenarios(
        ParticipationProfile.SOCIAL, preset="headroom", scenario="quotas",
    )["scenarios"]["quotas"]["preview"]
    assert [row["classification_slots"] for row in (fixed, conservative, balanced, social)] == [36, 10, 20, 30]
    assert conservative["hypothetical_send_attempts"] <= 2
    assert balanced["hypothetical_send_attempts"] <= 6
    assert social["hypothetical_send_attempts"] <= 12
    assert balanced["rejections"]["classification.group_rate_limited"] > 0
    assert balanced["rejections"]["send.target_cooldown"] > 0
    assert balanced["model_call_upper_bound_for_replayed_candidates"] == 40


def test_activity_switches_remain_stable_on_varying_flow(headroom):
    case = headroom["scenarios"]["threshold_edges"]
    preview = case["preview"]
    assert set(preview["activity_reads_by_level"]) == {"low", "medium", "high"}
    assert 0 < preview["activity_switches"] < case["inbound_events"] // 10
    assert any(str(label).startswith("high.") for label in preview["preview_batch_timings"])


def test_cli_reads_no_local_configuration_or_network(monkeypatch, capsys, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("offline preview attempted to use a service")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOCIAL_PARTICIPATION_PROFILE", "invalid")
    monkeypatch.setattr(socket, "socket", unexpected)
    monkeypatch.setattr(OpenAICompatibleClient, "chat", unexpected)
    main(["--profile", "social", "--scenario", "continuation"])
    result = json.loads(capsys.readouterr().out)
    assert result["preview_profile"] == "social"
    assert result["runtime_effective"] is False
    assert result["assumptions"]["actual_model_requests"] == result["assumptions"]["actual_qq_sends"] == 0
