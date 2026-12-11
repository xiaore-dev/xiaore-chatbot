"""Score recorded P2 Shadow results against synthetic, hand-labeled conversations offline."""

import argparse
import json
from collections import Counter
from pathlib import Path

from chatbot.agent.llm_client import LLMResponse
from chatbot.conversation_decision import validate_conversation_decision
from chatbot.decision_runtime import DecisionStatus
from chatbot.social_decision import DecisionAction


SAMPLES = Path(__file__).resolve().parents[1] / "resources" / "conversation_decision_samples.json"
_LABELS = {
    "strong_silent": frozenset({"silent"}),
    "reasonable_respond": frozenset({"respond"}),
    "ambiguous": frozenset({"respond", "silent"}),
}
_MODEL_FAILURE = frozenset({"timeout", "invalid_output", "model_error"})
_MODEL_OUTCOMES = _MODEL_FAILURE | {"decided"}
_OUTCOMES = frozenset(status.value for status in DecisionStatus if status is not DecisionStatus.STARTED)
_DECISION_FIELDS = ("action", "reason", "target_message_ids")


def _rate(numerator: int, denominator: int) -> dict:
    return {
        "count": numerator,
        "denominator": denominator,
        "rate": numerator / denominator if denominator else None,
    }


def _unique_by_id(rows: list[dict]) -> dict:
    if not isinstance(rows, list):
        raise ValueError("Samples and results must be JSON arrays.")
    seen = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(sample_id := row.get("id"), str) or not sample_id:
            raise ValueError("Every row must have a nonempty sample ID.")
        if sample_id in seen:
            raise ValueError("Sample IDs must not repeat.")
        seen[sample_id] = row
    return seen


def score(samples: list[dict], results: list[dict]) -> dict:
    expected = _unique_by_id(samples)
    recorded = _unique_by_id(results)
    if expected.keys() != recorded.keys():
        raise ValueError("Results must cover each sample ID exactly once.")

    outcomes: Counter[str] = Counter()
    model_outcomes: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    eligible: Counter[str] = Counter()
    correct_decisions = correct_actions = false_respond = false_silent = model_calls = 0
    invalid_outputs = model_failures = 0
    for sample_id, row in recorded.items():
        status, calls = row.get("status"), row.get("model_calls")
        if not isinstance(status, str) or status not in _OUTCOMES:
            raise ValueError("Unknown final classification status.")
        if type(calls) is not int or calls not in (0, 1):
            raise ValueError("model_calls must be the integer 0 or 1.")
        model_status = row.get("model_status")
        if model_status is not None and (
            not calls or not isinstance(model_status, str) or model_status not in _MODEL_OUTCOMES
            or (status in _MODEL_OUTCOMES and model_status != status)
        ):
            raise ValueError("model_status conflicts with the final status or call count.")
        outcomes[status] += 1
        model_calls += calls
        model_status = model_status or status
        if calls and model_status in _MODEL_OUTCOMES:
            model_outcomes[model_status] += 1
        if model_status in _MODEL_FAILURE:
            model_failures += calls
            invalid_outputs += calls if model_status == "invalid_output" else 0
        if status != "decided":
            if any(row.get(field) is not None for field in _DECISION_FIELDS):
                raise ValueError("An unsuccessful or invalidated result cannot carry a decision.")
            continue
        if calls != 1:
            raise ValueError("A recorded decision must correspond to one model call.")
        sample = expected[sample_id]
        trigger_labels = frozenset(item["message_id"] for item in sample["context"]["trigger_messages"])
        response = LLMResponse(
            json.dumps({field: row.get(field) for field in _DECISION_FIELDS}), (), "stop", None,
        )
        decision = validate_conversation_decision(response, trigger_labels=trigger_labels)
        accepted = {(item["action"], item["reason"]) for item in sample["accepted"]}
        accepted_actions = {action for action, _ in accepted}
        label = sample["label"]
        if accepted_actions != _LABELS.get(label):
            raise ValueError("Sample label and acceptable actions disagree.")
        eligible[label] += 1
        reasons[decision.reason.value] += 1
        correct_decisions += (decision.action.value, decision.reason.value) in accepted
        correct_actions += decision.action.value in accepted_actions
        false_respond += label == "strong_silent" and decision.action is DecisionAction.RESPOND
        false_silent += label == "reasonable_respond" and decision.action is DecisionAction.SILENT

    valid = outcomes["decided"]
    return {
        "samples": len(samples),
        "model_calls": model_calls,
        "valid_decision": _rate(valid, len(samples)),
        "participation_accuracy": _rate(correct_actions, valid),
        "accepted_action_reason": _rate(correct_decisions, valid),
        "false_interruption": _rate(false_respond, eligible["strong_silent"]),
        "silence_recall": _rate(eligible["strong_silent"] - false_respond, eligible["strong_silent"]),
        "missed_participation": _rate(false_silent, eligible["reasonable_respond"]),
        "invalid_output": _rate(invalid_outputs, model_calls),
        "model_failure": _rate(model_failures, model_calls),
        "eligible_by_label": dict(sorted(eligible.items())),
        "status_distribution": dict(sorted(outcomes.items())),
        "model_status_distribution": dict(sorted(model_outcomes.items())),
        "reason_distribution": dict(sorted(reasons.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--source", choices=("mock", "manual_shadow"), default="unspecified")
    args = parser.parse_args()
    report = score(
        json.loads(SAMPLES.read_text(encoding="utf-8")),
        json.loads(args.results.read_text(encoding="utf-8")),
    )
    print(json.dumps({"source": args.source, **report}, indent=2))


if __name__ == "__main__":
    main()
