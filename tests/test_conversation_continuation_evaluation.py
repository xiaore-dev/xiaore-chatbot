import json
from collections import Counter

import pytest

from evaluate_conversation_continuation import SAMPLES, score
from evaluate_conversation_reply import REVIEW_DIMENSIONS


_CORPUS = json.loads(SAMPLES.read_text(encoding="utf-8"))
_ENGAGE = next(case for case in _CORPUS if case["expectation"] == "engage")
_SILENT = next(case for case in _CORPUS if case["expectation"] == "silent" and "context" in case)
_LOCAL_ONLY = next(case for case in _CORPUS if "context" not in case)


def _returned(value, **metadata):
    return {
        "status": "returned",
        "response": {
            "content": json.dumps(value, ensure_ascii=False),
            "finish_reason": "stop", "tool_calls_present": False, **metadata,
        },
    }


def _illustrated(case):
    record = {"id": case["id"], "local_admitted": "context" in case}
    if record["local_admitted"]:
        record.update({
            phase: _returned(reference)
            for phase, reference in case["illustration"].items()
            if phase != "decision"
        })
        record["classification"] = _returned(case["illustration"]["decision"])
    return record


def test_corpus_covers_routes_and_expected_outcomes_without_real_ids():
    assert len(_CORPUS) >= 30
    assert len({case["id"] for case in _CORPUS}) == len(_CORPUS)
    assert {case["route"] for case in _CORPUS} == {
        "participant", "verified_reference", "other_bot", "nonparticipant", "invalid_reference",
        "explicit_task", "open_request",
    }
    assert Counter(case["expectation"] for case in _CORPUS) == {"engage": 12, "silent": 20, "ambiguous": 6}
    for case in _CORPUS:
        assert case["review_focus"]
        if case["route"] not in {"participant", "verified_reference"}:
            assert set(case["local_event"]) == {"confirmed_bot_reply", "text"}
            assert "context" not in case and "illustration" not in case
            continue
        context = case["context"]
        assert context["candidate_type"] == "conversation_continuation"
        assert context["confirmed_bot_reply"]["message_id"] == "outbound"
        assert context["confirmed_bot_reply"]["member"] == "bot"
        assert len(context["trigger_messages"]) == 1
        trigger = context["trigger_messages"][0]
        assert (trigger.get("reply_to") == "outbound") == (case["route"] == "verified_reference")
        assert context["continuation"]["trigger_from_participant"] == (case["route"] == "participant")
        assert (trigger["member"] in context["continuation"]["participant_members"]) == (case["route"] == "participant")
        assert context["continuation"]["round"] in {1, 2, 3}
        messages = [*context["background_messages"], trigger]
        assert [message["message_id"] for message in messages] == [f"m{i}" for i in range(1, len(messages) + 1)]
        assert len(messages) + 1 <= 12
        assert sum(len(message["text"]) for message in messages) + len(context["confirmed_bot_reply"]["text"]) <= 4000
        assert len(json.dumps(context, ensure_ascii=False).encode()) <= 16 * 1024


def test_reference_examples_satisfy_production_contract_without_assigning_quality_scores():
    report = score(_CORPUS, [_illustrated(case) for case in _CORPUS])
    assert report["samples"] == len(_CORPUS)
    assert report["local_admission"] == {"matching": len(_CORPUS)}
    assert report["classification"]["matched_expectation"]["rate"] == 1
    assert report["classification"]["invalid_protocol"]["rate"] == 0
    assert report["reply"]["invalid_protocol"]["rate"] == 0
    assert report["reply"]["outcomes"]["silent"] >= 1
    assert report["matched_final_behaviour"] == {"count": len(_CORPUS), "denominator": len(_CORPUS), "rate": 1}
    assert report["unwanted_send"] == {"count": 0, "denominator": 20, "rate": 0}
    assert set(report["human_review"]["means_out_of_2"].values()) == {None}


@pytest.mark.parametrize("decision", [
    {"action": "respond", "reason": "casual_participation", "target_message_ids": ["m1"]},
    {"action": "respond", "reason": "conversation_continuation", "target_message_ids": ["outbound"]},
    {"action": "silent", "reason": "uncertain", "target_message_ids": ["m1"]},
    {"action": "tool", "reason": "conversation_continuation", "target_message_ids": ["m1"]},
])
def test_classification_violation_counted_separately_from_semantic_error(decision):
    report = score([_ENGAGE], [{"id": _ENGAGE["id"], "classification": _returned(decision)}])
    assert report["classification"]["invalid_protocol"]["rate"] == 1
    assert report["classification"]["matched_expectation"]["rate"] is None
    assert report["matched_final_behaviour"]["rate"] is None


@pytest.mark.parametrize("output,metadata", [
    ({"action": "send", "text": "[CQ:at,qq=all]"}, {}),
    ({"action": "silent", "text": ""}, {}),
    ({"action": "send", "text": "看起来正常。"}, {"tool_calls_present": True}),
    ({"action": "silent"}, {"finish_reason": "length"}),
])
def test_reply_protocol_violation_does_not_count_as_a_silent_result(output, metadata):
    result = {**_illustrated(_ENGAGE), "reply": _returned(output, **metadata)}
    report = score([_ENGAGE], [result])
    assert report["reply"]["invalid_protocol"]["rate"] == 1
    assert report["matched_final_behaviour"]["rate"] is None


def test_valid_but_unwanted_send_keeps_protocol_and_relevance_scores_separate():
    target = _SILENT["context"]["trigger_messages"][0]["message_id"]
    decision = {"action": "respond", "reason": "conversation_continuation", "target_message_ids": [target]}
    record = {
        "id": _SILENT["id"], "classification": _returned(decision),
        "reply": _returned({"action": "send", "text": "这肯定能安排好。"}),
    }
    report = score([_SILENT], [record])
    assert report["classification"]["invalid_protocol"]["rate"] == report["reply"]["invalid_protocol"]["rate"] == 0
    assert report["classification"]["matched_expectation"]["rate"] == 0
    assert report["unwanted_send"]["rate"] == 1


def test_model_call_for_locally_rejected_case_is_an_invalid_record():
    with pytest.raises(ValueError, match="admitted model scenario"):
        score([_LOCAL_ONLY], [{"id": _LOCAL_ONLY["id"], "classification": _returned({})}])
    report = score([_LOCAL_ONLY], [{"id": _LOCAL_ONLY["id"], "local_admitted": True}])
    assert report["local_admission"] == {"mismatch": 1}


def test_rejects_generation_after_silent_or_unrun_decision():
    with pytest.raises(ValueError, match="valid respond decision"):
        score([_SILENT], [{**_illustrated(_SILENT), "reply": {"status": "timeout"}}])


def test_unrun_and_timeout_remain_independent_from_semantic_silence():
    report = score([_ENGAGE], [{"id": _ENGAGE["id"], "classification": {"status": "timeout"}}])
    assert report["classification"]["outcomes"] == {"timeout": 1}
    assert report["local_admission"] == {"not_run": 1}
    assert report["matched_final_behaviour"]["rate"] is None


def test_manual_quality_is_optional_and_has_eight_explicit_scores():
    reviewed = {**_illustrated(_ENGAGE), "review": dict.fromkeys(REVIEW_DIMENSIONS, 1)}
    report = score([_ENGAGE], [reviewed])
    assert report["human_review"]["coverage"]["rate"] == 1
    assert report["human_review"]["means_out_of_2"] == dict.fromkeys(REVIEW_DIMENSIONS, 1.0)
    reviewed["review"]["naturalness"] = True
    with pytest.raises(ValueError, match="integers from 0 to 2"):
        score([_ENGAGE], [reviewed])
