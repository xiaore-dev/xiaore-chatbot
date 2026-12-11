import asyncio
import json
from dataclasses import replace

import pytest

from chatbot.action_gate import ActionGate, ActiveConfig, ConversationActiveConfig
from chatbot.agent.errors import LLMResponseError, LLMTimeoutError
from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.conversation_decision import ConversationDecision, ConversationDecisionReason
from chatbot.group_context import GroupKey
from chatbot.observation_runtime import ObservationCandidate
from chatbot.perception import SocialConfigurationError
from chatbot.social_context import SocialContext
from chatbot.social_decision import DecisionAction, DecisionReason, SocialDecision
from chatbot.social_gate import SocialCandidate
from chatbot.social_reply import (
    CONVERSATION_REPLY_PROMPT,
    ReplyStatus,
    SocialReplyGenerator,
    validate_conversation_reply,
    validate_conversation_reply_text,
)


KEY = GroupKey("qq", "100", 200)
OTHER = GroupKey("qq", "100", 201)
GROUPS = frozenset({KEY.chat_id, OTHER.chat_id})
TARGETS = frozenset({"m2", "m3"})
OPEN_DECISION = SocialDecision(DecisionAction.RESPOND, DecisionReason.UNANSWERED)
DECISION = ConversationDecision(
    DecisionAction.RESPOND, ConversationDecisionReason.HUMOR_OPPORTUNITY, ("m2",),
)
PAYLOAD = json.dumps({
    "candidate_type": "general_conversation",
    "trigger_messages": [{"message_id": "m2", "text": "私有群聊数据（模拟）"}],
    "background_messages": [],
}, ensure_ascii=False)
CONTEXT = SocialContext(PAYLOAD, 2, 1, 12, len(PAYLOAD.encode()))
RESPONSE = LLMResponse('{"action":"send","text":"它今天也是稳定发挥。"}', (), "stop", TokenUsage(50, 20, 70))


class Clock:
    now = 1.0

    def __call__(self):
        return self.now


class Client:
    def __init__(self, response=RESPONSE, *, error=None, clock=None, advance=0):
        self.response = response
        self.error = error
        self.clock = clock
        self.advance = advance
        self.calls = []

    async def chat(self, messages, tools=None):
        self.calls.append((messages, tools))
        if self.clock is not None:
            self.clock.now += self.advance
        if self.error is not None:
            raise self.error
        return self.response

    async def aclose(self):
        pass


def candidate(clock, key=KEY, candidate_id="ordinary-one"):
    return ObservationCandidate(candidate_id, key, (12, 13), 2, 2, clock(), clock())


def evaluate(gate, admission, decision=DECISION, **options):
    return gate.evaluate_conversation(admission, decision, **{
        "trigger_labels": TARGETS,
        "decided_at": 1.0,
        "active": True,
        "authorized": True,
        **options,
    })


@pytest.fixture
def gates():
    clock = Clock()
    config = ActiveConfig(group_allowlist=GROUPS, max_global_hour=2)
    conversation = ConversationActiveConfig(True, GROUPS, GROUPS)
    return ActionGate(config, clock=clock, conversation_active=conversation), clock


def test_active_configuration_is_independent_and_closed_by_default():
    assert ConversationActiveConfig.from_settings({}) == ConversationActiveConfig()
    settings = {
        "SOCIAL_CONVERSATION_ACTIVE_ENABLED": "true",
        "SOCIAL_CONVERSATION_REPLY_TRANSFER_GROUP_ALLOWLIST": "200,201",
        "SOCIAL_CONVERSATION_ACTIVE_GROUP_ALLOWLIST": "200",
    }
    assert ConversationActiveConfig.from_settings(settings) == ConversationActiveConfig(
        True, GROUPS, frozenset({200}),
    )
    for name in (
        "SOCIAL_CONVERSATION_REPLY_TRANSFER_GROUP_ALLOWLIST", "SOCIAL_CONVERSATION_ACTIVE_GROUP_ALLOWLIST",
    ):
        with pytest.raises(SocialConfigurationError, match=name) as error:
            ConversationActiveConfig.from_settings({**settings, name: "fixture-private-value"})
        assert "fixture-private-value" not in str(error.value)


@pytest.mark.parametrize(("conversation", "existing", "authorized"), [
    (ConversationActiveConfig(), GROUPS, True),
    (ConversationActiveConfig(True, frozenset(), GROUPS), GROUPS, True),
    (ConversationActiveConfig(True, GROUPS, frozenset()), GROUPS, True),
    (ConversationActiveConfig(True, GROUPS, GROUPS), frozenset(), True),
    (ConversationActiveConfig(True, GROUPS, GROUPS), GROUPS, False),
])
def test_admission_requires_both_p3_permissions_and_existing_active_authority(conversation, existing, authorized):
    clock = Clock()
    gate = ActionGate(ActiveConfig(group_allowlist=existing), clock=clock, conversation_active=conversation)
    assert gate.begin_conversation(candidate(clock), active=True, authorized=authorized) is None


def test_shadow_cannot_issue_a_permit_or_enter_legacy_gate(gates):
    gate, clock = gates
    item = candidate(clock)
    assert gate.begin_conversation(item, active=False, authorized=True) is None
    assert evaluate(gate, item).reason == "invalid_candidate"
    assert gate.evaluate(item, DECISION, active=True, authorized=True).reason == "invalid_candidate"
    legacy = SocialCandidate(KEY, 12, "open_help", 1, clock())
    assert gate.evaluate(legacy, DECISION, active=True, authorized=True).reason == "invalid_decision"
    other_gate = ActionGate(ActiveConfig(group_allowlist=GROUPS), conversation_active=ConversationActiveConfig(
        True, GROUPS, GROUPS,
    ), clock=clock)
    foreign = other_gate.begin_conversation(item, active=True, authorized=True)
    assert evaluate(gate, foreign).reason == "invalid_candidate"


def test_gate_binds_preflight_decision_and_debits_only_a_valid_attempt(gates):
    gate, clock = gates
    token = gate.begin_conversation(candidate(clock), active=True, authorized=True)
    assert token is not None
    assert evaluate(gate, token, record_attempt=True).reason == "invalid_decision"
    assert evaluate(gate, token, trigger_labels=frozenset({"m3"})).reason == "invalid_decision"
    assert evaluate(gate, token, authorized=False).reason == "unauthorized"
    assert evaluate(gate, token, explicit_conflict=True).reason == "blocked_by_explicit_task"
    assert evaluate(gate, token, social_conflict=True).reason == "busy"
    first = evaluate(gate, token)
    assert first.allowed and first.global_used == 0
    assert evaluate(gate, token, replace(DECISION), record_attempt=True).reason == "invalid_decision"
    sent = evaluate(gate, token, record_attempt=True)
    assert sent.allowed and sent.group_used == sent.global_used == 1
    assert evaluate(gate, token, record_attempt=True).reason == "duplicate"


def test_ordinary_and_open_help_share_cooldown_and_global_send_budget(gates):
    gate, clock = gates
    legacy = SocialCandidate(KEY, 12, "open_help", 1, clock())
    assert gate.evaluate(legacy, OPEN_DECISION, active=True, authorized=True, record_attempt=True).allowed
    token = gate.begin_conversation(candidate(clock), active=True, authorized=True)
    assert evaluate(gate, token).reason == "cooldown"
    token = gate.begin_conversation(candidate(clock, OTHER), active=True, authorized=True)
    assert evaluate(gate, token).allowed
    assert evaluate(gate, token, record_attempt=True).global_used == 2
    clock.now = 301.0
    legacy = replace(legacy, message_id=13, created_at=clock())
    assert gate.evaluate(legacy, OPEN_DECISION, active=True, authorized=True).reason == "global_rate_limited"


def test_conversation_active_caps_decision_and_total_deadline():
    clock = Clock()
    gate = ActionGate(
        ActiveConfig(group_allowlist=GROUPS, max_age_seconds=40), decision_ttl=30, clock=clock,
        conversation_active=ConversationActiveConfig(True, GROUPS, GROUPS),
    )
    token = gate.begin_conversation(candidate(clock), active=True, authorized=True)
    clock.now = 11
    assert evaluate(gate, token, decided_at=11).reason == "expired"
    clock.now = 20.999
    assert evaluate(gate, token, decided_at=10.999).allowed
    clock.now = 21
    assert evaluate(gate, token, decided_at=10.999, record_attempt=True).reason == "expired"


@pytest.mark.parametrize("value", [
    " ", "a" * 301, "嗨\x00", "嗨\udc00", "[cQ:at,qq=all]",
    "&#91;CQ:image,file=demo]", "［ＣＱ：face,id=1］", "/mute 123", "@全体成员",
])
def test_plain_conversation_reply_fails_closed_on_platform_commands_and_invalid_text(value):
    with pytest.raises(ValueError):
        validate_conversation_reply_text(value, max_reply_chars=500)


@pytest.mark.parametrize("response", [
    replace(RESPONSE, content='{"action":"silent","text":""}'),
    replace(RESPONSE, content='{"action":"send","text":"文本","reply_to":"m2"}'),
    replace(RESPONSE, content='{"action":"send","text":{"type":"face"}}'),
    replace(RESPONSE, content='{"action":"unsupported"}'),
    replace(RESPONSE, tool_calls=(ToolCall("1", "search", "{}"),)),
    replace(RESPONSE, finish_reason="length"),
    replace(RESPONSE, usage=TokenUsage(20, 1025, 1045)),
])
def test_conversation_reply_reuses_strict_output_protocol(response):
    with pytest.raises(ValueError):
        validate_conversation_reply(response, max_reply_chars=300)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    ConversationDecisionReason.MEANINGFUL_CONTRIBUTION,
    ConversationDecisionReason.CASUAL_PARTICIPATION,
    ConversationDecisionReason.HUMOR_OPPORTUNITY,
    ConversationDecisionReason.EMOTIONAL_ACKNOWLEDGMENT,
])
async def test_natural_generation_keeps_original_context_and_tracks_exact_attempt(reason):
    client = Client()
    generator = SocialReplyGenerator(client, max_reply_chars=500, timeout_seconds=20)
    starts = []
    result = await generator.generate_conversation(
        CONTEXT, replace(DECISION, reason=reason), remaining_seconds=20, on_attempt=lambda: starts.append(True),
    )
    assert starts == [True] and result.status is ReplyStatus.SEND and result.model_calls == 1
    (messages, tools), = client.calls
    assert tools is None and messages[1] == {"role": "user", "content": PAYLOAD}
    assert messages[0]["content"].startswith(CONVERSATION_REPLY_PROMPT)
    assert reason.value in messages[0]["content"] and '"m2"' in messages[0]["content"]
    assert "私有群聊数据（模拟）" not in messages[0]["content"]
    assert "300" in messages[0]["content"] and result.text not in repr(result)


@pytest.mark.asyncio
async def test_reply_to_address_preserves_the_marked_target_and_acknowledgement_instruction():
    payload = json.loads(PAYLOAD)
    payload["trigger_messages"][0].update(text="小热", addressed_to_bot=True)
    context = replace(CONTEXT, payload=json.dumps(payload, ensure_ascii=False))
    result_response = replace(RESPONSE, content='{"action":"send","text":"我在，想问什么？"}')
    client = Client(result_response)
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8)
    decision = replace(DECISION, reason=ConversationDecisionReason.CASUAL_PARTICIPATION)

    result = await generator.generate_conversation(context, decision, remaining_seconds=8)

    assert result.status is ReplyStatus.SEND and result.text == "我在，想问什么？"
    (messages, tools), = client.calls
    assert tools is None
    assert "addressed_to_bot=true" in messages[0]["content"] and '"target_message_ids":["m2"]' in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(("response", "error", "status"), [
    (replace(RESPONSE, content='{"action":"silent"}'), None, ReplyStatus.SILENT),
    (replace(RESPONSE, content='not JSON'), None, ReplyStatus.INVALID_OUTPUT),
    (RESPONSE, LLMResponseError("synthetic private error"), ReplyStatus.INVALID_OUTPUT),
    (RESPONSE, LLMTimeoutError("synthetic private error"), ReplyStatus.TIMEOUT),
    (RESPONSE, OSError("synthetic private error"), ReplyStatus.MODEL_ERROR),
])
async def test_conversation_generation_can_abstain_and_never_retries(response, error, status):
    client = Client(response, error=error)
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8)
    result = await generator.generate_conversation(CONTEXT, DECISION, remaining_seconds=20)
    assert result.status is status and result.model_calls == len(client.calls) == 1
    assert result.text is None and "synthetic private error" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(("remaining", "timeout", "advance"), [(20, 20, 8), (2, 20, 2), (20, 1, 1)])
async def test_natural_generation_uses_earlier_timeout_without_resetting_age(remaining, timeout, advance):
    clock = Clock()
    client = Client(clock=clock, advance=advance)
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=timeout, clock=clock)
    result = await generator.generate_conversation(CONTEXT, DECISION, remaining_seconds=remaining)
    assert result.status is ReplyStatus.TIMEOUT and result.model_calls == len(client.calls) == 1


@pytest.mark.asyncio
async def test_expired_and_non_respond_decisions_skip_generation():
    client = Client()
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8)
    expired = await generator.generate_conversation(CONTEXT, DECISION, remaining_seconds=0)
    silent = ConversationDecision(DecisionAction.SILENT, ConversationDecisionReason.UNCERTAIN, ())
    denied = await generator.generate_conversation(CONTEXT, silent, remaining_seconds=20)
    assert expired.status is ReplyStatus.TIMEOUT and denied.status is ReplyStatus.INVALID_OUTPUT
    assert not client.calls and expired.model_calls == denied.model_calls == 0


@pytest.mark.asyncio
async def test_conversation_reply_propagates_cancellation():
    generator = SocialReplyGenerator(Client(error=asyncio.CancelledError()), max_reply_chars=300, timeout_seconds=8)
    with pytest.raises(asyncio.CancelledError):
        await generator.generate_conversation(CONTEXT, DECISION, remaining_seconds=20)
