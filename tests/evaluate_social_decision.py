"""Score one set of decisions against the synthetic fixtures without network calls."""

import argparse
import json
from pathlib import Path

from chatbot.decision_runtime import DecisionStatus
from chatbot.social_decision import DecisionAction, DecisionReason, SocialDecision


SAMPLES = Path(__file__).resolve().parents[1] / "resources" / "social_decision_samples.json"
_MODEL_FAILURES = {DecisionStatus.TIMEOUT, DecisionStatus.INVALID_OUTPUT, DecisionStatus.MODEL_ERROR}


def score(samples: list[dict], results: list[dict]) -> dict:
    expected = {row["id"]: DecisionAction(row["expected"]) for row in samples}
    if {row["id"] for row in results} != expected.keys() or len(results) != len(expected):
        raise ValueError("Results must cover each sample ID exactly once.")

    eligible = {action: 0 for action in DecisionAction}
    incorrect = {action: 0 for action in DecisionAction}
    valid = failures = attempts = 0
    for row in results:
        status, calls = DecisionStatus(row["status"]), row["model_calls"]
        if type(calls) is not int or calls not in (0, 1):
            raise ValueError("model_calls must be 0 or 1.")
        attempts += calls
        if status in _MODEL_FAILURES:
            failures += calls
        if status is not DecisionStatus.DECIDED:
            if row.get("action") is not None or row.get("reason") is not None:
                raise ValueError("An invalidated result cannot carry a decision.")
            continue
        if calls != 1:
            raise ValueError("A valid model decision must have one call.")
        action = SocialDecision(DecisionAction(row["action"]), DecisionReason(row["reason"])).action
        label = expected[row["id"]]
        valid += 1
        eligible[label] += 1
        incorrect[label] += action != label

    def rate(count: int, denominator: int) -> dict:
        return {"count": count, "denominator": denominator, "rate": count / denominator if denominator else None}

    return {
        "false_respond": rate(incorrect[DecisionAction.SILENT], eligible[DecisionAction.SILENT]),
        "false_silent": rate(incorrect[DecisionAction.RESPOND], eligible[DecisionAction.RESPOND]),
        "valid_decision": rate(valid, len(samples)),
        "model_failure": rate(failures, attempts),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    print(json.dumps(score(
        json.loads(SAMPLES.read_text(encoding="utf-8")),
        json.loads(args.results.read_text(encoding="utf-8")),
    ), indent=2))


if __name__ == "__main__":
    main()
