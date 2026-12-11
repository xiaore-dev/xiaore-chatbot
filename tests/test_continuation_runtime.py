import json
from dataclasses import replace
from functools import partial
from weakref import ref

import pytest
import pytest_asyncio

from chatbot.action_gate import ActiveConfig, ConversationActiveConfig
from chatbot.agent.llm_client import LLMResponse
from chatbot.continuation import ContinuationConfig, ContinuationStateManager
from chatbot.conversation_decision import (
    CONTINUATION_DECISION_PROMPT, CONVERSATION_DECISION_PROMPT, ConversationDecisionConfig,
)
from chatbot.group_context import GroupContextConfig, GroupContextManager
from chatbot.observation_runtime import ObservationCandidate
from chatbot.perception import NormalizedMessage
from chatbot.social_action_runtime import ActiveRuntime, ConfirmedDelivery, DeliveryStatus
from chatbot.social_decision import DecisionConfig
from chatbot.social_gate import SocialCandidate
from chatbot.social_reply import CONTINUATION_REPLY_PROMPT, SocialReplyGenerator

from test_conversation_action_runtime import GROUP, GROUPS, NONTERMINAL, OTHER_BOT, SECOND, soft_plan
from test_social_action_runtime import FakeClock, Model, Step, finish


pytestmark = pytest.mark.asyncio
PARTICIPANT = 200001
BYSTANDER = 200002
FIRST_REPLY = "缓存会影响尾部延迟。"
CONTINUATION_REPLY = "可以先区分读取慢还是连接排队。"


class Classifier(Model):
    silent = False
    target = None

    async def chat(self, messages, tools=None):
        assert tools is None
        self.requests.append(messages)
        await self.step.run()
        prompt = messages[0]["content"]
        if prompt == CONTINUATION_DECISION_PROMPT:
            label = json.loads(messages[1]["content"])["trigger_messages"][0]["message_id"]
            result = {
                "action": "silent" if self.silent else "respond",
                "reason": "uncertain" if self.silent else "conversation_continuation",
                "target_message_ids": [] if self.silent else [self.target or label],
            }
        elif prompt == CONVERSATION_DECISION_PROMPT:
            label = json.loads(messages[1]["content"])["trigger_messages"][0]["message_id"]
            result = {"action": "respond", "reason": "casual_participation", "target_message_ids": [label]}
        else:
            result = {"action": "respond", "reason": "unanswered_open_request"}
        return LLMResponse(json.dumps(result), (), "stop", None)


class Scenario:
    def __init__(self, *, active=None, model_limits=None, continuation=None):
        self.clock = FakeClock()
        self.context = GroupContextManager(GroupContextConfig(enabled=True), clock=self.clock)
        self.classification = Classifier(None)
        self.reply = Model(self.reply_output(FIRST_REPLY))
        self.prewire = Step()
        self.receipt = Step()
        self.actions = []
        self.decisions = []
        self.legacy_decisions = []
        self.lifecycle = []
        self.sends = []
        self.result = None
        self.p3_authorized = self.p4_authorized = True
        self.sequence = 0
        active_config = ActiveConfig(group_allowlist=GROUPS, settle_seconds=0, **(active or {}))
        continuation_config = ContinuationConfig(**({
            "enabled": True, "group_allowlist": GROUPS, "decision_transfer_group_allowlist": GROUPS,
            "reply_transfer_group_allowlist": GROUPS, "active_group_allowlist": GROUPS,
        } | (continuation or {})))
        self.manager = ContinuationStateManager(
            continuation_config, clock=self.clock, authorized=lambda _: self.p3_authorized and self.p4_authorized,
            on_event=self.lifecycle.append,
        )
        self.runtime = ActiveRuntime(
            DecisionConfig(mode="active", transfer_group_allowlist=GROUPS), self.classification,
            active=active_config, reply=SocialReplyGenerator(
                self.reply, max_reply_chars=300, timeout_seconds=8, clock=self.clock,
            ),
            send=self.send, on_action=self.actions.append, snapshot=self.context.snapshot,
            authorized=lambda _: True, conflicting=lambda _: False, on_result=self.legacy_decisions.append,
            conversation_config=ConversationDecisionConfig(enabled=True, transfer_group_allowlist=GROUPS, **(model_limits or {})),
            conversation_active=ConversationActiveConfig(
                enabled=True, reply_transfer_group_allowlist=GROUPS, group_allowlist=GROUPS,
            ),
            conversation_authorized=lambda _: self.p3_authorized, on_conversation_result=self.decisions.append,
            conversation_snapshot=partial(self.context.snapshot, touch=False),
            continuation=self.manager, clock=self.clock,
        )

    @staticmethod
    def reply_output(text):
        return json.dumps({"action": "send", "text": text})

    @property
    def outcomes(self):
        return [action for action in self.actions if action.status not in NONTERMINAL]

    def task(self, key=GROUP):
        entry = self.runtime._jobs.get(key)
        return entry[1] if entry is not None else None

    def append(self, text, *, key=GROUP, sender=PARTICIPANT, quote=None, notify=True):
        self.sequence += 1
        message = NormalizedMessage(
            key.platform, key.bot_id, "group", key.chat_id, sender, self.sequence, text,
            (), quote, ("reply", "text") if quote is not None else ("text",), self.sequence,
        )
        assert self.context.append(message)
        if notify:
            self.runtime.context_changed(key)
        return message

    def ordinary(self, key=GROUP):
        first = self.append("缓存命中率影响延迟", key=key)
        second = self.append("对，并发也会影响", key=key, sender=BYSTANDER)
        self.runtime.offer_conversation(ObservationCandidate(
            f"ordinary-{self.sequence}", key, (first.message_id, second.message_id), self.context.revision(key),
            2, self.clock(), self.clock(), (ref(first), ref(second)),
        ))
        return self.task(key)

    def legacy(self, key=GROUP):
        message = self.append("谁能帮我看看公开文档？", key=key)
        candidate = SocialCandidate(key, message.message_id, "open_help", self.context.revision(key), self.clock())
        self.runtime.offer(candidate, message)
        return self.task(key)

    def follow(self, key=GROUP, *, sender=PARTICIPANT, quote=None):
        message = self.append("如果是长尾延迟，还要怎么排查？", key=key, sender=sender, quote=quote)
        consumed = self.reoffer(message, verified_reference=quote is not None)
        return consumed, self.task(key), message

    def reoffer(self, message, *, verified_reference=False):
        return self.runtime.offer_continuation(
            message, truncated=False, other_bot=False, verified_reference=verified_reference,
        )

    async def start(self, key=GROUP):
        await finish(self.ordinary(key))
        assert self.outcomes[-1].status == "delivery_ok"
        anchor = self.manager.get(key)
        assert anchor is not None
        self.reply.output = self.reply_output(CONTINUATION_REPLY)
        self.clock.advance(self.manager.config.cooldown_seconds)
        return anchor

    async def send(self, key, text, admit):
        await self.prewire.run()
        if not admit():
            return DeliveryStatus.CANCELLED
        assert not admit()
        self.sends.append((key, text))
        message_id = 600000 + len(self.sends)
        await self.receipt.run()
        return self.result if self.result is not None else ConfirmedDelivery(message_id)


@pytest_asyncio.fixture
async def scenario(request):
    setup = Scenario(**getattr(request, "param", {}))
    try:
        yield setup
    finally:
        await setup.runtime.aclose()


async def test_continuation_shares_ordinary_soft_send_limit_without_changing_window(scenario):
    scenario.runtime._budget_policy = lambda _key: soft_plan(1)
    anchor = await scenario.start()
    assert anchor.window_deadline - anchor.confirmed_at == 15
    admitted, task, _ = scenario.follow()
    assert admitted
    await finish(task)
    assert [action.status for action in scenario.outcomes] == ["delivery_ok", "group_rate_limited"]
    assert len(scenario.reply.requests) == len(scenario.sends) == 1
    assert scenario.decisions[-1].group_used == 2


@pytest.mark.parametrize(("change", "result"), [
    ("none", "delivery_ok"), ("mode", "delivery_ok"), ("explicit", "delivery_ok"),
    ("p3_revoke", "delivery_ok"), ("p4_revoke", "delivery_ok"), ("total_expired", "delivery_ok"),
    ("failed", "delivery_failed"), ("uncertain", "delivery_uncertain"), ("missing_id", "delivery_ok"),
])
async def test_only_timely_authorized_initial_confirmation_establishes_window(scenario, change, result):
    scenario.receipt.pause()
    task = scenario.ordinary()
    await scenario.receipt.wait()
    assert scenario.manager.get(GROUP) is None
    if change == "mode":
        scenario.runtime.config = replace(scenario.runtime.config, mode="shadow")
    elif change == "explicit":
        scenario.runtime.begin_explicit(GROUP)
        scenario.runtime.end_explicit(GROUP)
    elif change == "p3_revoke":
        scenario.p3_authorized = False
    elif change == "p4_revoke":
        scenario.p4_authorized = False
    elif change == "total_expired":
        scenario.clock.advance(20)
    elif change in ("failed", "uncertain", "missing_id"):
        scenario.result = {
            "failed": DeliveryStatus.FAILED, "uncertain": DeliveryStatus.UNCERTAIN, "missing_id": DeliveryStatus.OK,
        }[change]
    scenario.receipt.resume.set()
    await finish(task)
    assert scenario.outcomes[-1].status == result
    if change == "none":
        anchor = scenario.manager.get(GROUP)
        assert anchor is not None and anchor.message_id == 600001 and anchor.participants == frozenset({PARTICIPANT})
    else:
        assert scenario.manager.get(GROUP) is None
    assert len(scenario.sends) == 1


@pytest.mark.parametrize("scenario", [{"continuation": {"enabled": False}}], indirect=True)
async def test_default_disabled_continuation_does_not_change_initial_p3_delivery(scenario):
    await finish(scenario.ordinary())
    assert scenario.outcomes[-1].status == "delivery_ok"
    assert scenario.manager.get(GROUP) is None
    assert not scenario.follow()[0]
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == len(scenario.sends) == 1


async def test_followup_shares_one_context_and_keeps_scope_without_model_or_wire_replay(scenario):
    anchor = await scenario.start()
    scenario.append("另一群不发送", key=SECOND)
    scenario.append("另一机器人不发送", key=OTHER_BOT)
    consumed, task, message = scenario.follow()
    assert consumed
    await finish(task)
    request = scenario.classification.requests[-1]
    generated = scenario.reply.requests[-1]
    assert request[0]["content"] == CONTINUATION_DECISION_PROMPT
    assert generated[0]["content"].startswith(CONTINUATION_REPLY_PROMPT)
    assert request[1] == generated[1]
    payload = request[1]["content"]
    assert json.loads(payload)["confirmed_bot_reply"]["text"] == FIRST_REPLY
    assert "另一群不发送" not in payload and "另一机器人不发送" not in payload
    assert str(PARTICIPANT) not in payload and str(anchor.message_id) not in payload
    updated = scenario.manager.get(GROUP)
    assert updated is not None and updated.conversation_id == anchor.conversation_id
    assert updated.successful_turns == 1
    assert scenario.reoffer(message)
    assert scenario.task() is None
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == len(scenario.sends) == 2
    p4_action = scenario.outcomes[-1]
    assert p4_action.classification_calls == p4_action.reply_calls == 1
    assert p4_action.conversation_id == anchor.conversation_id


@pytest.mark.parametrize("phase", ["classification", "generation", "wire"])
@pytest.mark.parametrize(("change", "status"), [
    ("revision", "stale_context"), ("authorization", "unauthorized"), ("window_deadline", "expired"),
])
async def test_p4_revalidates_context_permission_and_time_at_all_prewire_phases(scenario, phase, change, status):
    anchor = await scenario.start()
    step = Step()
    if phase == "classification":
        scenario.classification.step = step
    elif phase == "generation":
        scenario.reply.step = step
    else:
        scenario.prewire = step
    step.pause()
    consumed, task, _ = scenario.follow()
    assert consumed
    await step.wait()
    if change == "revision":
        scenario.append("新消息改变上下文。", sender=BYSTANDER)
    elif change == "authorization":
        scenario.p4_authorized = False
    else:
        scenario.clock.advance(12)
    step.resume.set()
    await finish(task)
    assert scenario.outcomes[-1].status == status
    assert scenario.manager.get(GROUP) is (anchor if change == "revision" else None)
    assert len(scenario.classification.requests) == 2
    assert len(scenario.reply.requests) == (1 if phase == "classification" else 2)
    assert len(scenario.sends) == 1


@pytest.mark.parametrize("change", ["time", "explicit", "mode", "revoke", "failed", "uncertain"])
async def test_followup_ack_cannot_update_inactive_or_unconfirmed_exchange(scenario, change):
    await scenario.start()
    scenario.receipt = Step()
    scenario.receipt.pause()
    consumed, task, _ = scenario.follow()
    assert consumed
    await scenario.receipt.wait()
    if change == "time":
        scenario.clock.advance(12)
    elif change == "explicit":
        scenario.runtime.begin_explicit(GROUP)
        scenario.runtime.end_explicit(GROUP)
    elif change == "mode":
        scenario.runtime.config = replace(scenario.runtime.config, mode="off")
    elif change == "revoke":
        scenario.p4_authorized = False
    else:
        scenario.result = DeliveryStatus.FAILED if change == "failed" else DeliveryStatus.UNCERTAIN
    scenario.receipt.resume.set()
    await finish(task)
    scenario.runtime.prune()
    assert scenario.manager.get(GROUP) is None
    assert [event.kind for event in scenario.lifecycle].count("updated") == 0
    assert len(scenario.sends) == 2
    assert len(scenario.runtime._gate._attempts) == 2


@pytest.mark.parametrize(("condition", "expected", "generations"), [
    ("class_silent", "silent", 1), ("invalid_target", "invalid_output", 1), ("reply_silent", "silent", 2),
])
async def test_followup_silence_and_invalid_target_are_terminal_without_wire_attempt(scenario, condition, expected, generations):
    anchor = await scenario.start()
    if condition == "class_silent":
        scenario.classification.silent = True
    elif condition == "invalid_target":
        scenario.classification.target = "m12"
    else:
        scenario.reply.output = '{"action":"silent"}'
    consumed, task, message = scenario.follow()
    assert consumed
    await finish(task)
    assert scenario.manager.get(GROUP) is anchor
    assert scenario.reoffer(message)
    assert not scenario.task()
    assert scenario.outcomes[-1].status == expected
    assert len(scenario.reply.requests) == generations
    assert len(scenario.sends) == 1
    assert len(scenario.runtime._gate._attempts) == 1


@pytest.mark.parametrize("scenario", [{"active": {"max_per_group_hour": 4}}], indirect=True)
async def test_p4_short_cooldown_respects_latest_attempt_without_shortening_p3_cooldown(scenario):
    await finish(scenario.ordinary())
    consumed, task, _ = scenario.follow()
    assert consumed
    await finish(task)
    assert scenario.outcomes[-1].status == "cooldown"
    assert len(scenario.sends) == 1
    scenario.clock.advance(3)
    consumed, task, _ = scenario.follow()
    assert consumed
    await finish(task)
    assert scenario.outcomes[-1].status == "delivery_ok"
    assert len(scenario.sends) == 2
    scenario.clock.advance(297)
    await finish(scenario.ordinary())
    assert scenario.outcomes[-1].status == "cooldown"
    assert scenario.outcomes[-1].gate is not None and scenario.outcomes[-1].gate.cooldown_remaining == 3
    scenario.clock.advance(3)
    await finish(scenario.ordinary())
    assert scenario.outcomes[-1].status == "delivery_ok"
    assert len(scenario.sends) == 3


@pytest.mark.parametrize("scenario", [{"active": {"cooldown_seconds": 1, "max_global_hour": 2}}], indirect=True)
async def test_p4_shares_default_group_send_cap_and_configured_global_cap_with_old_paths(scenario):
    await scenario.start()
    consumed, task, _ = scenario.follow()
    assert consumed
    await finish(task)
    scenario.clock.advance(1)
    await finish(scenario.legacy())
    assert scenario.outcomes[-1].status == "group_rate_limited"
    await finish(scenario.ordinary(SECOND))
    assert scenario.outcomes[-1].status == "global_rate_limited"
    assert len(scenario.sends) == 2


@pytest.mark.parametrize(("scenario", "key", "reason"), [
    ({"model_limits": {"max_per_group_hour": 2}}, GROUP, "group_rate_limited"),
    ({"model_limits": {"max_global_hour": 2}}, SECOND, "global_rate_limited"),
], indirect=["scenario"])
async def test_p4_classification_attempts_share_p2_ledger(scenario, key, reason):
    await scenario.start()
    consumed, task, _ = scenario.follow()
    assert consumed
    await finish(task)
    assert scenario.ordinary(key) is None
    assert scenario.decisions[-1].status == reason
    assert scenario.decisions[-1].model_calls == 0
    assert len(scenario.classification.requests) == 2


@pytest.mark.parametrize("phase", ["classification", "generation"])
async def test_explicit_preemption_of_p4_keeps_issued_request_in_shared_slot(scenario, phase):
    await scenario.start()
    step = Step()
    if phase == "classification":
        scenario.classification.step = step
    else:
        scenario.reply.step = step
    step.pause()
    consumed, task, _ = scenario.follow()
    assert consumed
    await step.wait()
    scenario.runtime.begin_explicit(GROUP)
    assert scenario.manager.get(GROUP) is None
    assert scenario.runtime.is_inflight(GROUP)
    assert scenario.legacy(SECOND) is None
    assert scenario.legacy_decisions[-1].status == "busy"
    step.resume.set()
    await finish(task)
    scenario.runtime.end_explicit(GROUP)
    assert scenario.outcomes[-1].status == "blocked_by_explicit_task"
    assert len(scenario.sends) == 1
    await finish(scenario.legacy(SECOND))
    assert scenario.outcomes[-1].status == "delivery_ok"
    assert scenario.manager.get(SECOND) is None


async def test_open_request_preempts_reserved_followup_before_any_remote_call(scenario):
    anchor = await scenario.start()
    consumed, followup, _ = scenario.follow()
    assert consumed and followup is not None
    old_request = scenario.legacy(SECOND)
    assert old_request is not None
    await finish(followup)
    await finish(old_request)
    assert {action.rule: action.status for action in scenario.outcomes} == {
        "general_conversation": "delivery_ok", "conversation_continuation": "open_request_priority", "open_help": "delivery_ok",
    }
    assert len(scenario.classification.requests) == len(scenario.reply.requests) == len(scenario.sends) == 2
    assert scenario.manager.get(GROUP) is anchor
