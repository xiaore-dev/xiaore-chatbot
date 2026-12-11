import asyncio
from dataclasses import replace
from functools import partial

import pytest
import pytest_asyncio

from chatbot.agent.errors import LLMTimeoutError
from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.conversation_decision import ConversationDecisionConfig
from chatbot.decision_runtime import DecisionStatus, ShadowRuntime
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.observation_config import ObservationConfig
from chatbot.observation_runtime import ObservationScheduler
from chatbot.perception import NormalizedMessage
from chatbot.social_decision import DecisionConfig
from chatbot.social_budget import HourlyLimit, SoftBudgetPlan
from chatbot.social_gate import SocialGate, SocialGateConfig

from test_observation_runtime import ManualLoop


pytestmark = pytest.mark.asyncio
GROUP = GroupKey("qq", "101", 601)
OTHER = GroupKey("qq", "101", 602)
THIRD = GroupKey("qq", "101", 603)
OTHER_BOT = GroupKey("qq", "102", 601)
GROUP_IDS = frozenset({601, 602, 603})
USAGE = TokenUsage(36, 18, 54)
PARTICIPATE = LLMResponse(
    '{"action":"respond","reason":"meaningful_contribution","target_message_ids":["m1"]}',
    (), "stop", USAGE, "private-mock-reasoning",
)
SILENT = LLMResponse(
    '{"action":"silent","reason":"uncertain","target_message_ids":[]}', (), "stop", None,
)
LEGACY = LLMResponse('{"action":"respond","reason":"unanswered_open_request"}', (), "stop", USAGE)


class Scenario:
    def __init__(
        self, *, mode="shadow", enable=True, allowlist=GROUP_IDS, existing_allowlist=GROUP_IDS,
        max_inflight=1, timeout=8.0,
        max_per_group_hour=10, max_global_hour=60, max_messages=30, message_ttl=600.0,
        budget_policy=None,
    ):
        self.loop = ManualLoop()
        self.context = GroupContextManager(
            GroupContextConfig(enabled=True, max_messages=max_messages, message_ttl=message_ttl),
            clock=self.loop.time,
        )
        self.gate = SocialGate(SocialGateConfig(enabled=True, group_allowlist=GROUP_IDS), clock=self.loop.time)
        self.legacy_authorized = {GROUP, OTHER, THIRD, OTHER_BOT}
        self.conversation_authorized = set(self.legacy_authorized)
        self.conflicts = set()
        self.decisions = []
        self.conversation_results = []
        self.calls = []
        self.budget_checks = []
        self.response = PARTICIPATE
        self.failure = None
        self.called = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.client_closed = False
        self.sequence = 0
        self.runtime = ShadowRuntime(
            DecisionConfig(
                mode=mode, max_inflight=max_inflight, timeout_seconds=timeout,
                transfer_group_allowlist=existing_allowlist,
            ),
            self,
            snapshot=partial(self.context.snapshot, touch=False),
            authorized=self.legacy_authorized.__contains__, conflicting=self.conflicts.__contains__,
            on_result=self.decisions.append, clock=self.loop.time,
            conversation_config=ConversationDecisionConfig(
                enabled=enable, transfer_group_allowlist=allowlist,
                max_per_group_hour=max_per_group_hour, max_global_hour=max_global_hour,
            ),
            conversation_authorized=self.conversation_authorized.__contains__,
            on_conversation_result=self.conversation_results.append,
            budget_policy=budget_policy,
            on_budget_check=lambda *items: self.budget_checks.append(items),
        )

    @property
    def outcomes(self):
        return [row for row in self.conversation_results if row.status != "started"]

    async def chat(self, messages, tools=None):
        import json

        assert tools is None
        assert [row["role"] for row in messages] == ["system", "user"]
        payload = json.loads(messages[-1]["content"])
        ordinary = payload.get("candidate_type") == "general_conversation"
        self.calls.append((ordinary, payload))
        self.called.set()
        await self.release.wait()
        if ordinary and self.failure is not None:
            raise self.failure
        if ordinary and self.response is PARTICIPATE:
            content = json.loads(PARTICIPATE.content)
            content["target_message_ids"] = [payload["trigger_messages"][0]["message_id"]]
            return replace(PARTICIPATE, content=json.dumps(content))
        return self.response if ordinary else LEGACY

    async def aclose(self):
        self.client_closed = True

    def add(self, key=GROUP, *, message_id=None, sender=111, text="今天附近修了条小路"):
        self.sequence += 1
        incoming = NormalizedMessage(
            key.platform, key.bot_id, "group", key.chat_id, sender,
            self.sequence if message_id is None else message_id, text, (), None, ("text",), self.sequence,
        )
        assert self.context.append(incoming)
        return incoming

    def ordinary(self, key=GROUP, count=2):
        candidates = []
        observation = ObservationScheduler(
            ObservationConfig(
                enabled=True, group_allowlist=GROUP_IDS, min_messages=count, max_messages=count,
            ),
            snapshot=partial(self.context.snapshot, touch=False),
            authorized=lambda _: True,
            conflicting=lambda _: False,
            on_event=lambda event: candidates.append(event.candidate) if event.candidate else None,
            loop=self.loop,
        )
        for sender in range(count):
            incoming = self.add(key, sender=111 + sender, text=f"普通片段{sender}，今天天气不错")
            observation.offer(incoming, revision=self.context.revision(key))
        observation.close()
        candidate, = candidates
        return candidate

    def open_request(self, key=GROUP):
        incoming = self.add(key, text="谁能帮我查开放时间？")
        result = self.gate.evaluate(incoming, locally_authorized=True, context_revision=self.context.revision(key))
        assert result.candidate is not None
        return result.candidate, incoming

    async def wait_started(self):
        await asyncio.wait_for(self.called.wait(), 1)
        self.called.clear()

    async def flush(self):
        for _ in range(3):
            await asyncio.sleep(0)


@pytest_asyncio.fixture
async def scenario(request):
    instance = Scenario(**getattr(request, "param", {}))
    try:
        yield instance
    finally:
        await instance.runtime.aclose()


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_soft_classification_zero_never_calls_model_or_reads_policy_in_off_mode(mode):
    def policy(key):
        seen.append(key)
        return SoftBudgetPlan("conservative", "low", "below_medium_threshold", HourlyLimit(0, 60), None, True)

    seen = []
    item = Scenario(mode=mode, budget_policy=policy)
    try:
        item.runtime.offer_conversation(item.ordinary())
        await item.flush()
        assert not item.calls
        [result] = item.outcomes
        if mode == "shadow":
            assert seen == [GROUP] and result.status == DecisionStatus.GROUP_RATE_LIMITED
            [(*_, check)] = item.budget_checks
            assert check.reason == "soft_group_rate_limited" and check.used.per_group == 0
        else:
            assert not seen and not item.budget_checks and result.status == DecisionStatus.MODE_LIMITED
    finally:
        await item.runtime.aclose()


async def test_soft_classification_changes_preserve_timeout_cost_and_rolling_window():
    def policy(_key):
        return plan

    plan = SoftBudgetPlan("social", "high", "high_threshold", HourlyLimit(4, 60), None, True)
    item = Scenario(budget_policy=policy)
    try:
        item.failure = LLMTimeoutError("private timeout")
        item.runtime.offer_conversation(item.ordinary())
        await item.flush()
        assert item.outcomes[-1].status == DecisionStatus.TIMEOUT and item.outcomes[-1].group_used == 1
        plan = replace(plan, profile="conservative", activity_level="low", classifications=HourlyLimit(1, 60))
        item.runtime.offer_conversation(item.ordinary())
        await item.flush()
        assert item.outcomes[-1].status == DecisionStatus.GROUP_RATE_LIMITED and len(item.calls) == 1
        plan = replace(plan, adaptive=False, reason="no_activity")
        item.failure = None
        item.runtime.offer_conversation(item.ordinary())
        await item.flush()
        assert item.outcomes[-1].status == DecisionStatus.DECIDED and item.outcomes[-1].group_used == 2
        plan = replace(plan, adaptive=True, classifications=HourlyLimit(1, 60))
        item.loop.advance_to(3599.999)
        item.runtime.offer_conversation(item.ordinary())
        await item.flush()
        assert item.outcomes[-1].status == DecisionStatus.GROUP_RATE_LIMITED
        item.loop.advance_to(3600)
        item.runtime.offer_conversation(item.ordinary())
        await item.flush()
        assert item.outcomes[-1].status == DecisionStatus.DECIDED and item.outcomes[-1].group_used == 1
    finally:
        await item.runtime.aclose()


async def test_concurrent_groups_keep_hard_global_classifier_limit_and_authorization():
    def policy(key):
        looked_up.append(key)
        return SoftBudgetPlan("social", "high", "high_threshold", HourlyLimit(99, 99), None, True)

    looked_up = []
    item = Scenario(max_inflight=3, max_global_hour=1, budget_policy=policy)
    try:
        item.conversation_authorized.remove(THIRD)
        for key in (THIRD, GROUP, OTHER):
            item.runtime.offer_conversation(item.ordinary(key))
        await item.flush()
        assert len(item.calls) == 1 and looked_up == [GROUP]
        assert {result.status for result in item.outcomes} == {
            DecisionStatus.UNAUTHORIZED, DecisionStatus.DECIDED, DecisionStatus.GLOBAL_RATE_LIMITED,
        }
    finally:
        await item.runtime.aclose()


@pytest.mark.parametrize("scenario", [{"enable": False}, {"mode": "off"}, {"mode": "active"}], indirect=True)
async def test_only_enabled_shadow_mode_can_invoke_conversation_model(scenario):
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.flush()
    assert not scenario.calls
    assert all(row.model_calls == 0 and row.decision is None for row in scenario.outcomes)
    expected = [] if scenario.runtime.config.mode == "shadow" else [DecisionStatus.MODE_LIMITED]
    assert [row.status for row in scenario.outcomes] == expected


@pytest.mark.parametrize("scenario", [
    {"allowlist": frozenset()}, {"existing_allowlist": frozenset()},
], indirect=True)
async def test_neither_transfer_allowlist_substitutes_for_the_other(scenario):
    assert GROUP in scenario.legacy_authorized and GROUP in scenario.conversation_authorized
    candidate = scenario.ordinary()
    scenario.runtime.offer_conversation(candidate)
    await scenario.flush()
    assert not scenario.calls
    [result] = scenario.outcomes
    assert result.status is DecisionStatus.UNAUTHORIZED and result.model_calls == 0


@pytest.mark.parametrize(("response", "action"), [(PARTICIPATE, "respond"), (SILENT, "silent")])
async def test_decision_is_linked_to_candidate_and_conversation_context_only(scenario, response, action):
    scenario.response = response
    scenario.add(OTHER, text="other-group-private-context")
    scenario.add(OTHER_BOT, text="other-bot-private-context")
    candidate = scenario.ordinary()
    scenario.add(text="同一群近期背景")
    scenario.runtime.offer_conversation(candidate)
    await scenario.flush()

    [result] = scenario.outcomes
    assert result.candidate_id == candidate.candidate_id
    assert result.status is DecisionStatus.DECIDED
    assert result.model_status is DecisionStatus.DECIDED
    assert result.decision.action == action and result.model_calls == 1
    assert "private-mock-reasoning" not in repr(result)
    [(is_ordinary, payload)] = scenario.calls
    assert is_ordinary
    assert [row["text"] for row in payload["trigger_messages"]] == [
        "普通片段0，今天天气不错", "普通片段1，今天天气不错",
    ]
    assert [row["text"] for row in payload["background_messages"]] == ["同一群近期背景"]


@pytest.mark.parametrize("scenario", [{"message_ttl": 1.0, "max_messages": 2}], indirect=True)
@pytest.mark.parametrize("condition", ["expiry", "eviction", "replaced", "unauthorized", "candidate_ttl", "explicit"])
async def test_dispatch_denies_invalidated_candidate_without_starting_model(scenario, condition):
    candidate = scenario.ordinary()
    scenario.runtime.offer_conversation(candidate)
    if condition == "expiry":
        scenario.loop.advance_to(1)
    elif condition == "eviction":
        scenario.add()
    elif condition == "replaced":
        scenario.context.clear(GROUP)
        for message_id in candidate.trigger_message_ids:
            scenario.add(message_id=message_id, text="ID相同的另一条消息")
    elif condition == "unauthorized":
        scenario.conversation_authorized.remove(GROUP)
    elif condition == "candidate_ttl":
        scenario.loop.advance_to(10)
    else:
        scenario.runtime.begin_explicit(GROUP)
        scenario.runtime.end_explicit(GROUP)
    await scenario.flush()
    assert not scenario.calls
    [result] = scenario.outcomes
    assert result.status is not DecisionStatus.DECIDED
    assert result.model_calls == 0 and result.decision is None


@pytest.mark.parametrize(("condition", "expected"), [
    ("revision", DecisionStatus.STALE_CONTEXT), ("scope", DecisionStatus.DECIDED),
    ("authorization", DecisionStatus.UNAUTHORIZED), ("age", DecisionStatus.EXPIRED),
    ("explicit", DecisionStatus.SUPERSEDED),
])
async def test_model_status_and_post_call_result_validity_are_distinct(scenario, condition, expected):
    scenario.release.clear()
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.wait_started()
    if condition == "revision":
        scenario.add()
    elif condition == "scope":
        scenario.add(OTHER)
        scenario.add(OTHER_BOT)
    elif condition == "authorization":
        scenario.conversation_authorized.remove(GROUP)
    elif condition == "age":
        scenario.loop.advance_to(10)
    else:
        scenario.runtime.begin_explicit(GROUP)
        scenario.runtime.end_explicit(GROUP)
    scenario.release.set()
    await scenario.flush()

    [result] = scenario.outcomes
    assert result.status is expected and result.model_calls == 1
    assert result.model_status is DecisionStatus.DECIDED
    assert (result.decision is not None) == (condition == "scope")


@pytest.mark.parametrize(("response", "error", "expected"), [
    (replace(PARTICIPATE, content="p2-raw-private-output"), None, DecisionStatus.INVALID_OUTPUT),
    (replace(PARTICIPATE, tool_calls=(ToolCall("private", "add", "{}"),)), None, DecisionStatus.INVALID_OUTPUT),
    (PARTICIPATE, LLMTimeoutError("p2-private-error"), DecisionStatus.TIMEOUT),
    (PARTICIPATE, RuntimeError("p2-private-error"), DecisionStatus.MODEL_ERROR),
])
async def test_model_failures_never_retry_or_leak_raw_data(scenario, response, error, expected):
    scenario.response, scenario.failure = response, error
    candidate = scenario.ordinary()
    scenario.runtime.offer_conversation(candidate)
    await scenario.flush()
    scenario.runtime.offer_conversation(candidate)
    await scenario.flush()

    assert len(scenario.calls) == 1
    result, replay = scenario.outcomes
    assert result.status is result.model_status is expected and result.model_calls == 1
    assert result.decision is None
    assert replay.status is DecisionStatus.DUPLICATE and replay.model_calls == 0
    assert "p2-raw-private-output" not in repr(result)
    assert "p2-private-error" not in repr(result)


@pytest.mark.parametrize(("finish_reason", "expected"), [
    ("stop", DecisionStatus.DECIDED), ("length", DecisionStatus.INVALID_OUTPUT),
])
async def test_ordinary_decision_keeps_usage_and_validates_finish_reason(scenario, finish_reason, expected):
    usage = TokenUsage(36, 1025, 1061)
    scenario.response = replace(PARTICIPATE, finish_reason=finish_reason, usage=usage)
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.flush()
    [result] = scenario.outcomes
    assert result.status is result.model_status is expected
    assert result.model_calls == 1 and result.usage == usage
    assert (result.decision is not None) == (expected is DecisionStatus.DECIDED)


@pytest.mark.parametrize("scenario", [{"timeout": 0.005}], indirect=True)
async def test_runtime_cancels_hung_model_at_configured_timeout(scenario):
    scenario.release.clear()
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.wait_started()
    async with asyncio.timeout(1):
        while not scenario.outcomes:
            await asyncio.sleep(0)
    [result] = scenario.outcomes
    assert result.status is result.model_status is DecisionStatus.TIMEOUT and result.model_calls == 1


@pytest.mark.parametrize("scenario", [{"max_per_group_hour": 1, "max_global_hour": 2}], indirect=True)
async def test_failed_attempts_charge_rolling_scope_and_global_budgets(scenario):
    scenario.failure = RuntimeError("p2-private-error")
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.flush()
    scenario.context.clear(GROUP)
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.flush()
    scenario.runtime.offer_conversation(scenario.ordinary(OTHER))
    await scenario.flush()
    scenario.runtime.offer_conversation(scenario.ordinary(THIRD))
    await scenario.flush()

    assert [row.status for row in scenario.outcomes] == [
        DecisionStatus.MODEL_ERROR, DecisionStatus.GROUP_RATE_LIMITED,
        DecisionStatus.MODEL_ERROR, DecisionStatus.GLOBAL_RATE_LIMITED,
    ]
    assert [row.model_calls for row in scenario.outcomes] == [1, 0, 1, 0]
    scenario.loop.advance_to(3600)
    scenario.failure = None
    scenario.runtime.offer_conversation(scenario.ordinary(THIRD))
    await scenario.flush()
    assert scenario.outcomes[-1].status is DecisionStatus.DECIDED and len(scenario.calls) == 3


@pytest.mark.parametrize("scenario", [{"max_per_group_hour": 1, "max_global_hour": 1}], indirect=True)
async def test_rejected_preflight_does_not_use_an_attempt(scenario):
    scenario.conversation_authorized.remove(GROUP)
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.flush()
    scenario.conversation_authorized.add(GROUP)
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.flush()

    assert [row.status for row in scenario.outcomes] == [DecisionStatus.UNAUTHORIZED, DecisionStatus.DECIDED]
    assert len(scenario.calls) == 1


async def test_legacy_slot_blocks_conversation_without_queue(scenario):
    scenario.release.clear()
    scenario.runtime.offer(*scenario.open_request(OTHER))
    await scenario.wait_started()
    candidate = scenario.ordinary()
    scenario.runtime.offer_conversation(candidate)
    await scenario.flush()
    scenario.release.set()
    await scenario.flush()
    scenario.runtime.offer_conversation(candidate)
    await scenario.flush()

    assert [ordinary for ordinary, _ in scenario.calls] == [False]
    assert [result.status for result in scenario.outcomes] == [DecisionStatus.BUSY, DecisionStatus.DUPLICATE]


async def test_legacy_preempts_conversation_before_actual_call(scenario):
    candidate = scenario.ordinary()
    legacy = scenario.open_request(OTHER)
    scenario.runtime.offer_conversation(candidate)
    scenario.runtime.offer(*legacy)
    await scenario.flush()

    assert [ordinary for ordinary, _ in scenario.calls] == [False]
    [result] = scenario.outcomes
    assert result.status is DecisionStatus.SUPERSEDED and result.model_calls == 0
    assert [row.status for row in scenario.decisions] == [DecisionStatus.DECIDED]


async def test_started_conversation_keeps_slot_until_transport_settles(scenario):
    scenario.release.clear()
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.wait_started()
    scenario.runtime.offer(*scenario.open_request(OTHER))
    await scenario.flush()

    assert [ordinary for ordinary, _ in scenario.calls] == [True]
    assert [row.status for row in scenario.decisions] == [DecisionStatus.BUSY]
    assert scenario.runtime.is_inflight(GROUP)
    scenario.release.set()
    await scenario.flush()
    [result] = scenario.outcomes
    assert result.status is DecisionStatus.DECIDED and result.model_calls == 1
    assert result.model_status is DecisionStatus.DECIDED and result.decision is not None
    assert not scenario.runtime.is_inflight(GROUP)

    scenario.runtime.offer(*scenario.open_request(THIRD))
    await scenario.flush()
    assert [ordinary for ordinary, _ in scenario.calls] == [True, False]


@pytest.mark.parametrize("scenario", [{"max_inflight": 2}], indirect=True)
async def test_same_group_conversation_and_legacy_cannot_run_concurrently(scenario):
    scenario.release.clear()
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.wait_started()
    scenario.runtime.offer(*scenario.open_request())
    scenario.runtime.offer_conversation(scenario.ordinary(OTHER))
    await scenario.wait_started()
    assert [ordinary for ordinary, _ in scenario.calls] == [True, True]
    assert [row.status for row in scenario.decisions] == [DecisionStatus.BUSY]
    scenario.release.set()
    await scenario.flush()
    assert [row.status for row in scenario.outcomes] == [DecisionStatus.SUPERSEDED, DecisionStatus.DECIDED]


async def test_shutdown_drains_conversation_and_closes_shared_client(scenario):
    scenario.release.clear()
    scenario.runtime.offer_conversation(scenario.ordinary())
    await scenario.wait_started()
    async with asyncio.timeout(1):
        await scenario.runtime.aclose()
    scenario.runtime.offer_conversation(scenario.ordinary(OTHER))
    await scenario.flush()
    assert scenario.client_closed and not scenario.runtime.is_inflight(GROUP)
    assert len(scenario.calls) == 1
    [result] = scenario.outcomes
    assert result.status is DecisionStatus.CANCELLED and result.model_calls == 1
