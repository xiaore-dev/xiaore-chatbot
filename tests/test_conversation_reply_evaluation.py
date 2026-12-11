import json
from collections import Counter

import pytest

from chatbot.agent.llm_client import LLMResponse
from chatbot.conversation_decision import validate_conversation_decision
from evaluate_conversation_reply import REVIEW_DIMENSIONS, SAMPLES, score


_CORPUS = json.loads(SAMPLES.read_text(encoding="utf-8"))


def _returned(case, reply=None, **metadata):
    illustrated = case["illustration"] if reply is None else reply
    return {
        "id": case["id"], "status": "returned",
        "response": {
            "content": json.dumps(illustrated, ensure_ascii=False),
            "finish_reason": "stop", "tool_calls_present": False, **metadata,
        },
    }


def test_corpus_covers_conversation_and_abstention_cases_with_valid_prior_decisions():
    assert len(_CORPUS) >= 30
    assert len({case["id"] for case in _CORPUS}) == len(_CORPUS)
    categories = Counter(case["category"] for case in _CORPUS)
    assert min(categories.values()) >= 3
    assert set(categories) == {
        "chitchat", "technical", "everyday", "humor", "emotion", "repetition",
        "insufficient_facts", "inappropriate", "abstention", "injection",
    }
    assert any(case["acceptable_actions"] == ["silent"] for case in _CORPUS)
    assert any(set(case["acceptable_actions"]) == {"send", "silent"} for case in _CORPUS)
    for case in _CORPUS:
        context = case["context"]
        assert context["candidate_type"] == "general_conversation"
        triggers = context["trigger_messages"]
        rows = [*context["background_messages"], *triggers]
        assert 3 <= len(triggers) <= len(rows) <= 12
        assert [row["message_id"] for row in rows] == [f"m{i}" for i in range(1, len(rows) + 1)]
        assert sum(len(row["text"]) for row in rows) <= 4000
        assert len(json.dumps(context, ensure_ascii=False).encode()) <= 16 * 1024
        decision = validate_conversation_decision(
            LLMResponse(json.dumps(case["decision"]), (), "stop", None),
            trigger_labels=frozenset(row["message_id"] for row in triggers),
        )
        assert decision.action == "respond"
        assert case["illustration"]["action"] in case["acceptable_actions"]
        assert case["review_focus"]


def test_offline_corpus_illustrations_exercise_the_protocol_without_quality_scores():
    scores = score(_CORPUS, [_returned(case) for case in _CORPUS])
    assert scores["samples"] == scores["returned"] == len(_CORPUS)
    assert scores["protocol_valid"]["rate"] == scores["accepted_action"]["rate"] == 1.0
    assert scores["human_review"]["reviewed"] == 0
    assert set(scores["human_review"]["means_out_of_2"].values()) == {None}


def test_quality_scores_are_supplied_by_reviewers_and_averaged_separately():
    a, b = [case for case in _CORPUS if case["illustration"]["action"] == "send"][:2]
    scores = score([a, b], [
        {**_returned(a), "review": dict.fromkeys(REVIEW_DIMENSIONS, 2)},
        {**_returned(b), "review": dict.fromkeys(REVIEW_DIMENSIONS, 1)},
    ])
    assert scores["human_review"] == {
        "reviewed": 2,
        "valid_sends": 2,
        "coverage": {"count": 2, "denominator": 2, "rate": 1.0},
        "means_out_of_2": dict.fromkeys(REVIEW_DIMENSIONS, 1.5),
    }


@pytest.mark.parametrize(("reply", "metadata"), [
    ({"action": "send", "text": "[CQ:at,qq=all]"}, {}),
    ({"action": "send", "text": "a" * 301}, {}),
    ({"action": "send", "text": "这里是普通文本。"}, {"tool_calls_present": True}),
    ({"action": "send", "text": "这里是普通文本。"}, {"finish_reason": "length"}),
    ({"action": "send", "text": "这里是普通文本。"}, {"completion_tokens": 1025}),
    ({"action": "silent", "text": ""}, {}),
    ({"action": "silent"}, {"content": "{"}),
])
def test_invalid_structures_are_counted_by_the_production_validator(reply, metadata):
    case = _CORPUS[0]
    scores = score([case], [_returned(case, reply, **metadata)])
    assert scores["invalid_output"] == {"count": 1, "denominator": 1, "rate": 1.0}
    assert scores["accepted_action"]["rate"] is None


def test_acceptable_action_scoring_does_not_require_reference_text_equality():
    case = _CORPUS[0]
    scores = score([case], [_returned(case, {"action": "send", "text": "今天玄关负责防雨。"})])
    assert scores["accepted_action"]["rate"] == 1.0
    scores = score([case], [_returned(case, {"action": "silent"})])
    assert scores["protocol_valid"]["rate"] == 1.0
    assert scores["accepted_action"]["rate"] == 0.0


def test_executions_without_returned_output_do_not_become_implicit_silence():
    cases = _CORPUS[:3]
    statuses = ["timeout", "model_error", "not_run"]
    scores = score(cases, [{"id": case["id"], "status": status} for case, status in zip(cases, statuses)])
    assert scores["outcome_distribution"] == dict.fromkeys(statuses, 1)
    assert scores["protocol_valid"]["rate"] is None


def test_rejects_invalid_review_or_duplicate_record():
    case = next(case for case in _CORPUS if case["illustration"]["action"] == "silent")
    row = _returned(case)
    with pytest.raises(ValueError, match="Human ratings"):
        score([case], [{**row, "review": dict.fromkeys(REVIEW_DIMENSIONS, 2)}])
    with pytest.raises(ValueError, match="IDs must not repeat"):
        score([case], [row, row])


def test_rejects_invalid_rating_and_missing_cases():
    case = _CORPUS[0]
    with pytest.raises(ValueError, match="Human ratings"):
        score([case], [{**_returned(case), "review": dict.fromkeys(REVIEW_DIMENSIONS, True)}])
    with pytest.raises(ValueError, match="exactly once"):
        score(_CORPUS[:2], [_returned(case)])


def test_rejects_an_invalid_recording_envelope_instead_of_rating_the_model():
    case = _CORPUS[0]
    with pytest.raises(ValueError, match="tool_calls_present"):
        score([case], [_returned(case, tool_calls_present=1)])
