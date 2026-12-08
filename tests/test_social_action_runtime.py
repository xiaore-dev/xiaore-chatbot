import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio

from chatbot.action_gate import ActiveConfig
from chatbot.agent.llm_client import LLMResponse, TokenUsage
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.perception import NormalizedMessage
from chatbot.social_action_runtime import ActiveRuntime, DeliveryStatus
from chatbot.social_decision import DECISION_PROMPT, DecisionConfig
from chatbot.social_gate import SocialCandidate
from chatbot.social_reply import REPLY_PROMPT, SocialReplyGenerator


pytestmark = pytest.mark.asyncio
KEY = GroupKey("qq", "10", 100)
RESPOND = '{"action":"respond","reason":"unanswered_open_request"}'
SEND = '{"action":"send","text":"可于周末到图书馆门口核对公告。"}'
USAGE = TokenUsage(25, 12, 37)


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Step:
    def __init__(self):
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def run(self):
        self.entered.set()
        await self.resume.wait()

    def pause(self):
        self.resume.clear()

    async def wait(self):
        await asyncio.wait_for(self.entered.wait(), 1)


class Model:
    def __init__(self, output):
        self.output = output
        self.step = Step()
        self.requests = []
        self.closed = False

    async def chat(self, messages, tools=None):
        assert tools is None
        self.requests.append(messages)
        await self.step.run()
        return LLMResponse(self.output, (), "stop", USAGE)

    async def aclose(self):
        self.closed = True


class Scenario:
    def __init__(self, active):
        self.clock = FakeClock()
        self.context = GroupContextManager(
            GroupContextConfig(enabled=True, max_messages=3), clock=self.clock,
        )
        self.authorized = True
        self.busy = False
        self.observations = []
        self.observing = Step()
        self.observing.pause()
        self.decision = Model(RESPOND)
        self.reply = Model(SEND)
        self.on_transport = Step()
        self.wait_receipt = Step()
        self.delivery = DeliveryStatus.OK
        self.sends = []
        self.actions = []
        self.decisions = []
        self.runtime = ActiveRuntime(
            DecisionConfig(mode="active"), self.decision, active=active,
            reply=SocialReplyGenerator(
                self.reply, max_reply_chars=active.max_reply_chars,
                timeout_seconds=active.reply_timeout_seconds, clock=self.clock,
            ),
            send=self.send, on_action=self.actions.append, snapshot=self.context.snapshot,
            authorized=lambda _: self.authorized, conflicting=lambda _: self.busy,
            on_result=self.decisions.append, clock=self.clock, sleep=self.sleep,
        )

    async def sleep(self, delay):
        self.observations.append(delay)
        await self.observing.run()
        self.clock.advance(delay)

    async def send(self, key, text, admit):
        await self.on_transport.run()
        if not admit():
            return DeliveryStatus.CANCELLED
        assert not admit()
        self.sends.append((key, text))
        await self.wait_receipt.run()
        return self.delivery

    def message(self, message_id, text, key=KEY, *, invalidate=True):
        message = NormalizedMessage(key.platform, key.bot_id, "group", key.chat_id, 600,
                                    message_id, text, (), None, ("text",), 0)
        assert self.context.append(message)
        if invalidate:
            self.runtime.context_changed(key)
        return message

    def offer(self, message_id=1, key=KEY, *, text="谁知道虚构图书馆开放时间？"):
        message = self.message(message_id, text, key)
        candidate = SocialCandidate(key, message_id, "open_help", self.context.revision(key), self.clock())
        self.runtime.offer(candidate, message)
        entry = self.runtime._jobs.get(key)
        return candidate, message, entry[1] if entry else None


@pytest_asyncio.fixture
async def scenario(request):
    active = getattr(request, "param", ActiveConfig(group_allowlist=frozenset({100, 200})))
    scenario = Scenario(active)
    try:
        yield scenario
    finally:
        await scenario.runtime.aclose()


async def finish(task):
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    if not task.cancelled():
        task.result()


async def test_observation_uses_latest_group_snapshot_and_reuses_it_for_generation(scenario):
    candidate, message, task = scenario.offer()
    await scenario.observing.wait()
    assert scenario.observations == [1.5]
    assert not scenario.decision.requests and not scenario.reply.requests
    scenario.message(2, "门口有公告")
    scenario.message(3, "隔壁群的私有线索", GroupKey("qq", "10", 200))
    scenario.message(4, "另一个机器人的线索", GroupKey("qq", "11", 100))
    scenario.observing.resume.set()
    await finish(task)

    decision_request, = scenario.decision.requests
    reply_request, = scenario.reply.requests
    assert decision_request[0]["content"] == DECISION_PROMPT
    assert reply_request[0]["content"].startswith(REPLY_PROMPT)
    assert decision_request[1] == reply_request[1]
    payload = json.loads(reply_request[1]["content"])
    assert payload["candidate"]["text"] == message.text
    assert [row["text"] for row in payload["background"]] == ["门口有公告"]
    assert reply_request[1]["content"].count(message.text) == 1
    [action] = scenario.actions
    assert action.revision > candidate.context_revision
    assert action.status == "delivery_ok" and action.gate.global_used == 1
    assert action.reply_calls == 1 and action.reply_usage == USAGE
    assert action.decision_id == scenario.decisions[0].decision_id
    assert action.social_action_id != action.decision_id
    assert action.attempted and len(scenario.sends) == 1
    assert scenario.sends[0][1] not in repr(action)


@pytest.mark.parametrize(("change", "status"), [
    ("expired", "expired"), ("evicted", "window_evicted"), ("unauthorized", "unauthorized"),
    ("explicit", "blocked_by_explicit_task"),
])
async def test_observation_rechecks_state_before_first_model_call(scenario, change, status):
    _, _, task = scenario.offer()
    await scenario.observing.wait()
    if change == "expired":
        scenario.clock.advance(10)
    elif change == "evicted":
        scenario.context.clear(KEY)
    elif change == "unauthorized":
        scenario.authorized = False
    else:
        scenario.runtime.begin_explicit(KEY)
        scenario.runtime.end_explicit(KEY)
    scenario.observing.resume.set()
    await finish(task)
    assert not scenario.decision.requests and not scenario.reply.requests and not scenario.sends
    assert [action.status for action in scenario.actions] == [status]


async def test_first_decision_ttl_cannot_be_extended_by_active_deadline(scenario):
    scenario.decision.step.pause()
    scenario.observing.resume.set()
    _, _, task = scenario.offer()
    await scenario.decision.step.wait()
    scenario.clock.advance(8.5)
    scenario.decision.step.resume.set()
    await finish(task)
    assert [action.status for action in scenario.actions] == ["expired"]
    assert not scenario.reply.requests and not scenario.sends


async def test_late_delivery_can_use_a_timely_decision_until_active_deadline(scenario):
    scenario.decision.step.pause()
    scenario.reply.step.pause()
    scenario.observing.resume.set()
    _, _, task = scenario.offer()
    await scenario.decision.step.wait()
    scenario.clock.advance(7.5)
    scenario.decision.step.resume.set()
    await scenario.reply.step.wait()
    scenario.clock.advance(5)
    scenario.reply.step.resume.set()
    await finish(task)
    assert scenario.clock() == 14
    assert [action.status for action in scenario.actions] == ["delivery_ok"]


@pytest.mark.parametrize(("stage", "change", "expected"), [
    ("decision", "context", "stale_context"),
    ("reply", "context", "stale_context"),
    ("reply", "eviction", "stale_context"),
    ("reply", "authorize", "unauthorized"),
    ("send", "context", "stale_context"),
    ("send", "authorize", "unauthorized"),
    ("send", "explicit", "blocked_by_explicit_task"),
    ("send", "busy", "blocked_by_explicit_task"),
    ("send", "time", "expired"),
])
async def test_invalidation_prevents_attempt_even_at_transport_boundary(scenario, stage, change, expected):
    step = {"decision": scenario.decision.step, "reply": scenario.reply.step, "send": scenario.on_transport}[stage]
    step.pause()
    scenario.observing.resume.set()
    _, _, task = scenario.offer()
    await step.wait()
    if change == "context":
        # The send guard also catches snapshot changes when no notification is available.
        scenario.message(2, "已经回答完毕", invalidate=stage != "send")
    elif change == "eviction":
        scenario.context.clear(KEY)
    elif change == "authorize":
        scenario.authorized = False
    elif change == "explicit":
        scenario.runtime.begin_explicit(KEY)
        scenario.runtime.end_explicit(KEY)
    elif change == "busy":
        scenario.busy = True
    else:
        scenario.clock.advance(20)
    step.resume.set()
    await finish(task)
    [action] = scenario.actions
    assert action.status == expected and not action.attempted and not scenario.sends
    assert action.reply_calls == int(stage != "decision")
    assert action.gate is None or action.gate.global_used == 0


@pytest.mark.parametrize(("decision", "reply", "decision_calls", "reply_calls", "expected"), [
    ('{"action":"silent","reason":"already_answered"}', SEND, 1, 0, "silent"),
    (RESPOND, '{"action":"silent"}', 1, 1, "silent"),
    (RESPOND, '{"action":"send","text":""}', 1, 1, "invalid_output"),
    ("not JSON", SEND, 1, 0, "invalid_output"),
])
async def test_rejected_stages_do_not_call_later_stages_or_reserve_budget(
    scenario, decision, reply, decision_calls, reply_calls, expected,
):
    scenario.decision.output = decision
    scenario.reply.output = reply
    scenario.observing.resume.set()
    _, _, task = scenario.offer()
    await finish(task)
    [action] = scenario.actions
    assert action.status == expected and not action.attempted
    assert len(scenario.decision.requests) == decision_calls
    assert len(scenario.reply.requests) == reply_calls
    assert action.gate is None or action.gate.global_used == 0
    assert not scenario.sends


@pytest.mark.parametrize("delivery", [DeliveryStatus.FAILED, DeliveryStatus.UNCERTAIN])
async def test_failed_and_uncertain_attempts_are_not_retried_or_refunded(scenario, delivery):
    scenario.delivery = delivery
    scenario.observing.resume.set()
    candidate, message, task = scenario.offer()
    await finish(task)
    scenario.runtime.offer(candidate, message)
    _, _, task = scenario.offer(2)
    await finish(task)
    assert [action.status for action in scenario.actions] == [delivery, "duplicate", "cooldown"]
    assert len(scenario.decision.requests) == 2
    assert len(scenario.reply.requests) == len(scenario.sends) == 1
    assert scenario.actions[-1].gate.global_used == 1


async def test_default_social_capacity_covers_observation_and_keeps_scopes_independent(scenario):
    _, _, task = scenario.offer()
    await scenario.observing.wait()
    other = GroupKey("qq", "11", 100)
    _, _, dropped = scenario.offer(1, other)
    assert dropped is None
    scenario.runtime.begin_explicit(other)
    scenario.runtime.end_explicit(other)
    scenario.observing.resume.set()
    await finish(task)
    assert [action.status for action in scenario.actions] == ["busy", "delivery_ok"]
    assert len(scenario.sends) == 1


@pytest.mark.parametrize("scenario", [ActiveConfig()], indirect=True)
async def test_empty_active_allowlist_refuses_even_first_model_call(scenario):
    scenario.offer()
    assert [action.status for action in scenario.actions] == ["unauthorized"]
    assert not scenario.decision.requests and not scenario.reply.requests


@pytest.mark.parametrize("stage", ["observation", "decision", "generation", "transport", "receipt"])
async def test_shutdown_cancels_each_stage_and_closes_both_clients(scenario, stage):
    target = {
        "observation": scenario.observing, "decision": scenario.decision.step,
        "generation": scenario.reply.step, "transport": scenario.on_transport,
        "receipt": scenario.wait_receipt,
    }[stage]
    if stage != "observation":
        scenario.observing.resume.set()
    target.pause()
    scenario.offer()
    await target.wait()
    await scenario.runtime.aclose()
    scenario.offer(2)
    [action] = scenario.actions
    assert action.status == ("delivery_uncertain" if stage == "receipt" else "cancelled_before_send")
    assert action.attempted == (stage == "receipt")
    assert scenario.decision.closed and scenario.reply.closed
    assert not scenario.runtime._jobs and not scenario.runtime._explicit and not scenario.runtime._consumed
    assert not scenario.runtime._gate._attempts


async def test_explicit_event_after_wire_start_leaves_receipt_wait_in_place(scenario):
    scenario.wait_receipt.pause()
    scenario.observing.resume.set()
    _, _, task = scenario.offer()
    await scenario.wait_receipt.wait()
    scenario.runtime.begin_explicit(KEY)
    scenario.runtime.end_explicit(KEY)
    scenario.wait_receipt.resume.set()
    await finish(task)
    [action] = scenario.actions
    assert (action.status, action.interruption, action.gate.global_used) == ("delivery_ok", None, 1)
    assert len(scenario.sends) == 1


async def test_synthetic_answer_arriving_during_generation_invalidates_delivery(scenario):
    samples = json.loads((Path(__file__).parents[1] / "resources/social_active_samples.json").read_text())
    sample = next(row for row in samples if row["id"] == "new-answer-after-snapshot")
    scenario.decision.output = json.dumps(sample["decision"])
    scenario.reply.output = json.dumps(sample["generated"])
    scenario.observing.resume.set()
    scenario.reply.step.pause()
    _, _, task = scenario.offer(text=sample["candidate"]["text"])
    await scenario.reply.step.wait()
    scenario.message(2, sample["arrived_during_generation"]["text"])
    scenario.reply.step.resume.set()
    await finish(task)
    assert [action.status for action in scenario.actions] == [sample["expected_delivery"]]
    assert not scenario.sends
