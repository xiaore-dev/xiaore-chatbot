"""Analyze explicitly supplied, redacted social participation logs offline."""

import argparse
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime
from math import ceil, isfinite
from pathlib import Path
from statistics import median
from typing import BinaryIO

from .freshness_shadow import valid_freshness_record
from .social_telemetry import MODES, PATHS, PHASES, REASONS, STAGE_OUTCOMES, TIMINGS, VERSION


_MAX_LINE_BYTES = 64 * 1024
_MAX_RECORDS = 100_000
_MAX_EPOCH = 253402300799
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LINE = re.compile(
    r"^(?:\d\d-\d\d \d\d:\d\d:\d\d \[[A-Z]+\] "
    r"(?:plugins\.social|chatbot\.social_telemetry) \| )?social_participation(?: (?P<payload>.*))?$"
)
_HEX = re.compile(r"[0-9a-f]+", flags=re.ASCII)
_POLICY_LINE = re.compile(
    r"^(?:\d\d-\d\d \d\d:\d\d:\d\d \[[A-Z]+\] plugins\.social \| )?"
    r"(?P<kind>social_timing|social_soft_budget) (?P<fields>.*)$"
)
_FRESHNESS_LINE = re.compile(
    r"^(?:\d\d-\d\d \d\d:\d\d:\d\d \[[A-Z]+\] plugins\.social \| )?"
    r"social_freshness (?P<payload>\{.*\})$"
)
_POLICY_COMMON = {"session", "ts", "mode", "chat_ref", "candidate_id", "profile", "activity_level", "adaptive"}
_TIMING_FIELDS = {
    "batch_id", "status", "outcome_reason", "timing_reason", "min_messages", "quiet_seconds",
    "max_wait_seconds", "cooldown_seconds",
}
_BUDGET_FIELDS = {
    "path", "stage", "policy_reason", "group_limit", "global_limit", "group_used", "global_used",
    "cooldown_seconds", "reason",
}
_POLICY_REASONS = frozenset({
    "fixed", "direct_address", "hard_gate", "no_activity", "cold_start", "no_recent_messages",
    "sample_capacity", "policy_error", "below_medium_threshold", "medium_threshold", "high_threshold", "hysteresis",
})
_RESOURCE_BLOCKS = frozenset({"group_rate_limited", "global_rate_limited", "cooldown"})
_IDENTIFIERS = {
    "session": 32, "flow_id": 32, "candidate_id": 32, "decision_id": 32, "conversation_id": 32, "chat_ref": 16,
}
_REQUIRED = {"version", "session", "seq", "ts", "path", "mode", "stage", "outcome", "reason"}
_ALLOWED = _REQUIRED | _IDENTIFIERS.keys() | {"count", "since_ts", "timings_ms", "phase"}


def _is_number(value: object, maximum: int) -> bool:
    return type(value) in (int, float) and 0 <= value <= maximum and isfinite(value)


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields")
    return result


def _parse(payload: str) -> dict:
    record = json.loads(payload, object_pairs_hook=_pairs)
    if not isinstance(record, dict) or not _REQUIRED <= record.keys() <= _ALLOWED:
        raise ValueError("Unexpected fields")
    if (
        type(record["version"]) is not int or record["version"] != VERSION
        or type(record["seq"]) is not int or not 1 <= record["seq"] < 2**63
        or not _is_number(record["ts"], _MAX_EPOCH)
    ):
        raise ValueError("Invalid version, sequence, or timestamp")
    stage = record["stage"]
    if (
        record["path"] not in PATHS or record["mode"] not in MODES
        or record["outcome"] not in STAGE_OUTCOMES.get(stage, ())
        or record["reason"] not in REASONS
    ):
        raise ValueError("Unknown event label")
    if (
        (record["path"] == "group" and stage not in {"runtime", "inbound"})
        or (record["path"] != "group" and stage == "inbound")
        or (record["mode"] != "active" and stage in {"action_gate", "generation", "delivery_guard", "delivery", "window"})
        or (record["mode"] == "off" and stage in {"classification", "classification_result"})
    ):
        raise ValueError("Event does not belong to this path or mode")
    for key, size in _IDENTIFIERS.items():
        if key in record:
            value = record[key]
            if type(value) is not str or len(value) != size or not _HEX.fullmatch(value):
                raise ValueError("Invalid redacted identifier")
    if stage == "context" and record.get("phase") not in PHASES:
        raise ValueError("Missing context phase")
    if "phase" in record and record["phase"] not in PHASES:
        raise ValueError("Unknown phase")
    if ("count" in record) != ("since_ts" in record):
        raise ValueError("Incomplete aggregate window")
    if "count" in record and (
        type(record["count"]) is not int or not 1 <= record["count"] < 2**63
        or not _is_number(record["since_ts"], _MAX_EPOCH) or record["since_ts"] > record["ts"]
        or stage not in {"inbound", "local_gate", "batch"}
    ):
        raise ValueError("Invalid aggregate")
    timings = record.get("timings_ms", {})
    if (
        not isinstance(timings, dict) or timings.keys() - TIMINGS
        or any(not _is_number(value, 86_400_000) for value in timings.values())
    ):
        raise ValueError("Invalid duration")
    return record


def _parse_policy(kind: str, fields: str) -> dict | None:
    row = _pairs([tuple(token.split("=", 1)) for token in fields.split()])
    # Older auxiliary logs have no session namespace. Never guess their linkage.
    if "session" not in row or row["session"] == "none":
        return None
    timing = kind == "social_timing"
    if row.keys() != _POLICY_COMMON | (_TIMING_FIELDS if timing else _BUDGET_FIELDS):
        raise ValueError("Unexpected policy fields")
    ids = {"session": 32, "chat_ref": 16, "candidate_id": 32}
    if timing:
        ids["batch_id"] = 32
    for name, size in ids.items():
        value = row[name]
        if name == "candidate_id" and value == "none" and timing:
            continue
        if len(value) != size or not _HEX.fullmatch(value):
            raise ValueError("Invalid redacted policy identifier")
    row["ts"] = float(row["ts"])
    if (
        not _is_number(row["ts"], _MAX_EPOCH) or row["mode"] not in MODES
        or row["profile"] not in {"none", "conservative", "balanced", "social"}
        or row["activity_level"] not in {"none", "low", "medium", "high"} or row["adaptive"] not in {"True", "False"}
    ):
        raise ValueError("Invalid policy metadata")
    row["adaptive"] = row["adaptive"] == "True"
    if timing:
        if (
            row["status"] not in {"created", "candidate", "discarded", "cancelled"}
            or row["outcome_reason"] not in REASONS or row["timing_reason"] not in _POLICY_REASONS
            or (row["status"] == "candidate") != (row["candidate_id"] != "none")
        ):
            raise ValueError("Invalid timing event")
        row["path"] = "general_conversation"
        row["min_messages"] = int(row["min_messages"])
        if not 1 <= row["min_messages"] <= 64:
            raise ValueError("Invalid minimum message count")
        numeric = {"quiet_seconds": 60, "max_wait_seconds": 60, "cooldown_seconds": 3600}
    else:
        if (
            row["path"] not in {"general_conversation", "conversation_continuation"}
            or row["mode"] == "off" or row["stage"] not in {"classification", "before_generation", "before_send"}
            or (row["stage"] != "classification" and row["mode"] != "active")
            or row["policy_reason"] not in _POLICY_REASONS
            or row["reason"] not in _RESOURCE_BLOCKS | {f"soft_{r}" for r in _RESOURCE_BLOCKS} | {
                "accepted", "capacity_exceeded", "duplicate",
            }
            or (row["reason"].startswith("soft_") and not row["adaptive"])
        ):
            raise ValueError("Invalid budget event")
        for key in ("group_limit", "global_limit", "group_used", "global_used"):
            row[key] = int(row[key])
            if not 0 <= row[key] <= 10_000:
                raise ValueError("Invalid budget count")
        numeric = {} if row["cooldown_seconds"] == "none" else {"cooldown_seconds": 3600}
    for name, maximum in numeric.items():
        row[name] = float(row[name])
        if not _is_number(row[name], maximum):
            raise ValueError("Invalid policy duration")
    row["kind"] = kind
    return row


def _records(stream: BinaryIO, quality: Counter[str], policy: list[dict] | None = None) -> Iterator[dict]:
    while raw := stream.readline(_MAX_LINE_BYTES + 1):
        if len(raw) > _MAX_LINE_BYTES:
            quality["oversized_lines"] += 1
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(_MAX_LINE_BYTES + 1)
            continue
        line = _ANSI.sub("", raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        match = _LINE.fullmatch(line)
        if match is None:
            if policy is not None and (freshness := _FRESHNESS_LINE.fullmatch(line)) is not None:
                try:
                    row = json.loads(freshness["payload"], object_pairs_hook=_pairs)
                    if not valid_freshness_record(row):
                        raise ValueError("Invalid freshness record")
                except (ValueError, TypeError, RecursionError):
                    quality["malformed_freshness_lines"] += 1
                else:
                    if len(policy) < _MAX_RECORDS:
                        policy.append(row | {"kind": "social_freshness", "path": "general_conversation"})
                    else:
                        quality["over_capacity_policy_records"] += 1
                continue
            if policy is not None and (aux := _POLICY_LINE.fullmatch(line)) is not None:
                try:
                    row = _parse_policy(aux["kind"], aux["fields"])
                except (ValueError, TypeError):
                    quality["malformed_policy_lines"] += 1
                else:
                    if row is None:
                        quality["legacy_unlinked_policy_lines"] += 1
                    elif len(policy) < _MAX_RECORDS:
                        policy.append(row)
                    else:
                        quality["over_capacity_policy_records"] += 1
                continue
            quality["ignored_non_p51_lines"] += 1
            continue
        try:
            record = _parse(match.group("payload") or "")
        except (ValueError, TypeError, RecursionError):
            quality["malformed_events"] += 1
            if not raw.endswith(b"\n"):
                quality["truncated_last_lines"] += 1
        else:
            yield record


def _read_files(paths: Iterable[Path], quality: Counter[str], policy: list[dict]) -> tuple[list[dict], list[dict]]:
    # Index bounded input before filtering. Missing sequence ranges are session evidence,
    # whereas absent phases inside the selection can also be timing/filter boundaries.
    sessions: dict[str, dict[int, dict | None]] = defaultdict(dict)
    total = 0
    max_sequence: dict[str, int] = {}
    for path in paths:
        with path.open("rb") as stream:
            for record in _records(stream, quality, policy):
                session_id, sequence = record["session"], record["seq"]
                session = sessions.get(session_id)
                if session is not None and sequence in session:
                    if session[sequence] == record:
                        quality["duplicate_lines"] += 1
                    else:
                        quality["conflicting_sequence_lines"] += 1
                        session[sequence] = None
                    continue
                if total >= _MAX_RECORDS:
                    quality["over_capacity_records"] += 1
                    continue
                if session and sequence < max_sequence[session_id]:
                    quality["out_of_order_records"] += 1
                max_sequence[session_id] = max(sequence, max_sequence.get(session_id, 0))
                sessions[session_id][sequence] = record
                total += 1

    records, coverage = [], []
    for session_id, session in sorted(sessions.items()):
        ordered = sorted(session.items())
        first, last = ordered[0][0], ordered[-1][0]
        gaps = last - first + 1 - len(ordered)
        quality["sequence_gaps_within_capture"] += gaps
        if first != 1:
            quality["sessions_with_missing_prefix"] += 1
        available = [record for _, record in ordered if record is not None]
        stopped = any(row["stage"] == "runtime" and row["outcome"] == "stopped" for row in available)
        coverage.append({
            "session": session_id, "first_sequence": first, "last_sequence": last,
            "missing_sequences_within_capture": gaps, "usable_events": len(available),
            "runtime_stop_observed": stopped,
        })
        records.extend(available)
    return records, coverage


def _within(record: dict, since: float | None, until: float | None, quality: Counter[str]) -> bool:
    start, end = record.get("since_ts", record["ts"]), record["ts"]
    if (since is not None and end < since) or (until is not None and start >= until):
        return False
    if (since is not None and start < since) or (until is not None and end >= until):
        quality["partially_overlapping_aggregates"] += 1
        return False
    return True


def _rate(numerator: int, denominator: int, *, unresolved: int = 0) -> dict:
    return {
        "numerator": numerator, "denominator": denominator,
        "unresolved": unresolved,
        "value": numerator / denominator if denominator and not unresolved else None,
    }


def _durations(values: list[float]) -> dict:
    values.sort()
    count = len(values)
    return {
        "sample_count": count,
        "median": median(values) if count else None,
        "p90": values[ceil(0.9 * count) - 1] if count else None,
        "p95": values[ceil(0.95 * count) - 1] if count else None,
        "max": values[-1] if count else None,
        "insufficient_samples": count < 20,
    }


_BUDGET_REASONS = frozenset({
    "group_rate_limited", "global_rate_limited", "capacity_exceeded", "budget_capacity",
    "pending_capacity", "evaluation_limit", "turn_limit",
})
_STALE_REASONS = frozenset({
    "revision_changed", "target_missing", "target_replaced", "context_unavailable", "context_stale",
    "window_changed", "window_unavailable", "stale_context", "window_evicted",
})
_FLOW_STAGES = frozenset({
    "candidate", "classification_gate", "classification", "classification_result", "action_gate",
    "generation", "context", "delivery_guard", "delivery", "final",
})
# These have at most one recorded outcome per flow. Classification admission can
# additionally emit a duplicate attempt rejection after the canonical flow ended.
_SINGLE_OUTCOME_STAGES = frozenset({"classification_result", "final"})
_ATTEMPT_STAGES = frozenset({"classification", "generation", "delivery"})


type _Scope = tuple[str, str, str]
type _FlowKey = tuple[_Scope, str]


def _scope(record: dict) -> _Scope:
    return record["session"], record["path"], record["mode"]


def _ids(record: dict) -> tuple[str, ...]:
    return tuple(record[key] for key in ("candidate_id", "flow_id", "decision_id") if key in record)


class _Aliases:
    def __init__(self, records: list[dict]) -> None:
        self.parents: dict[_FlowKey, _FlowKey] = {}
        for record in records:
            ids = _ids(record)
            if ids:
                scope = _scope(record)
                root = self.find((scope, ids[0]))
                for alias in ids[1:]:
                    self.parents[self.find((scope, alias))] = root
        self.candidates: dict[_FlowKey, set[str]] = defaultdict(set)
        self.groups: dict[_FlowKey, set[str]] = defaultdict(set)
        for record in records:
            if (flow := self.flow(record)) is None:
                continue
            if "candidate_id" in record:
                self.candidates[flow].add(record["candidate_id"])
            if "chat_ref" in record:
                self.groups[flow].add(record["chat_ref"])

    def find(self, key: _FlowKey) -> _FlowKey:
        parent = self.parents.get(key, key)
        while parent != key:
            # Iterative path compression also handles intentionally long alias chains.
            self.parents[key] = self.parents.get(parent, parent)
            key, parent = parent, self.parents[key]
        return key

    def flow(self, record: dict) -> _FlowKey | None:
        ids = _ids(record)
        return self.find((_scope(record), ids[0])) if ids else None

    def conflicted(self, flow: _FlowKey) -> bool:
        return len(self.candidates.get(flow, ())) > 1 or len(self.groups.get(flow, ())) > 1


def _once_key(stage: str, outcome: str) -> str | None:
    if stage in _SINGLE_OUTCOME_STAGES:
        return stage
    if stage not in _ATTEMPT_STAGES:
        return None
    return stage + (":started" if outcome in {"started", "attempted"} else ":result")


def _normalize(
    rows: list[dict], aliases: _Aliases, quality: Counter[str], missing: Counter[str],
) -> tuple[list[dict], list[set[tuple[str, str]]]]:
    by_flow: dict[_FlowKey, list[dict]] = defaultdict(list)
    normalized, traces = [], []
    window_lifecycle = set()
    for row in rows:
        stage, outcome = row["stage"], row["outcome"]
        if stage == "window" and outcome in {"opened", "closed"} and "conversation_id" in row:
            key = (_scope(row), outcome, row["conversation_id"])
            if key in window_lifecycle:
                quality["duplicate_flow_events"] += 1
                continue
            window_lifecycle.add(key)
        if flow := aliases.flow(row):
            by_flow[flow].append(row)
        elif stage in _FLOW_STAGES or (stage == "window" and outcome == "updated"):
            quality["unlinked_events"] += 1
            # A real attempt record is still an observed attempt. Without identity,
            # no final success/failure can be deduplicated reliably.
            if stage in {"final", "window"} or (stage == "delivery" and outcome != "attempted"):
                quality["unlinked_terminal_events"] += 1
            else:
                normalized.append(row)
        else:
            normalized.append(row)

    for flow, flow_rows in by_flow.items():
        if aliases.conflicted(flow):
            quality["conflicting_flow_identities"] += 1
            continue
        outcomes: dict[str, list[dict]] = defaultdict(list)
        path_rows = []
        for row in flow_rows:
            stage, outcome = row["stage"], row["outcome"]
            key = _once_key(stage, outcome)
            if key is not None:
                outcomes[key].append(row)
            elif stage == "candidate" or (stage == "window" and outcome == "updated"):
                outcomes[stage].append(row)
            else:
                path_rows.append(row)
        for observed in outcomes.values():
            if len({(row["outcome"], row["reason"]) for row in observed}) > 1:
                quality["conflicting_flow_outcomes"] += 1
            else:
                path_rows.append(observed[0])
                quality["duplicate_flow_events"] += len(observed) - 1
        trace = {
            (row["stage"], row["outcome"]) for row in path_rows
            if not (row["stage"] == "classification_gate" and row["reason"] == "duplicate")
        }
        trace.update((f"context:{row['phase']}", row["outcome"]) for row in path_rows if row["stage"] == "context")
        _audit(trace, quality, missing)
        normalized.extend(path_rows)
        traces.append(trace)
    return normalized, traces


def _audit(trace: set[tuple[str, str]], quality: Counter[str], missing: Counter[str]) -> None:
    checks = (
        (("classification", "started"), ("candidate", "created")),
        (("classification", "returned"), ("classification", "started")),
        (("classification_result", "respond"), ("classification", "started")),
        (("classification_result", "silent"), ("classification", "started")),
        (("generation", "started"), ("classification_result", "respond")),
        (("generation", "send"), ("generation", "started")),
        (("generation", "silent"), ("generation", "started")),
        (("delivery", "attempted"), ("generation", "send")),
        (("delivery", "confirmed"), ("delivery", "attempted")),
        (("window", "updated"), ("delivery", "confirmed")),
        (("final", "confirmed"), ("delivery", "confirmed")),
    )
    for later, prerequisite in checks:
        if later in trace and prerequisite not in trace:
            missing[f"{later[0]}.{later[1]}_without_{prerequisite[0]}.{prerequisite[1]}"] += 1
    if ("candidate", "created") in trace and not any(stage == "final" for stage, _ in trace):
        quality["candidates_without_observed_final"] += 1


def _conversion(
    traces: list[set[tuple[str, str]]], start: tuple[str, str], success: set[tuple[str, str]],
    resolved_no: set[tuple[str, str]],
    *, extra_unresolved: int = 0,
) -> dict:
    trials = yes = unresolved = 0
    for trace in traces:
        if start not in trace:
            continue
        trials += 1
        if trace & success:
            yes += 1
        elif not trace & resolved_no:
            unresolved += 1
    return _rate(yes, trials, unresolved=unresolved + extra_unresolved)


def _summarize(
    rows: list[dict], traces: list[set[tuple[str, str]]], path: str, mode: str,
) -> dict:
    funnel: dict[str, Counter[str]] = defaultdict(Counter)
    reasons: dict[str, Counter[str]] = defaultdict(Counter)
    outcome_reasons: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    durations: dict[str, list[float]] = defaultdict(list)
    decisions: Counter[str] = Counter()
    inbound: Counter[str] = Counter()
    stale: dict[str, Counter[str]] = defaultdict(Counter)
    freshness: dict[str, Counter[str]] = defaultdict(Counter)
    context_rejections: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        stage, outcome, reason = row["stage"], row["outcome"], row["reason"]
        delta = row.get("count", 1)
        funnel[stage][outcome] += delta
        outcome_reasons[stage, outcome][reason] += delta
        if outcome in {"rejected", "cancelled", "discarded"}:
            reasons[stage][reason] += delta
        if stage == "classification_result" and outcome in {"respond", "silent"}:
            decisions[reason] += 1
        if stage == "inbound" and outcome == "accepted":
            inbound[reason] += delta
        if stage == "context":
            phase = row["phase"]
            freshness[phase][outcome] += delta
            if outcome == "rejected":
                context_rejections[phase][reason] += delta
                if reason in _STALE_REASONS:
                    stale[phase][reason] += delta
        for name, value in row.get("timings_ms", {}).items():
            durations[name].append(value)

    candidate_count = funnel["candidate"]["created"]
    classification_calls = funnel["classification"]["started"]
    generation_calls = funnel["generation"]["started"]
    respond = funnel["classification_result"]["respond"]
    silent = funnel["classification_result"]["silent"]
    sends = funnel["delivery"]["attempted"]
    confirmed = funnel["delivery"]["confirmed"]
    classification_rate = _conversion(
        traces, ("candidate", "created"), {("classification", "started")},
        {("final", "local_only"), ("classification_gate", "rejected"), ("context:before_classification", "rejected")},
        extra_unresolved=max(0, candidate_count - sum(("candidate", "created") in trace for trace in traces)),
    )
    generation_rate = _conversion(
        traces, ("classification_result", "respond"), {("generation", "started")},
        {("action_gate", "rejected"), ("context:before_generation", "rejected")},
        extra_unresolved=max(0, respond - sum(("classification_result", "respond") in trace for trace in traces)),
    ) if mode == "active" else _rate(0, 0)
    confirmed_rate = _conversion(
        traces, ("delivery", "attempted"), {("delivery", "confirmed")},
        {("delivery", "failed"), ("delivery", "uncertain")},
        extra_unresolved=max(0, sends - sum(("delivery", "attempted") in trace for trace in traces)),
    )
    window_updates = funnel["window"]["updated"]
    continuation_rate = _conversion(
        traces, ("candidate", "created"), {("delivery", "confirmed")},
        {("final", "rejected"), ("final", "silent"), ("final", "failed"), ("final", "uncertain"), ("final", "cancelled")},
        extra_unresolved=max(0, candidate_count - sum(("candidate", "created") in trace for trace in traces)),
    ) if path == "conversation_continuation" else _rate(0, 0)
    return {
        "funnel": {stage: dict(values) for stage, values in funnel.items() if values},
        "inbound_accepted_by_reason": dict(inbound),
        "rejection_reasons": {stage: dict(values) for stage, values in reasons.items()},
        "outcome_reasons": {
            stage: {outcome: dict(outcome_reasons[stage, outcome]) for outcome in outcomes}
            for stage, outcomes in funnel.items() if outcomes
        },
        "classification": {"attempts": classification_calls, "respond": respond, "silent": silent, "reasons": dict(decisions)},
        "generation": {"attempts": generation_calls, "send": funnel["generation"]["send"], "silent": funnel["generation"]["silent"]},
        "delivery": {
            "attempts": sends, "confirmed": confirmed, "failed": funnel["delivery"]["failed"],
            "uncertain": funnel["delivery"]["uncertain"],
        },
        "continuation": {
            "evaluations": candidate_count if path == "conversation_continuation" else 0,
            "confirmed_replies": confirmed if path == "conversation_continuation" else 0,
            "window_updates": window_updates, "window_outcomes": dict(funnel["window"]),
            "window_close_reasons": dict(Counter(
                row["reason"] for row in rows if row["stage"] == "window" and row["outcome"] == "closed"
            )),
        },
        "context_rejection_reasons_by_phase": {phase: dict(values) for phase, values in context_rejections.items()},
        "stale_reasons_by_phase": {phase: dict(values) for phase, values in stale.items()},
        "timings_ms": {name: _durations(durations[name]) for name in sorted(TIMINGS)},
        "rates": {
            "classification_call_rate": classification_rate,
            "valid_respond_rate": _rate(respond, respond + silent),
            "active_respond_to_generation_rate": generation_rate,
            "confirmed_delivery_rate": confirmed_rate,
            "model_calls_per_confirmed_reply": _rate(classification_calls + generation_calls, confirmed),
            "continuation_evaluation_to_confirmed_rate": continuation_rate,
            "snapshot_invalidation_rate_by_phase": {
                phase: _rate(sum(stale[phase].values()), checks["accepted"] + checks["rejected"])
                for phase, checks in freshness.items()
            },
            "budget_rejection_rate_by_gate": {
                gate: _rate(
                    sum(outcome_reasons[stage, terminal][reason] for reason in _BUDGET_REASONS),
                    sum(funnel[stage][outcome] for outcome in outcomes),
                )
                for gate, stage, terminal, outcomes in (
                    ("local_gate", "local_gate", "rejected", ("accepted", "rejected")),
                    ("batch", "batch", "discarded", ("closed", "discarded")),
                    ("classification_gate", "classification_gate", "rejected", ("accepted", "rejected")),
                    ("action_gate", "action_gate", "rejected", ("accepted", "rejected")),
                    ("delivery_guard", "delivery_guard", "rejected", ("accepted", "rejected")),
                )
                if any(funnel[stage][outcome] for outcome in outcomes)
            },
        },
    }


def _policy_summary(policy: list[dict], rows: Iterable[dict], aliases: _Aliases, quality: Counter[str]) -> dict:
    flows: dict[_FlowKey, list[dict]] = defaultdict(list)
    for row in rows:
        flow = aliases.flow(row)
        if flow is not None and not aliases.conflicted(flow):
            flows[flow].append(row)
    batches: dict[tuple[_Scope, str], dict[str, dict]] = defaultdict(dict)
    checks = []
    seen = set()
    rejections = Counter()
    for row in policy:
        fingerprint = tuple(sorted(row.items()))
        if fingerprint in seen:
            quality["duplicate_policy_lines"] += 1
            continue
        seen.add(fingerprint)
        if row["kind"] == "social_timing":
            slots = batches[_scope(row), row["batch_id"]]
            slot = "start" if row["status"] == "created" else "end"
            if slot in slots:
                quality["conflicting_policy_batches"] += 1
                slots["conflict"] = {}
            slots[slot] = row
            continue
        checks.append(row)
        reason = row["reason"]
        if reason in _RESOURCE_BLOCKS or reason.startswith("soft_"):
            rejections[row["mode"], row["path"], row["stage"], reason] += 1

    summaries: dict[_FlowKey, dict] = {}

    def observed(row: dict) -> dict | None:
        if row["candidate_id"] == "none":
            return None
        flow = aliases.flow(row)
        if flow is None or flow not in flows or aliases.groups.get(flow, {row["chat_ref"]}) != {row["chat_ref"]}:
            quality["unlinked_policy_candidates"] += 1
            return None
        if flow in summaries:
            return summaries[flow]
        evidence = flows[flow]
        labels = {(r["stage"], r["outcome"], r["reason"], r.get("phase", "")) for r in evidence}
        summaries[flow] = {
            "decision_ids": sorted({r["decision_id"] for r in evidence if "decision_id" in r}),
            "conversation_ids": sorted({r["conversation_id"] for r in evidence if "conversation_id" in r}),
            "events": [
                {"stage": stage, "outcome": outcome, "reason": reason} | ({"phase": phase} if phase else {})
                for stage, outcome, reason, phase in sorted(labels)
            ],
        }
        return summaries[flow]

    timing = []
    for slots in batches.values():
        if "conflict" in slots:
            continue
        start, end = slots.get("start"), slots.get("end")
        if start is not None and end is not None and any(
            start[key] != end[key] for key in (
                "chat_ref", "profile", "activity_level", "adaptive", "min_messages", "quiet_seconds",
                "max_wait_seconds", "cooldown_seconds", "timing_reason",
            )
        ):
            quality["conflicting_policy_batches"] += 1
            continue
        timing.append({"start": start, "end": end, "observed_flow": observed(end) if end else None})
    return {
        "timing_batches": timing,
        "budget_checks": [{"check": row, "observed_flow": observed(row)} for row in checks],
        "observed_budget_rejections": [
            {"mode": mode, "path": path, "stage": stage, "reason": reason, "count": count}
            for (mode, path, stage, reason), count in sorted(rejections.items())
        ],
        "counterfactual_savings": None,
    }


def _freshness_summary(shadow_rows: Iterable[dict], rows: list[dict], quality: Counter[str]) -> dict:
    keys = ("session", "mode", "candidate_id", "decision_id")
    observed = {
        tuple(row[key] for key in keys) for row in rows
        if row["path"] == "general_conversation" and all(key in row for key in keys)
    }
    indexed: dict[tuple, dict | None] = {}
    for row in shadow_rows:
        identity = tuple(row[key] for key in (*keys, "phase"))
        if identity[:-1] not in observed:
            quality["unlinked_freshness_checks"] += 1
            continue
        if identity in indexed:
            if indexed[identity] == row:
                quality["duplicate_freshness_checks"] += 1
            else:
                quality["conflicting_freshness_checks"] += 1
                indexed[identity] = None
            continue
        indexed[identity] = row
    phases: dict[str, Counter] = defaultdict(Counter)
    checks = [row for row in indexed.values() if row is not None]
    for row in checks:
        phases[row["phase"]][row["action"]] += 1
    return {
        "checks": len(checks),
        "by_phase": {phase: dict(counts) for phase, counts in sorted(phases.items())},
        "strict_rejected_shadow_keep": sum(row["strict_reason"] != "accepted" and row["action"] == "keep" for row in checks),
        "strict_rejected_shadow_recheck": sum(
            row["strict_reason"] != "accepted" and row["action"] == "recheck" for row in checks
        ),
        "local_evidence": dict(Counter(row["local_evidence"] for row in checks)),
        "platform_evidence": dict(Counter(row["platform_evidence"] for row in checks)),
        "reasons": dict(Counter(row["reason"] for row in checks)),
    }


def analyze(
    paths: Iterable[Path], *, since: float | None = None, until: float | None = None,
    include_paths: frozenset[str] = frozenset(PATHS),
) -> dict:
    """Summarize only observed data, grouping independently by social path and mode."""
    if since is not None and until is not None and since >= until:
        raise ValueError("The lower bound must precede the upper bound.")
    quality: Counter[str] = Counter()
    policy: list[dict] = []
    records, sessions = _read_files(paths, quality, policy)
    aliases = _Aliases(records)
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in records:
        if row["path"] in include_paths and _within(row, since, until, quality):
            groups[row["path"], row["mode"]].append(row)
    missing: Counter[str] = Counter()
    summaries: dict[str, dict] = defaultdict(dict)
    normalized_rows = []
    for (path, mode), rows in sorted(groups.items()):
        normalized, traces = _normalize(rows, aliases, quality, missing)
        summaries[path][mode] = _summarize(normalized, traces, path, mode)
        normalized_rows.extend(normalized)
    selected_policy = [row for row in policy if row["path"] in include_paths and _within(row, since, until, quality)]
    adaptive_policy = _policy_summary(
        [row for row in selected_policy if row["kind"] != "social_freshness"], normalized_rows, aliases, quality,
    )
    freshness_shadow = _freshness_summary(
        (row for row in selected_policy if row["kind"] == "social_freshness"), normalized_rows, quality,
    )
    return {
        "coverage": {
            "sessions": sessions, "records_before_filters": len(records),
            "records_after_filters": sum(map(len, groups.values())),
            "diagnostics": dict(quality), "missing_prerequisites": dict(missing),
        },
        "selection": {"since": since, "until": until, "paths": sorted(include_paths)},
        "paths": dict(summaries),
        "adaptive_policy": adaptive_policy,
        "freshness_shadow": freshness_shadow,
        "participation_per_observed_valid_group_message": _participation(
            summaries, include_paths, quality, sessions, since, until,
        ),
    }


def _participation(
    summaries: dict, paths: frozenset[str], quality: Counter[str], sessions: list[dict],
    since: float | None, until: float | None,
) -> dict:
    # Ingress is a shared denominator. A single path, partial aggregate, or open
    # capture cannot establish complete coverage of the corresponding interval.
    compromised = (
        frozenset(PATHS) != paths or since is not None or until is not None
        or any(not session["runtime_stop_observed"] for session in sessions)
        or any(quality[key] for key in (
            "malformed_events", "oversized_lines", "conflicting_sequence_lines", "sequence_gaps_within_capture",
            "sessions_with_missing_prefix", "over_capacity_records", "conflicting_flow_outcomes",
            "conflicting_flow_identities",
        ))
    )
    return {
        mode: _rate(
            sum(summaries.get(path, {}).get(mode, {}).get("delivery", {}).get("confirmed", 0) for path in PATHS if path != "group"),
            summary["inbound_accepted_by_reason"].get("stored", 0), unresolved=int(compromised),
        )
        for mode, summary in summaries.get("group", {}).items()
    }


def _time_bound(value: str) -> float:
    try:
        try:
            seconds = float(value)
        except ValueError:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                raise ValueError
            seconds = stamp.timestamp()
        if _is_number(seconds, _MAX_EPOCH):
            return seconds
    except (ValueError, OverflowError, OSError):
        pass
    raise argparse.ArgumentTypeError("use a Unix timestamp or ISO 8601 time with a timezone")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", type=Path, help="redacted P5.1 log file(s)")
    parser.add_argument("--since", type=_time_bound, help="inclusive time")
    parser.add_argument("--until", type=_time_bound, help="exclusive time")
    parser.add_argument("--path", action="append", choices=sorted(PATHS), help="repeat to include multiple paths")
    args = parser.parse_args()
    try:
        report = analyze(
            args.logs, since=args.since, until=args.until,
            include_paths=frozenset(args.path) if args.path else frozenset(PATHS),
        )
    except OSError:
        parser.error("could not read one of the supplied log files")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
