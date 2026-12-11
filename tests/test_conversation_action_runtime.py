import asyncio
import json
from dataclasses import replace
from functools import partial
from weakref import ref

import pytest
import pytest_asyncio

from chatbot.action_gate import ActiveConfig, ConversationActiveConfig
from chatbot.agent.llm_client import LLMResponse
from chatbot.conversation_decision import CONVERSATION_DECISION_PROMPT, ConversationDecisionConfig
from chatbot.context_journal import ContextChangeJournal
from chatbot.freshness_shadow import FreshnessShadow
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.observation_runtime import ObservationCandidate
from chatbot.perception import NormalizedMessage
from chatbot.social_action_runtime import ActiveRuntime, DeliveryStatus
from chatbot.social_budget import HourlyLimit, SendBudget, SoftBudgetPlan
from chatbot.social_decision import DecisionConfig
from chatbot.social_gate import SocialCandidate
from chatbot.social_reply import CONVERSATION_REPLY_PROMPT, SocialReplyGenerator

from test_social_action_runtime import FakeClock, Model, Step, finish


pytestmark = pytest.mark.asyncio
GROUP = GroupKey("qq", "123", 456)
SECOND = GroupKey("qq", "123", 457)
OTHER_BOT = GroupKey("qq", "124", 456)
GROUPS = frozenset({456, 457})
REASONS = (
    "meaningful_contribution", "casual_participation", "humor_opportunity", "emotional_acknowledgment",
)
NONTERMINAL = {"reply_started", "reply_generated", "delivery_started"}


class ClassificationModel(Model):
    def __init__(self):
        super().__init__(None)
        self.reason = REASONS[0]
        self.silent = False
        self.bad_target = False

    async def chat(self, messages, tools=None):
        assert tools is None
        self.requests.append(messages)
        await self.step.run()
        if messages[0]["content"] != CONVERSATION_DECISION_PROMPT:
            result = {"action": "respond", "reason": "unanswered_open_request"}
        elif self.silent:
            result = {"action": "silent", "reason": "uncertain", "target_message_ids": []}
        else:
            payload = json.loads(messages[1]["content"])
            targets = payload["trigger_messages"]
            result = {
                "action": "respond", "reason": self.reason,
                "target_message_ids": ["m99" if self.bad_target else targets[0]["message_id"]],
            }
        return LLMResponse(json.dumps(result), (), "stop", None)


class Scenario:
    def __init__(self, *, budget_policy=None, freshness_fixture=None, **active_settings):
        self.clock = FakeClock()
        self.journal = ContextChangeJournal(platform_verified=freshness_fixture) if freshness_fixture is not None else None
        self.freshness_records = []
        shadow = FreshnessShadow(
            self.journal, lambda: ("a" * 32, self.clock()), self.freshness_records.append, clock=self.clock,
        ) if self.journal is not None else None
        self.context = GroupContextManager(GroupContextConfig(enabled=True), clock=self.clock, journal=self.journal)
        self.classification = ClassificationModel()
        self.reply = Model('{"action":"send","text":"主打一个稳定运行。"}')
        self.before_transport = Step()
        self.receipt = Step()
        self.sends = []
        self.actions = []
        self.decisions = []
        self.open_results = []
        self.budget_checks = []
        self.legacy_authorized = True
        self.conversation_authorized = True
        self.conflicting = False
        self.sequence = 0
        active = ActiveConfig(group_allowlist=GROUPS, settle_seconds=0, **active_settings)
        self.runtime = ActiveRuntime(
            DecisionConfig(mode="active", transfer_group_allowlist=GROUPS, timeout_seconds=10), self.classification,
            active=active, reply=SocialReplyGenerator(
                self.reply, max_reply_chars=active.max_reply_chars,
                timeout_seconds=active.reply_timeout_seconds, clock=self.clock,
            ),
            send=self.send, on_action=self.actions.append,
            snapshot=self.context.snapshot, authorized=lambda _: self.legacy_authorized,
            conflicting=lambda _: self.conflicting, on_result=self.open_results.append, clock=self.clock,
            conversation_config=ConversationDecisionConfig(enabled=True, transfer_group_allowlist=GROUPS),
            conversation_active=ConversationActiveConfig(
                enabled=True, reply_transfer_group_allowlist=GROUPS, group_allowlist=GROUPS,
            ),
            conversation_authorized=lambda _: self.conversation_authorized,
            on_conversation_result=self.decisions.append,
            conversation_snapshot=partial(self.context.snapshot, touch=False),
            budget_policy=budget_policy, on_budget_check=lambda *items: self.budget_checks.append(items),
            freshness_shadow=shadow,
        )

    @property
    def outcomes(self):
        return [event for event in self.actions if event.status not in NONTERMINAL]

    def add(self, text="最近这个版本挺稳的", key=GROUP, *, notify=True, message_id=None):
        self.sequence += 1
        message = NormalizedMessage(
            key.platform, key.bot_id, "group", key.chat_id, 220,
            self.sequence if message_id is None else message_id, text, (), None, ("text",), self.sequence,
        )
        assert self.context.append(message)
        if notify:
            self.runtime.context_changed(key)
        return message

    def candidate(self, key=GROUP):
        first = self.add("最近这个版本挺稳的", key)
        second = self.add("偶尔慢，不过没崩过", key)
        return ObservationCandidate(
            f"sample-{self.sequence}", key, (first.message_id, second.message_id),
            self.context.revision(key), 1, self.clock(), self.clock(), _trigger_refs=(ref(first), ref(second)),
        )

    def offer(self, candidate=None, *, key=GROUP):
        candidate = candidate or self.candidate(key)
        self.runtime.offer_conversation(candidate)
        entry = self.runtime._jobs.get(candidate.group_key)
        return entry[1] if entry else None

    def offer_open(self, key=GROUP):
        message = self.add("谁能帮我看看文档？", key)
        candidate = SocialCandidate(key, message.message_id, "open_help", self.context.revision(key), self.clock())
        self.runtime.offer(candidate, message)
        entry = self.runtime._jobs.get(key)
        return entry[1] if entry else None

    async def send(self, key, text, admit):
        await self.before_transport.run()
        if not admit():
            return DeliveryStatus.CANCELLED
        assert not admit()
        self.sends.append((key, text))
        await self.receipt.run()
        return DeliveryStatus.OK


@pytest_asyncio.fixture
async def scenario(request):
    setup = Scenario(**getattr(request, "param", {}))
    try:
        yield setup
    finally:
        await setup.runtime.aclose()


def soft_plan(limit, *, cooldown=0):
    return SoftBudgetPlan(
        "social", "high", "high_threshold", HourlyLimit(30, 60),
        SendBudget(HourlyLimit(limit, 12), cooldown, 2), True,
    )


async def test_soft_send_zero_stops_before_generation(scenario):
    scenario.runtime._budget_policy = lambda _key: soft_plan(0)
    await finish(scenario.offer())
    [action] = scenario.outcomes
    assert action.status == "group_rate_limited" and action.classification_calls == 1
    assert not scenario.reply.requests and not scenario.sends and not action.attempted
    assert [entry[-1].reason for entry in scenario.budget_checks] == ["accepted", "soft_group_rate_limited"]


async def test_legacy_attempts_count_toward_conversation_soft_limit(scenario):
    scenario.runtime._budget_policy = lambda _key: soft_plan(1)
    await finish(scenario.offer_open())
    scenario.clock.advance(300)
    await finish(scenario.offer())
    assert [action.status for action in scenario.outcomes] == ["delivery_ok", "group_rate_limited"]
    assert len(scenario.reply.requests) == len(scenario.sends) == 1
    check = scenario.budget_checks[-1][-1]
    assert check.reason == "soft_group_rate_limited" and check.used.per_group == 1


async def test_soft_policy_is_rechecked_at_transport_after_generation(scenario):
    limit = 2
    scenario.runtime._budget_policy = lambda _key: soft_plan(limit)
    scenario.before_transport.pause()
    task = scenario.offer()
    await scenario.before_transport.wait()
    limit = 0
    scenario.before_transport.resume.set()
    await finish(task)
    [action] = scenario.outcomes
    assert action.status == "group_rate_limited" and action.reply_calls == 1 and not action.attempted
    assert not scenario.sends
    check = scenario.budget_checks[-1][-1]
    assert check.stage == "before_send" and check.reason == "soft_group_rate_limited"
    assert check.used.per_group == check.used.global_limit == 0


async def test_profile_send_cooldown_uses_existing_attempt_time():
    item = Scenario(cooldown_seconds=1, budget_policy=lambda _key: soft_plan(3, cooldown=6))
    try:
        await finish(item.offer())
        item.clock.advance(5.999)
        await finish(item.offer())
        assert item.outcomes[-1].status == "cooldown"
        assert item.budget_checks[-1][-1].reason == "soft_cooldown"
        item.clock.advance(0.0011)
        await finish(item.offer())
        assert len(item.sends) == 2
    finally:
        await item.runtime.aclose()


async def test_generation_timeout_does_not_consume_soft_send_quota():
    item = Scenario(reply_timeout_seconds=0.01, budget_policy=lambda _key: soft_plan(1))
    try:
        item.reply.step.pause()
        await finish(item.offer())
        assert item.outcomes[-1].status == "timeout"
        assert item.decisions[-1].group_used == 1
        assert not item.runtime._gate._attempts and not item.sends
        item.reply.step.resume.set()
        await finish(item.offer())
        assert len(item.sends) == 1 and item.decisions[-1].group_used == 2
    finally:
        await item.runtime.aclose()


@pytest.mark.parametrize("reason", REASONS)
async def test_valid_reasons_generate_with_exact_snapshot_and_send_once(scenario, reason):
    scenario.classification.reason = reason
    scenario.add("别组的正文", SECOND)
    scenario.add("另一个机器人收到的正文", OTHER_BOT)
    await finish(scenario.offer())

    decision_request, = scenario.classification.requests
    reply_request, = scenario.reply.requests
    assert decision_request[1] == reply_request[1]
    assert reply_request[0]["content"].startswith(CONVERSATION_REPLY_PROMPT)
    assert reason in reply_request[0]["content"]
    assert all(text not in reply_request[1]["content"] for text in ("别组的正文", "另一个机器人收到的正文"))
    [action] = scenario.outcomes
    assert (action.status, action.classification_calls, action.reply_calls, action.attempted) == ("delivery_ok", 1, 1, True)
    assert [event.status for event in scenario.actions] == [
        "reply_started", "reply_generated", "delivery_started", "delivery_ok",
    ]
    assert scenario.sends == [(GROUP, "主打一个稳定运行。")]
    assert scenario.decisions[-1].candidate_id == action.candidate_id
    assert scenario.decisions[-1].decision_id == action.decision_id
    assert scenario.decisions[-1].mode == "active"
    assert scenario.sends[0][1] not in repr(scenario.actions)


@pytest.mark.parametrize(("condition", "status", "replies"), [
    ("classification_silent", "silent", 0), ("bad_target", "invalid_output", 0),
    ("reply_silent", "silent", 1), ("reply_operation", "invalid_output", 1),
])
async def test_silence_and_invalid_content_stop_without_spending_send_quota(scenario, condition, status, replies):
    if condition == "classification_silent":
        scenario.classification.silent = True
    elif condition == "bad_target":
        scenario.classification.bad_target = True
    elif condition == "reply_silent":
        scenario.reply.output = '{"action":"silent"}'
    else:
        scenario.reply.output = '{"action":"send","text":"[CQ:at,qq=all]"}'
    await finish(scenario.offer())
    [action] = scenario.outcomes
    assert (action.status, action.reply_calls, action.attempted) == (status, replies, False)
    assert not scenario.sends and not scenario.runtime._gate._attempts


@pytest.mark.parametrize("stage", ["classification", "generation", "wire"])
@pytest.mark.parametrize(("change", "status"), [
    ("stale", "stale_context"), ("permission", "unauthorized"), ("mode", "mode_limited"),
    ("explicit", "blocked_by_explicit_task"),
])
async def test_state_is_checked_at_every_boundary(scenario, stage, change, status):
    step = {
        "classification": scenario.classification.step,
        "generation": scenario.reply.step,
        "wire": scenario.before_transport,
    }[stage]
    step.pause()
    task = scenario.offer()
    await step.wait()
    if change == "stale":
        # Admission must also catch a revision change without a notification.
        scenario.add("新消息", notify=stage != "wire")
    elif change == "permission":
        scenario.conversation_authorized = False
    elif change == "mode":
        scenario.runtime.config = replace(scenario.runtime.config, mode="shadow")
    else:
        scenario.runtime.begin_explicit(GROUP)
        scenario.runtime.end_explicit(GROUP)
    assert scenario.runtime.is_inflight(GROUP)
    step.resume.set()
    await finish(task)
    [action] = scenario.outcomes
    assert (action.status, action.reply_calls, action.attempted) == (status, int(stage != "classification"), False)
    assert not scenario.sends and not scenario.runtime._gate._attempts
    assert not scenario.runtime.is_inflight(GROUP)


async def test_replacement_of_an_original_trigger_is_rejected_before_call(scenario):
    candidate = scenario.candidate()
    scenario.context.clear(GROUP)
    for message_id in candidate.trigger_message_ids:
        scenario.add("新的同 ID 消息", message_id=message_id, notify=False)
    await finish(scenario.offer(candidate))
    [action] = scenario.outcomes
    assert action.status == "stale_context" and action.classification_calls == 0
    assert not scenario.classification.requests


async def test_active_settings_from_file_do_not_inherit_generator_authority(tmp_path):
    from chatbot.perception import load_social_settings

    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_CONVERSATION_ACTIVE_ENABLED=true\n")
    settings = load_social_settings({
        "SOCIAL_CONVERSATION_ACTIVE_ENABLED": "false",
        "SOCIAL_CONVERSATION_REPLY_TRANSFER_GROUP_ALLOWLIST": "456",
        "SOCIAL_CONVERSATION_ACTIVE_GROUP_ALLOWLIST": "456",
        "SOCIAL_DECISION_MODE": "shadow",
    }, env_file=env_file)
    config = ConversationActiveConfig.from_settings(settings)
    assert config.enabled and not config.reply_transfer_group_allowlist and not config.group_allowlist
    assert settings["SOCIAL_DECISION_MODE"] == "shadow"


async def test_classification_deadline_does_not_restart_or_cap_the_entire_active_window(scenario):
    scenario.classification.step.pause()
    scenario.reply.step.pause()
    scenario.before_transport.pause()
    task = scenario.offer()
    await scenario.classification.step.wait()
    scenario.clock.advance(7.5)
    scenario.classification.step.resume.set()
    await scenario.reply.step.wait()
    scenario.clock.advance(5)
    scenario.reply.step.resume.set()
    await scenario.before_transport.wait()
    assert scenario.clock() == 12.5
    scenario.clock.advance(7.5)
    scenario.before_transport.resume.set()
    await finish(task)
    [action] = scenario.outcomes
    assert action.status == "expired" and not action.attempted


async def test_old_request_preempts_before_model_call_without_losing_shared_slot(scenario):
    ordinary = scenario.offer()
    opened = scenario.offer_open()
    assert ordinary is not opened
    await finish(ordinary)
    await finish(opened)
    [request] = scenario.classification.requests
    assert request[0]["content"] != CONVERSATION_DECISION_PROMPT
    [cancelled] = [action for action in scenario.outcomes if action.candidate_id is not None]
    assert cancelled.status == "open_request_priority" and cancelled.classification_calls == 0
    assert scenario.sends == [(GROUP, "主打一个稳定运行。")]


async def test_issued_reply_model_retains_slot_when_open_request_arrives(scenario):
    scenario.reply.step.pause()
    ordinary = scenario.offer()
    await scenario.reply.step.wait()
    slot = scenario.offer_open()
    assert ordinary is slot
    assert scenario.open_results[-1].status == "busy"
    assert scenario.runtime.is_inflight(GROUP)
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == 1
    scenario.reply.step.resume.set()
    await finish(ordinary)
    [action] = [event for event in scenario.outcomes if event.candidate_id is not None]
    assert action.status == "stale_context" and not action.attempted


@pytest.mark.parametrize("scenario", [{"max_global_hour": 1}], indirect=True)
async def test_legacy_uses_same_global_send_budget_after_ordinary_delivery(scenario):
    await finish(scenario.offer())
    await finish(scenario.offer_open(SECOND))
    assert [action.status for action in scenario.outcomes] == ["delivery_ok", "global_rate_limited"]
    assert len(scenario.sends) == len(scenario.reply.requests) == 1


async def test_replayed_candidate_cannot_generate_or_send_again(scenario):
    candidate = scenario.candidate()
    await finish(scenario.offer(candidate))
    assert scenario.offer(candidate) is None
    assert [action.status for action in scenario.outcomes] == ["delivery_ok", "duplicate"]
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == len(scenario.sends) == 1
    assert len(scenario.runtime._gate._attempts) == 1


async def test_detached_decision_cannot_be_reused_by_an_active_job(scenario, monkeypatch):
    active = scenario.runtime._conversation_decided

    async def substitute(job, packed, decision, decided_at):
        # A recomposed decision from a separate run has the same fields but no provenance.
        await active(job, packed, replace(decision), decided_at)

    monkeypatch.setattr(scenario.runtime, "_conversation_decided", substitute)
    await finish(scenario.offer())
    [action] = scenario.outcomes
    assert action.status == "invalid_decision" and action.reply_calls == 0
    assert not scenario.sends and not scenario.runtime._gate._attempts


@pytest.mark.parametrize("scenario", [{"reply_timeout_seconds": 0.01}], indirect=True)
async def test_reply_timeout_releases_slot_without_refund_of_classification_attempt(scenario):
    scenario.reply.step.pause()
    await asyncio.wait_for(finish(scenario.offer()), timeout=1)
    [action] = scenario.outcomes
    assert (action.status, action.reply_calls, action.attempted) == ("timeout", 1, False)
    assert not scenario.runtime.is_inflight(GROUP)
    assert len(scenario.runtime._conversation_attempts) == 1
    assert not scenario.runtime._gate._attempts
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == 1


@pytest.mark.parametrize("stage", ["classification", "generation", "wire", "receipt"])
async def test_shutdown_drains_ordinary_work_and_marks_entered_delivery_uncertain(scenario, stage):
    step = {
        "classification": scenario.classification.step, "generation": scenario.reply.step,
        "wire": scenario.before_transport, "receipt": scenario.receipt,
    }[stage]
    step.pause()
    scenario.offer()
    await step.wait()
    await scenario.runtime.aclose()
    [action] = scenario.outcomes
    assert action.status == ("delivery_uncertain" if stage == "receipt" else "cancelled_before_send")
    assert action.attempted == (stage == "receipt")
    assert scenario.classification.closed and scenario.reply.closed
    assert not scenario.runtime._jobs and not scenario.runtime._gate._attempts
