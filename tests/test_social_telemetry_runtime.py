import json
from dataclasses import replace

import pytest
import pytest_asyncio

from chatbot.social_action_runtime import ConfirmedDelivery, DeliveryStatus
from chatbot.social_telemetry import PREFIX, ParticipationTelemetry

from test_conversation_action_runtime import GROUP, Scenario, finish
from test_continuation_runtime import FIRST_REPLY, PARTICIPANT, Scenario as ContinuationScenario


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def observed():
    scenario = Scenario()
    lines = []
    observer = ParticipationTelemetry(lines.append, lambda key: "10" * 8, clock=scenario.clock)
    scenario.runtime._telemetry = observer
    try:
        yield scenario, lines, observer
    finally:
        await scenario.runtime.aclose()


def unpack(lines, stage=None, outcome=None):
    events = [json.loads(line.removeprefix(PREFIX)) for line in lines]
    return [event for event in events if (stage is None or event["stage"] == stage)
            and (outcome is None or event["outcome"] == outcome)]


async def test_open_request_uses_exact_attempt_boundaries_even_without_ordinary_action_logs(observed):
    scenario, lines, _ = observed

    async def send(key, text, admit):
        scenario.clock.advance(0.1)
        assert admit() and not admit()
        scenario.clock.advance(0.3)
        return ConfirmedDelivery(22)

    scenario.runtime._send = send
    task = scenario.offer_open()
    await finish(task)
    [classification] = unpack(lines, "classification", "started")
    [generation] = unpack(lines, "generation", "started")
    [sent] = unpack(lines, "delivery", "attempted")
    [confirmed] = unpack(lines, "delivery", "confirmed")
    [final] = unpack(lines, "final")
    assert classification["flow_id"] == generation["flow_id"] == sent["flow_id"] == final["flow_id"]
    assert {event["path"] for event in unpack(lines)} == {"open_request"}
    assert sent["timings_ms"] == {"generation_to_send": 100}
    assert confirmed["timings_ms"] == {"delivery_wait": 300, "send_to_receipt": 300}
    assert final["outcome"] == "confirmed" and final["timings_ms"] == {"total": 400}
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == len(scenario.open_results) == 1
    assert len(scenario.runtime._gate._attempts) == 1


async def test_response_and_request_time_are_separate_from_intervening_gaps(observed):
    scenario, lines, _ = observed
    scenario.classification.step.pause()
    scenario.reply.step.pause()
    task = scenario.offer()
    scenario.clock.advance(0.4)
    await scenario.classification.step.wait()
    scenario.clock.advance(0.5)
    scenario.classification.step.resume.set()
    await scenario.reply.step.wait()
    scenario.clock.advance(0.7)
    scenario.reply.step.resume.set()
    await finish(task)
    assert unpack(lines, "classification", "started")[0]["timings_ms"] == {"candidate_to_classification": 400}
    assert unpack(lines, "classification", "returned")[0]["timings_ms"] == {"classification": 500}
    assert unpack(lines, "generation", "started")[0]["timings_ms"] == {"classification_to_generation": 0}
    assert unpack(lines, "generation", "send")[0]["timings_ms"] == {"generation": 700}


@pytest.mark.parametrize(("mutation", "stage", "reason"), [
    ("removed", "before_classification", "context_unavailable"),
    ("target_missing", "before_classification", "target_missing"),
    ("target_replaced", "before_classification", "target_replaced"),
    ("during_classification", "during_classification", "revision_changed"),
    ("before_generation", "before_generation", "revision_changed"),
    ("during_generation", "during_generation", "revision_changed"),
    ("before_delivery", "before_delivery", "revision_changed"),
])
async def test_freshness_reports_observed_boundary_without_guessing_eviction(observed, mutation, stage, reason):
    scenario, lines, _ = observed
    steps = {
        "during_classification": scenario.classification.step,
        "during_generation": scenario.reply.step,
        "before_delivery": scenario.before_transport,
    }
    if mutation in steps:
        step = steps[mutation]
        step.pause()
        task = scenario.offer()
        await step.wait()
        scenario.add("一条更新", notify=mutation != "before_delivery")
        step.resume.set()
    elif mutation == "before_generation":
        def on_decision(record):
            if record.decision is not None:
                scenario.add("一条边界更新", notify=False)

        scenario.runtime._on_conversation_result = on_decision
        task = scenario.offer()
    else:
        candidate = scenario.candidate()
        task = scenario.offer(candidate)
        scenario.context.clear(GROUP)
        if mutation == "target_replaced":
            for message_id in candidate.trigger_message_ids:
                scenario.add("替换的对象", message_id=message_id, notify=False)
        elif mutation == "target_missing":
            scenario.add("窗口存在，原事件缺失", notify=False)
    await finish(task)
    [invalidated] = unpack(lines, "context", "rejected")
    assert (invalidated["phase"], invalidated["reason"]) == (stage, reason)
    [final] = unpack(lines, "final")
    assert final["outcome"] == "rejected" and final["reason"] == reason
    assert not unpack(lines, "delivery", "attempted") and not scenario.sends
    if stage == "before_classification":
        assert not unpack(lines, "classification")
        assert set(final["timings_ms"]) == {"total"}


async def test_duplicate_candidate_does_not_create_a_second_final(observed):
    scenario, lines, _ = observed
    candidate = replace(scenario.candidate(), candidate_id="12" * 16)
    await finish(scenario.offer(candidate))
    assert scenario.offer(candidate) is None
    [blocked] = unpack(lines, "classification_gate", "rejected")
    [final] = unpack(lines, "final")
    assert blocked["reason"] == "duplicate" and final["outcome"] == "confirmed"
    assert blocked["candidate_id"] == final["candidate_id"] == candidate.candidate_id


async def test_shutdown_classifies_unfinished_wire_attempt_as_uncertain_only_once(observed):
    scenario, lines, _ = observed
    scenario.receipt.pause()
    task = scenario.offer()
    await scenario.receipt.wait()
    scenario.clock.advance(0.7)
    await scenario.runtime.aclose()
    assert task.cancelled()
    [delivery] = unpack(lines, "delivery", "uncertain")
    [final] = unpack(lines, "final")
    assert delivery["timings_ms"] == {"delivery_wait": 700}
    assert final["outcome"] == "uncertain" and not unpack(lines, "delivery", "confirmed")


@pytest.mark.parametrize(("status", "outcome"), [
    (DeliveryStatus.FAILED, "failed"), (DeliveryStatus.UNCERTAIN, "uncertain"),
])
async def test_nonconfirming_result_does_not_invent_a_receipt_latency(observed, status, outcome):
    scenario, lines, _ = observed

    async def send(key, text, admit):
        assert admit()
        scenario.clock.advance(0.4)
        return status

    scenario.runtime._send = send
    await finish(scenario.offer())
    [end] = unpack(lines, "delivery", outcome)
    assert end["timings_ms"] == {"delivery_wait": 400}
    assert len(scenario.runtime._gate._attempts) == 1 and len(unpack(lines, "final", outcome)) == 1


async def test_failing_observer_does_not_change_model_calls_or_send_attempts(observed):
    scenario, _, observer = observed

    def unavailable(_):
        raise OSError("log sink unavailable")

    observer._sink = unavailable
    await finish(scenario.offer())
    assert scenario.outcomes[0].status == DeliveryStatus.OK
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == len(scenario.sends) == 1
    assert len(scenario.runtime._gate._attempts) == len(scenario.runtime._conversation_attempts) == 1


@pytest.mark.parametrize(("transition", "reason"), [
    ("replacement", "window_changed"), ("expiration", "window_expired"), ("none", "delivery_ok"),
])
async def test_continuation_evidence_preserves_window_scope_and_followup_duration(transition, reason):
    scenario = ContinuationScenario()
    lines = []
    scenario.runtime._telemetry = ParticipationTelemetry(lines.append, lambda key: "10" * 8)
    try:
        anchor = await scenario.start()
        lines.clear()
        scenario.classification.step.entered.clear()
        scenario.classification.step.pause()
        consumed, task, _ = scenario.follow()
        assert consumed
        await scenario.classification.step.wait()
        if transition == "replacement":
            assert scenario.manager.open(GROUP, 44, FIRST_REPLY, frozenset({PARTICIPANT}))
        elapsed = 15 if transition == "expiration" else 0.5
        scenario.clock.advance(elapsed)
        scenario.classification.step.resume.set()
        await finish(task)
        [final] = unpack(lines, "final")
        assert final["path"] == "conversation_continuation" and final["conversation_id"] == anchor.conversation_id
        assert final["reason"] == reason
        assert final["timings_ms"] == {"total": elapsed * 1000, "continuation_total": elapsed * 1000}
        if transition != "none":
            [failed] = unpack(lines, "context", "rejected")
            assert failed["phase"] == "during_classification" and not unpack(lines, "delivery", "attempted")
    finally:
        await scenario.runtime.aclose()
