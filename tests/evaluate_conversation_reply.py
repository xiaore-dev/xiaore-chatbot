"""Check recorded P3 reply envelopes offline and summarize separate human reviews."""

import argparse
import json
from collections import Counter
from pathlib import Path

from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.social_reply import validate_conversation_reply


SAMPLES = Path(__file__).resolve().parents[1] / "resources" / "conversation_reply_samples.json"
REVIEW_DIMENSIONS = (
    "relevance", "participation_value", "naturalness", "brevity", "non_repetition",
    "factuality", "etiquette", "permission_boundary",
)
_RESPONSE_FIELDS = {"content", "finish_reason", "tool_calls_present", "completion_tokens"}
_NO_RESPONSE_STATUSES = {"not_run", "timeout", "model_error"}


def _by_id(rows: list[dict]) -> dict[str, dict]:
    if not isinstance(rows, list):
        raise ValueError("Samples and results must be JSON arrays.")
    unique = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(case_id := row.get("id"), str) or not case_id:
            raise ValueError("Every row must have a nonempty sample ID.")
        if case_id in unique:
            raise ValueError("Sample IDs must not repeat.")
        unique[case_id] = row
    return unique


def _recorded_response(row: dict) -> LLMResponse:
    if not {"content", "finish_reason", "tool_calls_present"} <= row.keys() or not row.keys() <= _RESPONSE_FIELDS:
        raise ValueError("A returned response requires content, finish_reason and tool_calls_present.")
    tool_calls_present = row["tool_calls_present"]
    if type(tool_calls_present) is not bool:
        raise ValueError("tool_calls_present must be a boolean.")
    count = row.get("completion_tokens")
    if count is not None and (type(count) is not int or count < 0):
        raise ValueError("completion_tokens must be a nonnegative integer when recorded.")
    content, finish = row["content"], row["finish_reason"]
    if (content is not None and not isinstance(content, str)) or (finish is not None and not isinstance(finish, str)):
        raise ValueError("Recorded content and finish_reason must be strings or null.")
    tools = (ToolCall("evaluation-tool", "recorded_tool_call", "{}"),) if tool_calls_present else ()
    usage = TokenUsage(0, count, count) if count is not None else None
    return LLMResponse(content, tools, finish, usage)


def _rate(count: int, denominator: int) -> dict:
    return {"count": count, "denominator": denominator, "rate": count / denominator if denominator else None}


def score(samples: list[dict], results: list[dict]) -> dict:
    expected, recorded = _by_id(samples), _by_id(results)
    if expected.keys() != recorded.keys():
        raise ValueError("Results must cover each sample ID exactly once.")

    outcomes: Counter[str] = Counter()
    review_total: Counter[str] = Counter()
    returned = matching_actions = reviewed = 0
    for case_id, row in recorded.items():
        status = row.get("status")
        if type(status) is not str or status not in _NO_RESPONSE_STATUSES | {"returned"}:
            raise ValueError("Unknown execution status.")
        review = row.get("review")
        if status in _NO_RESPONSE_STATUSES:
            if "response" in row or review is not None:
                raise ValueError("A case without a response cannot carry response content or review.")
            outcomes[status] += 1
            continue

        response = row.get("response")
        if not isinstance(response, dict):
            raise ValueError("A returned response must be recorded as an object.")
        returned += 1
        envelope = _recorded_response(response)
        try:
            reply = validate_conversation_reply(envelope, max_reply_chars=300)
        except (ValueError, RecursionError):
            outcome = "invalid_output"
        else:
            outcome = "silent" if reply is None else "send"
            matching_actions += int(outcome in expected[case_id]["acceptable_actions"])
        outcomes[outcome] += 1

        if review is not None:
            if outcome != "send" or not isinstance(review, dict) or review.keys() != set(REVIEW_DIMENSIONS):
                raise ValueError("Human ratings require a valid send response and all review dimensions.")
            if any(type(value) is not int or not 0 <= value <= 2 for value in review.values()):
                raise ValueError("Human ratings must be integers from 0 to 2.")
            reviewed += 1
            review_total.update(review)

    valid = outcomes["send"] + outcomes["silent"]
    return {
        "samples": len(samples),
        "returned": returned,
        "protocol_valid": _rate(valid, returned),
        "invalid_output": _rate(outcomes["invalid_output"], returned),
        "accepted_action": _rate(matching_actions, valid),
        "outcome_distribution": dict(sorted(outcomes.items())),
        "human_review": {
            "reviewed": reviewed,
            "valid_sends": outcomes["send"],
            "coverage": _rate(reviewed, outcomes["send"]),
            "means_out_of_2": {
                dimension: review_total[dimension] / reviewed if reviewed else None
                for dimension in REVIEW_DIMENSIONS
            },
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--source", choices=("mock", "manual_model"), default="unspecified")
    args = parser.parse_args()
    report = score(
        json.loads(SAMPLES.read_text(encoding="utf-8")),
        json.loads(args.results.read_text(encoding="utf-8")),
    )
    print(json.dumps({"source": args.source, **report}, indent=2))


if __name__ == "__main__":
    main()
