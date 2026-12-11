"""Preview, run, or score a classification-only MiniMax effort experiment."""

import argparse
import asyncio
import json
import logging
import os
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from importlib.metadata import version
from math import ceil, isclose, isfinite
from pathlib import Path
from statistics import fmean, median
from time import monotonic
from typing import TextIO

from openai import APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient, OpenAIError

from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import LLMConfigurationError, LLMResponseError
from chatbot.agent.llm_client import (
    LLMResponse, _allow_sdk_log, _parse_response, _sdk_request_active, _sdk_traffic_loggers,
)
from chatbot.conversation_decision import (
    CONTINUATION_DECISION_PROMPT, CONVERSATION_CONTINUATION, CONVERSATION_DECISION_PROMPT,
    GENERAL_CONVERSATION, validate_conversation_decision,
)
from chatbot.social_context import _json_bytes
from chatbot.social_decision import MAX_CONTEXT_BYTES, MAX_OUTPUT_BYTES, _unique_object


ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "resources" / "conversation_reasoning_effort_panel.json"
MODEL = "MiniMax-M3.1-Flash"
BASE_URL = "https://api.minimax.cn/v1"
MAX_CALLS = 48
TIMEOUT_SECONDS = 8.0
PAUSE_SECONDS = 2.0
THRESHOLDS = {
    "min_valid": 20, "max_false_interruptions": 0, "max_out_of_trigger": 0,
    "min_wait_reduction": 0.15, "min_improved_samples": 8, "failure_delta": 2,
}
_SOURCES = {"p2": "conversation_decision_samples.json", "p4": "conversation_continuation_samples.json"}
_CONTEXT_KEYS = (
    "candidate_type", "trigger_messages", "background_messages", "confirmed_bot_reply", "continuation",
)
_LABELS = {"reasonable_respond": "engage", "strong_silent": "silent", "ambiguous": "ambiguous"}
_RESULT_REASONS = {
    "valid": {"decided"},
    "invalid_output": {"invalid_response", "invalid_json", "invalid_contract", "out_of_trigger", "truncated", "oversized"},
    "timeout": {"timeout"},
    "model_error": {"model_error", "request_rejected", "rate_limited"},
}
_STOP_REASONS = {"completed", "budget_exhausted", "interrupted", "request_rejected", "rate_limited"}
_RESULT_FIELDS = {"status", "reason", "elapsed_ms", "returned", "json_object", "decision", "usage"}
_USAGE_FIELDS = {"prompt_tokens", "completion_tokens", "total_tokens"}
_MISSING_JOURNAL = "Invalid or incompatible experiment journal."


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    source: str
    label: str
    accepted: frozenset[tuple[str, str]]
    trigger_labels: frozenset[str]
    required_targets: frozenset[str]
    allowed_targets: frozenset[str]
    prompt: str = field(repr=False)
    payload: str = field(repr=False)

    @property
    def candidate_type(self) -> str:
        return GENERAL_CONVERSATION if self.source == "p2" else CONVERSATION_CONTINUATION


@dataclass(frozen=True, slots=True)
class Attempt:
    position: int
    case_id: str
    arm: str
    repetition: int


def load_panel() -> tuple[Case, ...]:
    """Resolve the frozen references and use the production input key order."""
    panel = json.loads(PANEL.read_text(encoding="utf-8"))
    if panel.get("version") != 1 or len(panel["cases"]) != 12:
        raise ValueError("Invalid classification panel.")
    corpora = {
        source: {
            case["id"]: case
            for case in json.loads((PANEL.parent / filename).read_text(encoding="utf-8"))
        }
        for source, filename in _SOURCES.items()
    }
    cases = []
    for entry in panel["cases"]:
        source = entry["source"]
        sample = corpora[source][entry["id"]]
        ordinary = source == "p2"
        label = _LABELS[sample["label"]] if ordinary else sample["expectation"]
        context = sample["context"]
        triggers = frozenset(row["message_id"] for row in context["trigger_messages"])
        targets = entry.get("targets", {})
        required = frozenset(targets.get("required", ()))
        allowed = frozenset(targets.get("allowed", ()))
        mandatory_keys = _CONTEXT_KEYS[:3] if ordinary else _CONTEXT_KEYS
        if (
            context.keys() != set(mandatory_keys)
            or context["candidate_type"] != (GENERAL_CONVERSATION if ordinary else CONVERSATION_CONTINUATION)
            or not triggers or not required <= allowed <= triggers
            or bool(allowed) != (label == "engage")
        ):
            raise ValueError("Invalid classification panel context or targets.")
        payload = _json_bytes({key: context[key] for key in mandatory_keys})
        if len(payload) > MAX_CONTEXT_BYTES:
            raise ValueError("Experiment context exceeds the production limit.")
        cases.append(Case(
            id=sample["id"], source=source, label=label,
            accepted=frozenset((item["action"], item["reason"]) for item in sample.get("accepted", ())),
            trigger_labels=triggers, required_targets=required, allowed_targets=allowed,
            prompt=CONVERSATION_DECISION_PROMPT if ordinary else CONTINUATION_DECISION_PROMPT,
            payload=payload.decode("utf-8"),
        ))
    if (
        len({case.id for case in cases}) != 12
        or Counter(case.source for case in cases) != {"p2": 8, "p4": 4}
        or Counter(case.label for case in cases) != {"engage": 5, "silent": 6, "ambiguous": 1}
    ):
        raise ValueError("Invalid classification panel composition.")
    return tuple(cases)


def schedule(cases: tuple[Case, ...]) -> tuple[Attempt, ...]:
    """Counterbalance first-arm position within every case."""
    attempts = []
    indexed = tuple(enumerate(cases))
    for repetition, ordered in ((1, indexed), (2, reversed(indexed))):
        for index, case in ordered:
            for arm in "AB" if (index + repetition) % 2 else "BA":
                attempts.append(Attempt(len(attempts) + 1, case.id, arm, repetition))
    return tuple(attempts)


def _digest(value: str | bytes) -> str:
    return sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def _plan(cases: tuple[Case, ...]) -> dict:
    return {
        "version": 1, "model": MODEL, "endpoint": BASE_URL,
        "timeout_seconds": TIMEOUT_SECONDS, "pause_seconds": PAUSE_SECONDS, "max_retries": 0,
        "max_calls": MAX_CALLS, "request_options": {"A": {}, "B": {"reasoning_effort": "low"}},
        "thresholds": dict(THRESHOLDS),
        "cases": [
            {
                "id": case.id, "source": case.source, "label": case.label, "accepted": sorted(case.accepted),
                "trigger_labels": sorted(case.trigger_labels), "required_targets": sorted(case.required_targets),
                "allowed_targets": sorted(case.allowed_targets), "prompt_sha256": _digest(case.prompt),
                "context_sha256": _digest(case.payload), "context_bytes": len(case.payload.encode("utf-8")),
            }
            for case in cases
        ],
        "attempts": [asdict(attempt) for attempt in schedule(cases)],
    }


def _plan_id(cases: tuple[Case, ...]) -> str:
    return _digest(json.dumps(_plan(cases), sort_keys=True))


def preview(cases: tuple[Case, ...] | None = None) -> dict:
    cases = load_panel() if cases is None else cases
    return {
        "mode": "preview", "plan_sha256": _plan_id(cases), "openai_sdk": version("openai"),
        **_plan(cases),
    }


def _result(status: str, reason: str, *, returned: bool = False, json_object: bool = False,
            decision: dict | None = None, usage: dict | None = None) -> dict:
    return {
        "status": status, "reason": reason, "elapsed_ms": None, "returned": returned,
        "json_object": json_object, "decision": decision, "usage": usage,
    }


def evaluate_response(case: Case, response: LLMResponse) -> dict:
    """Keep only bounded, validated classification fields from a returned response."""
    content = response.content
    value = None
    oversized = isinstance(content, str) and (
        len(content) > MAX_OUTPUT_BYTES or len(content.encode("utf-8", "surrogatepass")) > MAX_OUTPUT_BYTES
    )
    if isinstance(content, str) and not oversized:
        try:
            value = json.loads(content, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            pass
    is_object = isinstance(value, dict)
    usage = asdict(response.usage) if response.usage is not None else None
    try:
        decision = validate_conversation_decision(
            response, trigger_labels=case.trigger_labels, candidate_type=case.candidate_type,
        )
    except (ValueError, RecursionError):
        targets = value.get("target_message_ids") if is_object else None
        if isinstance(targets, list) and any(type(target) is str and target not in case.trigger_labels for target in targets):
            reason = "out_of_trigger"
        elif response.finish_reason == "length":
            reason = "truncated"
        elif oversized:
            reason = "oversized"
        else:
            reason = "invalid_contract" if is_object else "invalid_json"
        return _result("invalid_output", reason, returned=True, json_object=is_object, usage=usage)
    return _result(
        "valid", "decided", returned=True, json_object=True, usage=usage,
        decision={
            "action": decision.action.value, "reason": decision.reason.value,
            "target_message_ids": list(decision.target_message_ids),
        },
    )


async def _request(case: Case, arm: str, sdk: AsyncOpenAI, clock: Callable[[], float]) -> dict:
    messages = [{"role": "system", "content": case.prompt}, {"role": "user", "content": case.payload}]
    kwargs = {"reasoning_effort": "low"} if arm == "B" else {}
    started = clock()
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS) as deadline:
            raw = await sdk.chat.completions.create(model=MODEL, messages=messages, **kwargs)
            response = _parse_response(raw, structured_output=True)
            if deadline.expired() or clock() - started >= TIMEOUT_SECONDS:
                raise TimeoutError
    except (TimeoutError, APITimeoutError):
        result = _result("timeout", "timeout")
    except LLMResponseError:
        result = _result("invalid_output", "invalid_response", returned=True)
    except (json.JSONDecodeError, UnicodeDecodeError):
        result = _result("invalid_output", "invalid_response")
    except APIStatusError as error:
        reason = "model_error"
        if error.status_code in {400, 401, 403, 404, 422}:
            reason = "request_rejected"
        elif error.status_code == 429:
            reason = "rate_limited"
        result = _result("model_error", reason)
    except Exception:
        result = _result("model_error", "model_error")
    else:
        result = evaluate_response(case, response)
    result["elapsed_ms"] = (clock() - started) * 1000
    return result


def _check_budget(max_calls: int) -> None:
    if type(max_calls) is not int or not 1 <= max_calls <= MAX_CALLS:
        raise ValueError(f"Call budget must be an integer from 1 to {MAX_CALLS}.")


def _write_event(stream: TextIO, event: dict) -> None:
    stream.write(json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


async def run(
    cases: tuple[Case, ...], sdk: AsyncOpenAI, journal: Path, *, max_calls: int,
    pause: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], float] = monotonic,
) -> dict:
    """Execute a fresh ledger only. A persisted start always consumes its slot."""
    _check_budget(max_calls)
    attempts = schedule(cases)
    if len(attempts) != MAX_CALLS:
        raise ValueError("The execution plan must contain 48 positions.")
    by_id = {case.id: case for case in cases}
    stop = "completed" if max_calls == MAX_CALLS else "budget_exhausted"
    fd = os.open(journal, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        _write_event(stream, {
            "type": "plan", "plan_sha256": _plan_id(cases), "max_calls": max_calls, "openai_sdk": version("openai"),
        })
        try:
            for attempt in attempts[:max_calls]:
                _write_event(stream, {"type": "started", "position": attempt.position})
                result = await _request(by_id[attempt.case_id], attempt.arm, sdk, clock)
                _write_event(stream, {"type": "result", "position": attempt.position, **result})
                if result["reason"] in {"request_rejected", "rate_limited"}:
                    stop = result["reason"]
                    break
                if attempt.position < max_calls:
                    await pause(PAUSE_SECONDS)
        except (asyncio.CancelledError, KeyboardInterrupt):
            _write_event(stream, {"type": "stopped", "reason": "interrupted"})
            raise
        _write_event(stream, {"type": "stopped", "reason": stop})
    return score(cases, journal)


def _validated_result(event: dict, case: Case) -> dict:
    if event.keys() != _RESULT_FIELDS | {"type", "position"}:
        raise ValueError(_MISSING_JOURNAL)
    values = {key: event[key] for key in _RESULT_FIELDS}
    status, reason, elapsed = values["status"], values["reason"], values["elapsed_ms"]
    if (
        type(status) is not str or type(reason) is not str or reason not in _RESULT_REASONS.get(status, ())
        or type(elapsed) not in (float, int) or not isfinite(elapsed) or elapsed < 0
        or type(values["returned"]) is not bool or type(values["json_object"]) is not bool
        or (values["json_object"] and not values["returned"])
        or (status in {"timeout", "model_error"} and values["returned"])
    ):
        raise ValueError(_MISSING_JOURNAL)
    usage, decision = values["usage"], values["decision"]
    if usage is not None and (
        not values["returned"] or not isinstance(usage, dict) or usage.keys() != _USAGE_FIELDS
        or any(type(value) is not int or value < 0 for value in usage.values())
    ):
        raise ValueError(_MISSING_JOURNAL)
    if status == "valid":
        if not values["json_object"] or not isinstance(decision, dict):
            raise ValueError(_MISSING_JOURNAL)
        try:
            validate_conversation_decision(
                LLMResponse(json.dumps(decision), (), "stop", None),
                trigger_labels=case.trigger_labels, candidate_type=case.candidate_type,
            )
        except (ValueError, RecursionError):
            raise ValueError(_MISSING_JOURNAL) from None
    elif decision is not None:
        raise ValueError(_MISSING_JOURNAL)
    return values


def _read_event(line: str) -> dict:
    try:
        event = json.loads(line, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise ValueError(_MISSING_JOURNAL) from None
    if not isinstance(event, dict):
        raise ValueError(_MISSING_JOURNAL)
    return event


def score(cases: tuple[Case, ...], journal: Path) -> dict:
    """Score the ordered journal and explicitly materialize every unexecuted position."""
    rows = [asdict(attempt) | _result("not_run", "not_started") for attempt in schedule(cases)]
    by_id = {case.id: case for case in cases}
    started = 0
    pending = False
    stop_reason = None
    with journal.open(encoding="utf-8") as stream:
        header = _read_event(next(stream, ""))
        if (
            header.keys() != {"type", "plan_sha256", "max_calls", "openai_sdk"}
            or header["type"] != "plan" or header["plan_sha256"] != _plan_id(cases)
            or not isinstance(header["openai_sdk"], str)
        ):
            raise ValueError(_MISSING_JOURNAL)
        max_calls = header["max_calls"]
        _check_budget(max_calls)
        for line in stream:
            if stop_reason is not None:
                raise ValueError(_MISSING_JOURNAL)
            if not line.endswith("\n"):
                stop_reason = "truncated_journal"
                break
            event = _read_event(line)
            kind = event.get("type")
            position = event.get("position")
            if kind == "started":
                if (
                    event.keys() != {"type", "position"} or pending or started >= max_calls
                    or type(position) is not int or position != started + 1
                ):
                    raise ValueError(_MISSING_JOURNAL)
                started += 1
                pending = True
                rows[started - 1].update(_result("interrupted", "interrupted"))
            elif kind == "result":
                if not pending or type(position) is not int or position != started:
                    raise ValueError(_MISSING_JOURNAL)
                row = rows[started - 1]
                row.update(_validated_result(event, by_id[row["case_id"]]))
                pending = False
            elif kind == "stopped":
                reason = event.get("reason")
                if (
                    event.keys() != {"type", "reason"} or type(reason) is not str or reason not in _STOP_REASONS
                    or (pending and reason != "interrupted")
                    or (reason == "completed" and started != MAX_CALLS)
                    or (reason == "budget_exhausted" and not started == max_calls < MAX_CALLS)
                ):
                    raise ValueError(_MISSING_JOURNAL)
                stop_reason = reason
            else:
                raise ValueError(_MISSING_JOURNAL)
    return {
        "plan_sha256": header["plan_sha256"], "openai_sdk": header["openai_sdk"], "max_calls": max_calls,
        **_summarize(cases, rows, stop_reason or "journal_incomplete"),
    }


def _score_rate(count: int, denominator: int) -> dict:
    return {"count": count, "denominator": denominator, "rate": count / denominator if denominator else None}


def _latency_stats(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "mean": None, "p50": None, "p90": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "mean": fmean(ordered),
        "p50": median(ordered),
        "p90": ordered[ceil(len(ordered) * 0.9) - 1],
        "max": ordered[-1],
    }


def _wait_stats(rows: list[dict]) -> dict:
    return _latency_stats([row["elapsed_ms"] for row in rows if row["elapsed_ms"] is not None])


def _target_matches(case: Case, decision: dict) -> bool:
    targets = frozenset(decision["target_message_ids"])
    return bool(targets) and case.required_targets <= targets <= case.allowed_targets


def _arm_metrics(cases: dict[str, Case], rows: list[dict]) -> dict:
    statuses = Counter(row["status"] for row in rows)
    attempted = [row for row in rows if row["status"] != "not_run"]
    returned = [row for row in attempted if row["returned"]]
    valid = [row for row in returned if row["status"] == "valid"]
    labels = Counter(cases[row["case_id"]].label for row in rows)
    valid_labels = Counter(cases[row["case_id"]].label for row in valid)
    strict_correct = correct_action_target = false_interruptions = missed_participation = 0
    positive_respond = p2_valid = p2_accepted = 0
    ambiguous = Counter()
    ambiguous_labels = Counter()
    for row in valid:
        case = cases[row["case_id"]]
        decision = row["decision"]
        action = decision["action"]
        if case.source == "p2":
            p2_valid += 1
            accepted = (action, decision["reason"]) in case.accepted
            p2_accepted += int(accepted)
        if case.label == "engage":
            strict_correct += int(action == "respond")
            positive_respond += int(action == "respond")
            missed_participation += int(action == "silent")
            if action == "respond":
                correct_action_target += int(_target_matches(case, decision))
        elif case.label == "silent":
            strict_correct += int(action == "silent")
            false_interruptions += int(action == "respond")
        else:
            ambiguous[action] += 1
            if case.source == "p2":
                match = (action, decision["reason"]) in case.accepted
                ambiguous_labels["accepted" if match else "other_reason"] += 1

    usage = [row["usage"] for row in attempted if row["usage"] is not None]
    usage_fields = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        counts = [item[name] for item in usage]
        usage_fields[name] = {
            "reported_total": sum(counts) if counts else None,
            **_latency_stats(counts),
        }
    strict_count = labels["engage"] + labels["silent"]
    strict_valid_count = valid_labels["engage"] + valid_labels["silent"]
    return {
        "attempted": len(attempted),
        "not_run": statuses["not_run"],
        "statuses": dict(sorted(statuses.items())),
        "outcome_reasons": dict(sorted(Counter(row["reason"] for row in attempted if row["reason"]).items())),
        "wait_ms": _wait_stats(attempted),
        "returned_ms": _wait_stats(returned),
        "valid_ms": _wait_stats(valid),
        "valid_decisions": len(valid),
        "strict_correct": strict_correct,
        "correct_action_target": correct_action_target,
        "false_interruptions": false_interruptions,
        "out_of_trigger": sum(row["reason"] == "out_of_trigger" for row in attempted),
        "timeouts": statuses["timeout"],
        "timeout_rate": _score_rate(statuses["timeout"], len(attempted)),
        "json_object_rate": _score_rate(sum(row["json_object"] for row in returned), len(returned)),
        "valid_protocol_rate": _score_rate(len(valid), len(returned)),
        "valid_decision_rate": _score_rate(len(valid), len(attempted)),
        "strict_action_rate": _score_rate(strict_correct, strict_count),
        "valid_strict_action_rate": _score_rate(strict_correct, strict_valid_count),
        "p2_accepted_action_reason_rate": _score_rate(p2_accepted, p2_valid),
        "false_interruption_rate": _score_rate(false_interruptions, valid_labels["silent"]),
        "false_interruption_rate_all": _score_rate(false_interruptions, labels["silent"]),
        "missed_participation_rate": _score_rate(missed_participation, valid_labels["engage"]),
        "correct_action_target_rate": _score_rate(correct_action_target, labels["engage"]),
        "semantic_target_rate": _score_rate(correct_action_target, positive_respond),
        "ambiguous": {
            "planned": labels["ambiguous"],
            "valid_actions": dict(sorted(ambiguous.items())),
            "p2_action_reason": dict(sorted(ambiguous_labels.items())),
        },
        "token_usage": {"coverage": _score_rate(len(usage), len(attempted)), **usage_fields},
    }


def _paired_metrics(rows: list[dict]) -> dict:
    pairs: dict[tuple[str, int], dict[str, dict]] = defaultdict(dict)
    for row in rows:
        if row["status"] != "not_run" and row["elapsed_ms"] is not None:
            pairs[row["case_id"], row["repetition"]][row["arm"]] = row

    deltas: dict[str, list[float]] = defaultdict(list)
    both_valid: list[float] = []
    for (case_id, _), pair in pairs.items():
        if "A" in pair and "B" in pair:
            a, b = pair["A"], pair["B"]
            delta = b["elapsed_ms"] - a["elapsed_ms"]
            deltas[case_id].append(delta)
            if a["status"] == b["status"] == "valid":
                both_valid.append(delta)

    sample_deltas = {case_id: fmean(values) for case_id, values in deltas.items()}
    return {
        "pairs": sum(map(len, deltas.values())),
        "sample_deltas_ms": sample_deltas,
        "sample_mean_delta_ms": _latency_stats(list(sample_deltas.values())),
        "improved_samples": sum(value < 0 and not isclose(value, 0, abs_tol=1e-9)
                                for value in sample_deltas.values()),
        "both_valid_pairs": len(both_valid),
        "both_valid_delta_ms": _latency_stats(both_valid),
    }


def _summarize(cases: tuple[Case, ...], rows: list[dict], stop_reason: str | None) -> dict:
    cases_by_id = {case.id: case for case in cases}
    arms = {}
    for arm in ("A", "B"):
        arm_rows = [row for row in rows if row["arm"] == arm]
        metrics = _arm_metrics(cases_by_id, arm_rows)
        metrics["by_source"] = {
            source: _arm_metrics(cases_by_id, [
                row for row in arm_rows if cases_by_id[row["case_id"]].source == source
            ])
            for source in ("p2", "p4")
        }
        arms[arm] = metrics

    paired = _paired_metrics(rows)
    a, b = arms["A"], arms["B"]
    a_wait, b_wait = a["wait_ms"]["mean"], b["wait_ms"]["mean"]
    wait_reduction = (a_wait - b_wait) / a_wait if a_wait and b_wait is not None else None
    complete = (
        stop_reason == "completed" and len(rows) == 48 and paired["pairs"] == 24
        and a["attempted"] == b["attempted"] == 24
        and all(row["status"] not in ("not_run", "interrupted") for row in rows)
    )
    thresholds = THRESHOLDS
    quality_metrics = ("valid_decisions", "strict_correct", "correct_action_target")
    safety_pass = (
        b["false_interruptions"] <= thresholds["max_false_interruptions"]
        and b["out_of_trigger"] <= thresholds["max_out_of_trigger"]
    )
    failed = (
        not safety_pass or b["valid_decisions"] < thresholds["min_valid"]
        or any(a[name] - b[name] >= thresholds["failure_delta"] for name in quality_metrics)
        or b["timeouts"] - a["timeouts"] >= thresholds["failure_delta"]
    )
    reduction_met = wait_reduction is not None and (
        wait_reduction >= thresholds["min_wait_reduction"]
        or isclose(wait_reduction, thresholds["min_wait_reduction"], abs_tol=1e-12, rel_tol=0)
    )
    passed = (
        safety_pass and all(b[name] >= a[name] for name in quality_metrics)
        and b["timeouts"] <= a["timeouts"]
        and reduction_met
        and paired["improved_samples"] >= thresholds["min_improved_samples"]
    )
    if not complete:
        verdict = "invalid"
    elif failed:
        verdict = "fail"
    elif passed:
        verdict = "pass"
    else:
        verdict = "expand"
    return {
        "verdict": verdict,
        "complete": complete,
        "stop_reason": stop_reason,
        "arms": arms,
        "paired": paired,
        "wait_reduction": wait_reduction,
        "attempts": rows,
    }


def _make_sdk() -> AsyncOpenAI:
    config = AgentConfig.from_env(env_file=ROOT / ".env", prefer_file_model=True)
    if not config.enabled or config.model != MODEL or config.base_url.rstrip("/") != BASE_URL:
        raise ValueError("Model configuration does not match the frozen experiment.")
    return AsyncOpenAI(
        api_key=config.api_key, base_url=BASE_URL, timeout=TIMEOUT_SECONDS, max_retries=0,
        http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        default_headers={"Authorization": f"Bearer {config.api_key}"},
    )


async def _run_cli(cases: tuple[Case, ...], journal: Path, max_calls: int) -> dict:
    loggers = [logging.getLogger(name) for name in _sdk_traffic_loggers]
    new_filters = [logger for logger in loggers if _allow_sdk_log not in logger.filters]
    for logger in new_filters:
        logger.addFilter(_allow_sdk_log)
    token = _sdk_request_active.set(True)
    try:
        async with _make_sdk() as sdk:
            return await run(cases, sdk, journal, max_calls=max_calls)
    finally:
        _sdk_request_active.reset(token)
        for logger in new_filters:
            logger.removeFilter(_allow_sdk_log)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode")
    modes.add_parser("preview", help="show the frozen plan offline (default)")
    scorer = modes.add_parser("score", help="score a local journal offline")
    scorer.add_argument("journal", type=Path)
    live = modes.add_parser("run", help="run only after explicit authorization for paid calls")
    live.add_argument("--authorize-paid-calls", action="store_true", required=True)
    live.add_argument("--max-calls", type=int, required=True)
    live.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.mode == "run":
            _check_budget(args.max_calls)
            if args.journal.exists():
                raise ValueError("Journal already exists. Use score to inspect it.")
        cases = load_panel()
        if args.mode == "run":
            report = asyncio.run(_run_cli(cases, args.journal, args.max_calls))
        elif args.mode == "score":
            report = score(cases, args.journal)
        else:
            report = preview(cases)
    except KeyboardInterrupt:
        print("Experiment interrupted. Use offline score to inspect recorded attempts.")
        return 130
    except (OSError, ValueError, KeyError, TypeError, OverflowError, LLMConfigurationError, OpenAIError):
        parser.error("Could not read the plan or journal, or the run configuration is invalid.")
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
