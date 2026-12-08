import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio

from chatbot.agent.errors import LLMTimeoutError
from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.decision_runtime import DecisionStatus, ShadowRuntime
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.perception import NormalizedMessage
from chatbot.social_decision import DecisionConfig
from chatbot.social_gate import SocialGate, SocialGateConfig


pytestmark = pytest.mark.asyncio
RESPONSE = LLMResponse('{"action":"respond","reason":"unanswered_open_request"}', (), "stop", TokenUsage(30, 15, 45))


class Scenario:
    def __init__(self, config):
        self.now = 0.0
        self.authorized = True
        self.conflict = False
        self.closed = False
        self.records = []
        self.calls = []
        self.release = asyncio.Event()
        self.called = asyncio.Event()
        self.error = None
        self.response = RESPONSE
        self.context = GroupContextManager(GroupContextConfig(enabled=True), clock=lambda: self.now)
        self.gate = SocialGate(SocialGateConfig(enabled=True, group_allowlist=frozenset({100, 200, 300})),
                               clock=lambda: self.now)
        self.runtime = ShadowRuntime(
            config, self, snapshot=self.context.snapshot, authorized=lambda key: self.authorized,
            conflicting=lambda key: self.conflict, on_result=self.records.append, clock=lambda: self.now,
        )

    async def chat(self, messages, tools=None):
        assert tools is None and len(messages) == 2
        self.calls.append(messages)
        self.called.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.response

    async def aclose(self):
        self.closed = True

    def candidate(self, group=100, message_id=1):
        message = NormalizedMessage("qq", "10", "group", group, 30, message_id,
                                    "谁能帮我查开放时间？", (), None, ("text",), 1)
        assert self.context.append(message)
        key = GroupKey("qq", "10", group)
        decision = self.gate.evaluate(message, locally_authorized=True, context_revision=self.context.revision(key))
        assert decision.candidate is not None
        return decision.candidate, message

    async def finish(self):
        self.release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def scenario(request):
    s = Scenario(getattr(request, "param", DecisionConfig(mode="shadow")))
    try:
        yield s
    finally:
        await s.runtime.aclose()


@pytest.mark.parametrize("scenario", [DecisionConfig()], indirect=True)
async def test_off(scenario):
    scenario.runtime.offer(*scenario.candidate())
    await scenario.finish()
    assert not scenario.calls and not scenario.records


async def test_admitted_candidate_is_consumed_once_with_usage(scenario):
    pair = scenario.candidate()
    scenario.runtime.offer(*pair)
    await scenario.called.wait()
    scenario.runtime.offer(*pair)
    await scenario.finish()
    scenario.runtime.offer(*pair)
    assert len(scenario.calls) == 1
    assert [row.status for row in scenario.records] == ["duplicate", "decided", "duplicate"]
    row = scenario.records[1]
    assert row.decision.action == "respond" and row.usage == RESPONSE.usage
    assert row.revision == pair[0].context_revision and row.model_calls == 1


@pytest.mark.parametrize(("state", "status"), [
    ("unauthorized", DecisionStatus.UNAUTHORIZED), ("expired", DecisionStatus.EXPIRED),
    ("evicted", DecisionStatus.WINDOW_EVICTED), ("conflict", DecisionStatus.SUPERSEDED),
])
@pytest.mark.parametrize("after_dispatch", [False, True])
async def test_state_rechecked_before_request_and_after_response(scenario, state, status, after_dispatch):
    pair = scenario.candidate()
    scenario.runtime.offer(*pair)
    if after_dispatch:
        await scenario.called.wait()
    if state == "unauthorized":
        scenario.authorized = False
    elif state == "expired":
        scenario.now = 10
    elif state == "evicted":
        scenario.context.clear(pair[0].key)
    else:
        scenario.conflict = True
    await scenario.finish()
    [row] = scenario.records
    assert row.status == status and row.decision is None
    assert len(scenario.calls) == int(after_dispatch)


@pytest.mark.parametrize(("error", "status"), [
    (LLMTimeoutError("private"), DecisionStatus.TIMEOUT),
    (RuntimeError("private"), DecisionStatus.MODEL_ERROR),
    (asyncio.CancelledError(), DecisionStatus.CANCELLED),
])
async def test_program_errors_are_never_model_silent(scenario, error, status):
    scenario.error = error
    scenario.runtime.offer(*scenario.candidate())
    await scenario.finish()
    [row] = scenario.records
    assert row.status == status and row.decision is None and row.model_calls == 1
    assert "private" not in repr(row)


@pytest.mark.parametrize("scenario", [DecisionConfig(mode="shadow", timeout_seconds=0.001)], indirect=True)
async def test_request_deadline_cancels_model(scenario):
    scenario.runtime.offer(*scenario.candidate())
    await asyncio.sleep(0.02)
    [row] = scenario.records
    assert row.status == DecisionStatus.TIMEOUT and row.decision is None


async def test_tool_call_rejected(scenario):
    scenario.response = replace(RESPONSE, tool_calls=(ToolCall("id", "add", "{}"),))
    scenario.runtime.offer(*scenario.candidate())
    await scenario.finish()
    [row] = scenario.records
    assert row.status == DecisionStatus.INVALID_OUTPUT and row.decision is None


async def test_concurrency_has_no_queue_and_explicit_priority_is_group_scoped(scenario):
    candidate, message = scenario.candidate()
    scenario.runtime.offer(candidate, message)
    await scenario.called.wait()
    denied = scenario.candidate(group=200)
    scenario.runtime.offer(*denied)
    scenario.runtime.begin_explicit(denied[0].key)
    scenario.runtime.end_explicit(denied[0].key)
    assert [row.status for row in scenario.records] == ["busy"]
    scenario.runtime.begin_explicit(candidate.key)
    scenario.runtime.end_explicit(candidate.key)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    scenario.runtime.offer(*denied)
    assert [row.status for row in scenario.records] == ["busy", "superseded", "duplicate"]
    assert len(scenario.calls) == 1


async def test_cancellation_before_first_step_and_shutdown_release_resources(scenario):
    candidate, message = scenario.candidate()
    scenario.runtime.offer(candidate, message)
    scenario.runtime.begin_explicit(candidate.key)
    scenario.runtime.end_explicit(candidate.key)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not scenario.calls
    assert [row.status for row in scenario.records] == ["superseded"]
    scenario.runtime.offer(*scenario.candidate(group=200))
    await scenario.called.wait()
    await scenario.runtime.aclose()
    scenario.runtime.offer(*scenario.candidate(group=300))
    assert len(scenario.calls) == 1 and scenario.closed
    assert [row.status for row in scenario.records] == ["superseded", "cancelled"]
    assert not scenario.runtime._jobs and not scenario.runtime._consumed and not scenario.runtime._explicit
