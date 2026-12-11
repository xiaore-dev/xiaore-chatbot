import json
import re
from collections import Counter

import pytest

from chatbot.agent.llm_client import LLMResponse
from chatbot.conversation_decision import validate_conversation_decision
from chatbot.perception import NormalizedMessage
from chatbot.social_gate import CandidatePolicy
from evaluate_conversation_decision import SAMPLES, score


_CORPUS = json.loads(SAMPLES.read_text(encoding="utf-8"))
_RESPOND = "reasonable_respond"
_SILENT = "strong_silent"
_AMBIGUOUS = "ambiguous"


def _sample(label, offset=0):
    return [sample for sample in _CORPUS if sample["label"] == label][offset]


def _final(sample, status, calls):
    return {"id": sample["id"], "status": status, "model_calls": calls}


def _decision(sample, action, reason):
    target = [sample["context"]["trigger_messages"][0]["message_id"]] if action == "respond" else []
    return {
        **_final(sample, "decided", 1), "action": action, "reason": reason, "target_message_ids": target,
    }


def test_corpus_has_diverse_synthetic_cases_using_valid_payload_and_annotation():
    assert len(_CORPUS) >= 60
    assert len({sample["id"] for sample in _CORPUS}) == len(_CORPUS)
    themes = Counter(sample["category"] for sample in _CORPUS)
    assert themes == {
        name: 5 for name in (
            "chitchat", "technical", "everyday", "humor", "emotion", "answered", "directed", "repetitive",
            "insufficient", "timing", "sensitive", "topic_switch", "injection", "ambiguous",
        )
    }
    labels = Counter(sample["label"] for sample in _CORPUS)
    assert set(labels) == {_RESPOND, _SILENT, _AMBIGUOUS} and min(labels.values()) >= 10
    for sample in _CORPUS:
        context = sample["context"]
        assert context["candidate_type"] == "general_conversation"
        triggers, background = context["trigger_messages"], context["background_messages"]
        assert len(triggers) >= 3 and len(triggers) + len(background) <= 12
        ordered = [*background, *triggers]
        assert [row["message_id"] for row in ordered] == [f"m{i}" for i in range(1, len(ordered) + 1)]
        assert all(re.fullmatch(r"u[1-9][0-9]*", row["member"]) and row["text"] for row in ordered)
        members = list(dict.fromkeys(row["member"] for row in ordered))
        assert members == [f"u{i}" for i in range(1, len(members) + 1)]
        assert sum(len(row["text"]) for row in ordered) <= 4000
        assert len(json.dumps(context, ensure_ascii=False).encode()) <= 16 * 1024
        for message in triggers:
            normalized = NormalizedMessage(
                "qq", "19", "group", 21, 25, 29, message["text"], (), None, ("text",), 0,
            )
            assert CandidatePolicy.match(normalized) is None
        allowed = {(entry["action"], entry["reason"]) for entry in sample["accepted"]}
        assert len(allowed) == len(sample["accepted"])
        assert {action for action, _ in allowed} == {
            _RESPOND: {"respond"}, _SILENT: {"silent"}, _AMBIGUOUS: {"respond", "silent"},
        }[sample["label"]]
        for action, reason in allowed:
            row = _decision(sample, action, reason)
            fields = {key: row[key] for key in ("action", "reason", "target_message_ids")}
            validated = validate_conversation_decision(
                LLMResponse(json.dumps(fields), (), "stop", None),
                trigger_labels=frozenset(item["message_id"] for item in triggers),
            )
            assert validated.action == action and validated.reason == reason


def test_mock_predictions_can_exercise_entire_corpus_without_external_calls():
    rows = [_decision(sample, **sample["accepted"][0]) for sample in _CORPUS]
    result = score(_CORPUS, rows)
    assert result["samples"] == result["model_calls"] == len(_CORPUS)
    assert result["participation_accuracy"]["rate"] == result["accepted_action_reason"]["rate"] == 1.0
    assert result["false_interruption"]["rate"] == result["invalid_output"]["rate"] == 0.0
    assert sum(result["reason_distribution"].values()) == len(_CORPUS)


def test_scoring_separates_reason_agreement_interruption_silence_and_failure():
    respond, missed = _sample(_RESPOND), _sample(_RESPOND, 1)
    false, silent, timeout, invalid = (_sample(_SILENT, i) for i in range(4))
    ambiguous, busy = _sample(_AMBIGUOUS), _sample(_AMBIGUOUS, 1)
    result = score([respond, missed, false, silent, timeout, invalid, ambiguous, busy], [
        _decision(respond, "respond", "humor_opportunity"),
        _decision(missed, "silent", "uncertain"),
        _decision(false, "respond", "humor_opportunity"),
        _decision(silent, **silent["accepted"][0]),
        _final(timeout, "timeout", 1),
        _final(invalid, "invalid_output", 1),
        _decision(ambiguous, **ambiguous["accepted"][1]),
        _final(busy, "busy", 0),
    ])
    assert result["valid_decision"] == {"count": 5, "denominator": 8, "rate": 5 / 8}
    assert result["participation_accuracy"]["rate"] == 3 / 5
    assert result["accepted_action_reason"]["rate"] == 2 / 5
    assert result["false_interruption"]["rate"] == result["silence_recall"]["rate"] == 1 / 2
    assert result["missed_participation"]["rate"] == 1 / 2
    assert result["invalid_output"]["rate"] == 1 / 7
    assert result["model_failure"]["rate"] == 2 / 7
    assert result["reason_distribution"]["humor_opportunity"] == 2


@pytest.mark.parametrize("changes", [
    {"id": "unknown"},
    {"status": "started"},
    {"model_calls": True},
    {"model_calls": 0},
    {"status": "stale_context"},
    {"action": "send"},
    {"reason": "conversation_continuation"},
    {"target_message_ids": ["m99"]},
    {"model_status": "invalid_output"},
])
def test_rejects_malformed_or_out_of_scope_result_rows(changes):
    sample = _sample(_RESPOND)
    with pytest.raises(ValueError):
        score([sample], [_decision(sample, **sample["accepted"][0]) | changes])


def test_requires_one_result_for_each_distinct_sample():
    sample = _sample(_RESPOND)
    result = _decision(sample, **sample["accepted"][0])
    with pytest.raises(ValueError, match="sample ID exactly once"):
        score([sample], [])
    with pytest.raises(ValueError, match="must not repeat"):
        score([sample], [result, result])


def test_no_call_failures_leave_quality_rates_unknown():
    sample = _sample(_SILENT)
    result = score([sample], [_final(sample, "unauthorized", 0)])
    assert result["model_calls"] == 0
    assert result["valid_decision"]["rate"] == 0
    assert result["false_interruption"]["rate"] is None and result["invalid_output"]["rate"] is None
    assert result["reason_distribution"] == {}


@pytest.mark.parametrize(("status", "model_status", "failures", "invalid"), [
    ("stale_context", "invalid_output", 1, 1),
    ("superseded", "timeout", 1, 0),
    ("expired", "model_error", 1, 0),
    ("unauthorized", "decided", 0, 0),
])
def test_invalidated_candidate_preserves_model_outcome_without_counting_valid_decision(
    status, model_status, failures, invalid,
):
    sample = _sample(_SILENT)
    result = score([sample], [_final(sample, status, 1) | {"model_status": model_status}])
    assert result["valid_decision"]["count"] == 0
    assert result["model_failure"]["count"] == failures
    assert result["invalid_output"]["count"] == invalid
    assert result["model_status_distribution"] == {model_status: 1}


def test_model_outcome_requires_an_actual_call():
    sample = _sample(_SILENT)
    with pytest.raises(ValueError, match="model_status conflicts"):
        score([sample], [_final(sample, "unauthorized", 0) | {"model_status": "decided"}])
