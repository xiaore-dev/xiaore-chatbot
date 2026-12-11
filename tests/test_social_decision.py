import json
from dataclasses import replace

import pytest

from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.group_context import GroupContextSnapshot, GroupKey
from chatbot.perception import NormalizedMessage, SocialConfigurationError, load_social_settings
from chatbot.social_decision import (
    DECISION_PROMPT, MAX_CONTEXT_BYTES, DecisionConfig, build_decision_context, validate_decision,
)
from chatbot.social_gate import SocialCandidate


KEY = GroupKey("qq", "1234567", 2345678)
CANDIDATE = SocialCandidate(KEY, 1, "open_help", 5, 0)
CURRENT = NormalizedMessage(
    "qq", KEY.bot_id, "group", KEY.chat_id, 987654, 1, "谁能帮我查开放时间？", (), None, ("text",), 0,
)


@pytest.mark.parametrize(("action", "reason"), [
    ("respond", "unanswered_open_request"), ("silent", "already_answered"),
    ("silent", "directed_to_others"), ("silent", "casual_conversation"),
    ("silent", "insufficient_context"), ("silent", "sensitive_topic"), ("silent", "uncertain"),
])
def test_valid_decisions(action, reason):
    response = LLMResponse(json.dumps({"action": action, "reason": reason}), (), "stop", None, "hidden")
    decision = validate_decision(response)
    assert (decision.action, decision.reason) == (action, reason)


def test_valid_decision_with_high_reported_completion_usage():
    response = LLMResponse('{"action":"silent","reason":"uncertain"}', (), "stop", TokenUsage(30, 1200, 1230))
    assert validate_decision(response).reason == "uncertain"


@pytest.mark.parametrize("content", [
    None, "not json", '["silent"]', '{"action":"silent"}', '{"action":true,"reason":"uncertain"}',
    '{"action":"active","reason":"uncertain"}', '{"action":"silent","reason":"other"}',
    '{"action":"respond","reason":"already_answered"}', '{"action":"silent","reason":"unanswered_open_request"}',
    '{"action":"silent","action":"silent","reason":"uncertain"}',
    '{"action":"silent","reason":"uncertain","reply":"hello"}',
    '{"action":"silent","reason":"uncertain"}{}', '\x60\x60\x60json\n{"action":"silent","reason":"uncertain"}\n\x60\x60\x60',
    " " * 1024 + '{"action":"silent","reason":"uncertain"}',
])
def test_invalid_decisions(content):
    with pytest.raises(ValueError):
        validate_decision(LLMResponse(content, (), "stop", None))


@pytest.mark.parametrize("changes", [
    {"finish_reason": "length"}, {"finish_reason": "tool_calls"}, {"finish_reason": None},
    {"tool_calls": (ToolCall("call", "add", "{}"),)},
])
def test_invalid_model_envelope(changes):
    response = LLMResponse('{"action":"silent","reason":"uncertain"}', (), "stop", None)
    with pytest.raises(ValueError):
        validate_decision(replace(response, **changes))


def test_context_scope_candidate_boundary_and_reply_order():
    earlier = replace(CURRENT, message_id=2, text="明天去吗")
    later = replace(CURRENT, message_id=3, sender_id=55555, text="十点开门", reply_to=1)
    private = replace(earlier, chat_type="private", text="private")
    other_bot = replace(earlier, bot_id="other", text="other-bot")
    other_group = replace(earlier, chat_id=99999, text="other-group")
    snapshot = GroupContextSnapshot(KEY, (earlier, CURRENT, private, other_bot, other_group, later), 8)
    result = build_decision_context(snapshot, CANDIDATE, CURRENT, DecisionConfig())
    assert json.loads(result.payload) == {
        "candidate": {"order": 2, "member": 1, "text": CURRENT.text},
        "background": [
            {"order": 1, "member": 1, "text": earlier.text},
            {"order": 3, "member": 2, "text": later.text, "reply_to": 2},
        ],
    }
    assert result.payload.count(CURRENT.text) == 1
    assert (result.revision, result.message_count) == (8, 3)
    assert all(str(item) not in result.payload for item in (KEY.bot_id, KEY.chat_id, CURRENT.sender_id, 55555))
    assert CURRENT.text not in DECISION_PROMPT


def test_open_request_context_preserves_anonymous_recipients_in_background():
    recipient, absent = 7643210, 9988776
    earlier = replace(
        CURRENT, message_id=2, text="这个先问你", mentions=(str(absent), str(recipient), KEY.bot_id, "all"),
        segment_types=("at", "text"),
    )
    later = replace(CURRENT, message_id=3, sender_id=recipient, text="我查到了")
    snapshot = GroupContextSnapshot(KEY, (earlier, CURRENT, later), 8)

    packed = build_decision_context(snapshot, CANDIDATE, CURRENT, DecisionConfig())

    payload = json.loads(packed.payload)
    assert payload["candidate"] == {"order": 2, "member": 1, "text": CURRENT.text}
    first_background, last_background = payload["background"]
    assert last_background["member"] == 2
    assert first_background["mentions"] == [3, last_background["member"], "bot", "all"]
    assert all(str(value) not in packed.payload for value in (recipient, absent, KEY.bot_id))


def test_context_limits_drop_background_and_reject_oversized_candidate():
    history = tuple(replace(CURRENT, message_id=i, text="你\x00") for i in range(2, 20))
    result = build_decision_context(
        GroupContextSnapshot(KEY, (*history, CURRENT), 5), CANDIDATE, CURRENT,
        DecisionConfig(max_context_messages=2, max_context_chars=len(CURRENT.text) + 2),
    )
    assert result.message_count == 2
    assert result.char_count == len(CURRENT.text) + 2

    bulky = replace(CURRENT, text="\x00" * 3999)
    with pytest.raises(ValueError, match="byte limit"):
        build_decision_context(GroupContextSnapshot(KEY, (bulky,), 5), CANDIDATE, bulky, DecisionConfig())
    bulky_background = replace(CURRENT, message_id=2, text="\x00" * 3900)
    result = build_decision_context(
        GroupContextSnapshot(KEY, (bulky_background, CURRENT), 5), CANDIDATE, CURRENT, DecisionConfig(),
    )
    assert result.message_count == 1
    assert result.serialized_bytes <= MAX_CONTEXT_BYTES
    with pytest.raises(ValueError):
        build_decision_context(
            GroupContextSnapshot(KEY, (CURRENT,), 5), CANDIDATE, CURRENT, DecisionConfig(max_context_chars=1),
        )


@pytest.mark.parametrize("snapshot", [
    GroupContextSnapshot(KEY, (), 5),
    GroupContextSnapshot(KEY, (CURRENT,), 4),
    GroupContextSnapshot(GroupKey("qq", "other", KEY.chat_id), (CURRENT,), 5),
])
def test_context_requires_current_candidate(snapshot):
    with pytest.raises(ValueError):
        build_decision_context(snapshot, CANDIDATE, CURRENT, DecisionConfig())


@pytest.mark.parametrize(("name", "value"), [
    ("MODE", "unexpected"), ("MODE", ""),
    ("MAX_CONTEXT_MESSAGES", "13"), ("MAX_CONTEXT_CHARS", "4001"),
    ("TIMEOUT_SECONDS", "nan"), ("CANDIDATE_TTL", "0"),
    ("MAX_INFLIGHT", "0"), ("TRANSFER_GROUP_ALLOWLIST", "invalid"),
])
def test_invalid_decision_configuration(name, value):
    with pytest.raises(SocialConfigurationError):
        DecisionConfig.from_settings({f"SOCIAL_DECISION_{name}": value})


def test_obsolete_output_token_limit_is_ignored():
    assert DecisionConfig.from_settings({"SOCIAL_DECISION_MAX_OUTPUT_TOKENS": "0"}) == DecisionConfig()


def test_decision_configuration_is_loaded_as_one_group(tmp_path):
    settings = tmp_path / ".env"
    settings.write_text("SOCIAL_DECISION_MODE=shadow\n")
    config = DecisionConfig.from_settings(load_social_settings(
        {"SOCIAL_DECISION_MODE": "off", "SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST": "123"}, env_file=settings,
    ))
    assert config.mode == "shadow"
    assert not config.transfer_group_allowlist
    assert DecisionConfig.from_settings({}).mode == "off"


def test_active_decision_configuration_is_opted_in_as_one_group(tmp_path):
    settings = tmp_path / ".env"
    settings.write_text("SOCIAL_DECISION_MODE=active\n")
    merged = load_social_settings({
        "SOCIAL_DECISION_MODE": "shadow", "SOCIAL_ACTIVE_GROUP_ALLOWLIST": "123",
        "SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST": "123",
    }, env_file=settings)
    config = DecisionConfig.from_settings(merged)
    assert config.mode == "active" and not config.transfer_group_allowlist
    assert "SOCIAL_ACTIVE_GROUP_ALLOWLIST" not in merged


def test_offline_evaluation_keeps_failures_out_of_false_silent():
    from evaluate_social_decision import score

    samples = [{"id": key, "expected": action} for key, action in (
        ("a", "respond"), ("b", "respond"), ("c", "silent"), ("d", "silent"),
    )]
    results = [
        {"id": "a", "status": "timeout", "model_calls": 1},
        {"id": "b", "status": "decided", "model_calls": 1, "action": "silent", "reason": "uncertain"},
        {"id": "c", "status": "decided", "model_calls": 1, "action": "respond", "reason": "unanswered_open_request"},
        {"id": "d", "status": "busy", "model_calls": 0},
    ]
    assert score(samples, results) == {
        "false_respond": {"count": 1, "denominator": 1, "rate": 1.0},
        "false_silent": {"count": 1, "denominator": 1, "rate": 1.0},
        "valid_decision": {"count": 2, "denominator": 4, "rate": 0.5},
        "model_failure": {"count": 1, "denominator": 3, "rate": 1 / 3},
    }
