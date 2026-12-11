"""Score recorded P4 model envelopes and optional human ratings without an API call."""

import argparse
import json
from collections import Counter
from pathlib import Path

from chatbot.agent.llm_client import LLMResponse
from chatbot.conversation_decision import validate_conversation_decision
from chatbot.social_reply import validate_conversation_reply
from evaluate_conversation_reply import REVIEW_DIMENSIONS, _by_id, _rate, _recorded_response


SAMPLES = Path(__file__).resolve().parents[1] / "resources" / "conversation_continuation_samples.json"
_CANDIDATE_TYPE = "conversation_continuation"
_NO_RESPONSE = {"not_run", "timeout", "model_error"}


def _stage(record: object) -> tuple[str, LLMResponse | None]:
    if not isinstance(record, dict) or type(status := record.get("status")) is not str:
        raise ValueError("Each phase must record an execution status.")
    if status in _NO_RESPONSE and record.keys() == {"status"}:
        return status, None
    if status == "returned" and record.keys() == {"status", "response"} and isinstance(record["response"], dict):
        return status, _recorded_response(record["response"])
    raise ValueError("Invalid phase record.")


def _count_review(ratings: object, outcome: str, totals: Counter[str]) -> int:
    if ratings is None:
        return 0
    if outcome != "send" or not isinstance(ratings, dict) or ratings.keys() != set(REVIEW_DIMENSIONS):
        raise ValueError("Human ratings require a valid send response and all review dimensions.")
    if any(type(score) is not int or not 0 <= score <= 2 for score in ratings.values()):
        raise ValueError("Human ratings must be integers from 0 to 2.")
    totals.update(ratings)
    return 1


def score(samples: list[dict], results: list[dict]) -> dict:
    expected, recorded = _by_id(samples), _by_id(results)
    if expected.keys() != recorded.keys():
        raise ValueError("Results must cover each sample ID exactly once.")

    gate, classification, reasons, replies, review_totals = (Counter() for _ in range(5))
    decisions_matched = final_matched = observed = forced_silence = unwanted = reviewed = 0
    for case_id, row in recorded.items():
        case = expected[case_id]
        context = case.get("context")
        admitted = row.get("local_admitted")
        if admitted is not None and type(admitted) is not bool:
            raise ValueError("local_admitted must be true, false or null.")
        if admitted is None:
            gate["not_run"] += 1
        else:
            gate["matching" if admitted == bool(context) else "mismatch"] += 1

        decision_status, raw_decision = _stage(row.get("classification", {"status": "not_run"}))
        reply_status, raw_reply = _stage(row.get("reply", {"status": "not_run"}))
        if decision_status != "not_run" and (context is None or admitted is False):
            raise ValueError("Classification records require an admitted model scenario.")
        if raw_decision is not None:
            triggers = frozenset(item["message_id"] for item in context["trigger_messages"])
            try:
                decision = validate_conversation_decision(
                    raw_decision, trigger_labels=triggers, candidate_type=_CANDIDATE_TYPE,
                )
            except (ValueError, RecursionError):
                decision_status = "invalid_output"
            else:
                decision_status = decision.action.value
                reasons[decision.reason.value] += 1
                decisions_matched += int(case["expectation"] in {
                    "ambiguous", "engage" if decision_status == "respond" else "silent",
                })
        classification[decision_status] += 1

        if reply_status != "not_run" and decision_status != "respond":
            raise ValueError("Generation records require a valid respond decision.")
        if raw_reply is not None:
            try:
                text = validate_conversation_reply(raw_reply, max_reply_chars=300)
            except (ValueError, RecursionError):
                reply_status = "invalid_output"
            else:
                reply_status = "silent" if text is None else "send"
        if decision_status == "respond":
            replies[reply_status] += 1

        reviewed += _count_review(row.get("review"), reply_status, review_totals)
        if (context is None and admitted is False) or decision_status == "silent" or reply_status in {"send", "silent"}:
            observed += 1
            sent = reply_status == "send"
            final_matched += int(case["expectation"] in {"ambiguous", "engage" if sent else "silent"})
            forced_silence += int(case["expectation"] == "silent")
            unwanted += int(case["expectation"] == "silent" and sent)

    valid_decisions = classification["respond"] + classification["silent"]
    valid_replies = replies["send"] + replies["silent"]
    return {
        "samples": len(samples),
        "local_admission": dict(sorted(gate.items())),
        "classification": {
            "outcomes": dict(sorted(classification.items())),
            "reasons": dict(sorted(reasons.items())),
            "invalid_protocol": _rate(classification["invalid_output"], valid_decisions + classification["invalid_output"]),
            "matched_expectation": _rate(decisions_matched, valid_decisions),
        },
        "reply": {
            "outcomes": dict(sorted(replies.items())),
            "invalid_protocol": _rate(replies["invalid_output"], valid_replies + replies["invalid_output"]),
        },
        "matched_final_behaviour": _rate(final_matched, observed),
        "unwanted_send": _rate(unwanted, forced_silence),
        "human_review": {
            "coverage": _rate(reviewed, replies["send"]),
            "means_out_of_2": {
                dimension: review_totals[dimension] / reviewed if reviewed else None
                for dimension in REVIEW_DIMENSIONS
            },
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--source", choices=("mock", "manual_model"), default="unspecified")
    args = parser.parse_args()
    report = score(json.loads(SAMPLES.read_text(encoding="utf-8")), json.loads(args.results.read_text(encoding="utf-8")))
    print(json.dumps({"source": args.source, **report}, indent=2))


if __name__ == "__main__":
    main()
