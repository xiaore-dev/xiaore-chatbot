"""Offline participation diagnostics use only explicitly observed, redacted events."""

import json
from pathlib import Path

import pytest

from chatbot import social_analysis as analysis
from chatbot.group_context import GroupKey
from chatbot.social_telemetry import PREFIX, ParticipationTelemetry


SESSION = "a" * 32
SECOND = "b" * 32
CANDIDATE = "c" * 32
DECISION = "d" * 32
CONVERSATION = "e" * 32
_OMIT = object()


def event(
    seq, stage, outcome, reason="accepted", *,
    path="general_conversation", mode="active", session=SESSION, candidate=CANDIDATE,
    **fields,
):
    base = {
        "version": 1, "session": session, "seq": seq, "ts": 1000 + seq, "path": path, "mode": mode,
        "stage": stage, "outcome": outcome, "reason": reason,
    }
    if candidate is not _OMIT:
        base["candidate_id"] = candidate
    return base | fields


def log_file(tmp_path, *rows, name="test.log"):
    path = tmp_path / name
    path.write_text("".join(row if isinstance(row, str) else PREFIX + json.dumps(row) + "\n" for row in rows))
    return path


def summary(result, path="general_conversation", mode="active"):
    return result["paths"][path][mode]


def test_freshness_checks_join_candidate_and_decision_without_changing_the_funnel(tmp_path):
    base = {
        "session": SESSION, "ts": 1002, "mode": "active", "candidate_id": CANDIDATE,
        "decision_id": DECISION, "phase": "after_classification", "strict_reason": "revision_changed",
        "action": "recheck", "reason": "new_messages_before_generation", "local_evidence": "complete",
        "platform_evidence": "verified_fixture", "target": "present", "dependencies": "present",
        "potential_recheck": True,
    }

    def freshness(**fields):
        return "social_freshness " + json.dumps(base | fields) + "\n"

    trace = event(1, "context", "rejected", "revision_changed", decision_id=DECISION, phase="during_classification")
    report = analysis.analyze([log_file(
        tmp_path, trace, freshness(), freshness(), freshness(decision_id="f" * 32),
        freshness(platform_evidence="unverified"), freshness(unknown="private input"),
    )])
    assert report["freshness_shadow"]["strict_rejected_shadow_recheck"] == 1
    assert report["freshness_shadow"]["checks"] == 1
    diagnostics = report["coverage"]["diagnostics"]
    assert diagnostics["duplicate_freshness_checks"] == diagnostics["unlinked_freshness_checks"] == 1
    assert diagnostics["malformed_freshness_lines"] == 2
    assert report["paths"] == analysis.analyze([log_file(tmp_path, trace)])["paths"]


def successful_flow(*, first=1, **scope):
    def one(offset, stage, outcome, reason="accepted", **fields):
        return event(first + offset, stage, outcome, reason, **(scope | fields))

    return [
        one(0, "candidate", "created"),
        one(1, "classification_gate", "accepted"),
        one(2, "classification", "started", timings_ms={"candidate_to_classification": 50}),
        one(3, "classification", "returned", timings_ms={"classification": 100}),
        one(4, "classification_result", "respond", "meaningful_contribution"),
        one(5, "action_gate", "accepted"),
        one(6, "generation", "started", timings_ms={"classification_to_generation": 10}),
        one(7, "generation", "send", timings_ms={"generation": 70}),
        one(8, "delivery_guard", "accepted"),
        one(9, "delivery", "attempted", timings_ms={"generation_to_send": 5}),
        one(10, "delivery", "confirmed", "delivery_ok", timings_ms={"send_to_receipt": 120}),
        one(11, "final", "confirmed", "delivery_ok", timings_ms={"total": 355}),
    ]


def policy_line(kind, **overrides):
    fields = dict(
        session=SESSION, ts=1001, mode="active", chat_ref="f" * 16, candidate_id=CANDIDATE,
        profile="balanced", activity_level="medium", adaptive=True,
    )
    if kind == "social_timing":
        fields |= dict(
            batch_id="1" * 32, status="candidate", outcome_reason="quiet", timing_reason="medium_threshold",
            min_messages=3, quiet_seconds=1.5, max_wait_seconds=5, cooldown_seconds=15,
        )
    else:
        fields |= dict(
            path="general_conversation", stage="classification", policy_reason="medium_threshold", group_limit=20,
            global_limit=60, group_used=0, global_used=0, cooldown_seconds="none", reason="accepted",
        )
    return kind + " " + " ".join(f"{k}={v}" for k, v in (fields | overrides).items()) + "\n"


def test_policy_analysis_links_batch_to_candidate_decision_and_observed_outcome(tmp_path):
    shared = {"chat_ref": "f" * 16, "decision_id": DECISION, "conversation_id": CONVERSATION}
    real = [
        *successful_flow(**shared),
        event(13, "context", "accepted", phase="before_classification", **shared),
        event(14, "context", "accepted", phase="before_delivery", **shared),
    ]
    opened = policy_line("social_timing", status="created", candidate_id="none", outcome_reason="eligible")
    closed = policy_line("social_timing", ts=1002)
    budget = policy_line("social_soft_budget")
    report = analysis.analyze([log_file(tmp_path, opened, closed, budget, budget, *real)])
    adaptive = report["adaptive_policy"]
    [batch] = adaptive["timing_batches"]
    [check] = adaptive["budget_checks"]
    assert batch["start"]["batch_id"] == batch["end"]["batch_id"]
    flow = batch["observed_flow"]
    assert flow == check["observed_flow"]
    assert flow["decision_ids"] == [DECISION] and flow["conversation_ids"] == [CONVERSATION]
    assert {"stage": "delivery", "outcome": "confirmed", "reason": "delivery_ok"} in flow["events"]
    assert {event["phase"] for event in flow["events"] if event["stage"] == "context"} == {
        "before_classification", "before_delivery",
    }
    assert summary(report) == summary(analysis.analyze([log_file(tmp_path, *real, name="old.log")]))
    assert report["coverage"]["diagnostics"]["duplicate_policy_lines"] == 1


@pytest.mark.parametrize(("phase", "reason"), [
    ("classification", "group_rate_limited"), ("classification", "soft_group_rate_limited"),
    ("before_generation", "soft_group_rate_limited"), ("before_send", "soft_group_rate_limited"),
    ("before_send", "global_rate_limited"),
])
def test_policy_rejections_report_observed_stage_without_counterfactual_savings(tmp_path, phase, reason):
    log = log_file(tmp_path, policy_line("social_soft_budget", stage=phase, reason=reason))
    report = analysis.analyze([log])
    [rejection] = report["adaptive_policy"]["observed_budget_rejections"]
    assert (rejection["stage"], rejection["reason"], rejection["count"]) == (phase, reason, 1)
    assert report["adaptive_policy"]["counterfactual_savings"] is None


def test_auxiliary_policy_records_require_matching_session_and_reject_unknown_fields(tmp_path):
    log = log_file(
        tmp_path, *successful_flow(), policy_line("social_soft_budget", session=SECOND),
        policy_line("social_soft_budget", raw_group="private-identifier"),
        policy_line("social_soft_budget").replace(f"session={SESSION} ", ""),
    )
    report = analysis.analyze([log])
    [check] = report["adaptive_policy"]["budget_checks"]
    assert check["observed_flow"] is None
    assert report["coverage"]["diagnostics"]["malformed_policy_lines"] == 1
    assert report["coverage"]["diagnostics"]["legacy_unlinked_policy_lines"] == 1
    assert "private-identifier" not in repr(report)


def test_funnel_and_timing_for_confirmed_active_flow(tmp_path):
    result = analysis.analyze([log_file(tmp_path, *successful_flow())])
    profile = summary(result)
    assert profile["classification"]["attempts"] == profile["generation"]["attempts"] == 1
    assert profile["delivery"] == {"attempts": 1, "confirmed": 1, "failed": 0, "uncertain": 0}
    assert profile["classification"]["reasons"] == {"meaningful_contribution": 1}
    assert profile["funnel"]["final"] == {"confirmed": 1}
    assert profile["rates"]["model_calls_per_confirmed_reply"]["value"] == 2
    for metric in ("classification_call_rate", "valid_respond_rate", "active_respond_to_generation_rate", "confirmed_delivery_rate"):
        assert profile["rates"][metric] == {"value": 1.0, "numerator": 1, "denominator": 1, "unresolved": 0}
    assert profile["timings_ms"]["total"] == {
        "sample_count": 1, "median": 355, "p90": 355, "p95": 355, "max": 355, "insufficient_samples": True,
    }
    assert profile["timings_ms"]["batch_wait"]["sample_count"] == 0
    assert profile["timings_ms"]["batch_wait"]["p95"] is None
    assert result["coverage"]["missing_prerequisites"] == {}


def test_shadow_respond_is_separate_from_active_and_off_is_local(tmp_path):
    seed = successful_flow()
    shadow = [
        event(13, "candidate", "created", mode="shadow"),
        event(14, "classification", "started", mode="shadow"),
        event(15, "classification_result", "respond", "meaningful_contribution", mode="shadow"),
        event(16, "final", "shadow", "valid", mode="shadow"),
    ]
    off = [
        event(17, "candidate", "created", mode="off"),
        event(18, "final", "local_only", "off", mode="off"),
    ]
    result = analysis.analyze([log_file(tmp_path, *seed, *shadow, *off)])
    assert summary(result)["classification"]["respond"] == 1
    assert summary(result, mode="shadow")["classification"]["respond"] == 1
    assert summary(result, mode="shadow")["rates"]["active_respond_to_generation_rate"]["value"] is None
    assert summary(result, mode="shadow")["delivery"]["confirmed"] == 0
    assert summary(result, mode="off")["rates"]["classification_call_rate"]["value"] == 0
    assert summary(result, mode="off")["funnel"]["final"] == {"local_only": 1}


@pytest.mark.parametrize("path", ["open_request", "general_conversation", "conversation_continuation"])
def test_path_filter_excludes_other_paths_without_manufacturing_sequence_gaps(tmp_path, path):
    rows = [event(seq, "candidate", "created", path=name) for seq, name in enumerate(
        ["open_request", "general_conversation", "conversation_continuation"], 1,
    )]
    report = analysis.analyze([log_file(tmp_path, *rows)], include_paths=frozenset({path}))
    assert list(report["paths"]) == [path]
    assert report["coverage"]["records_after_filters"] == 1
    assert report["coverage"]["diagnostics"]["sequence_gaps_within_capture"] == 0


def test_candidate_decision_and_flow_aliases_map_to_one_trace(tmp_path):
    rows = [
        event(1, "candidate", "created"),
        event(2, "classification", "started", candidate=_OMIT, decision_id=DECISION),
        event(3, "classification_result", "silent", "uncertain", candidate=CANDIDATE, decision_id=DECISION),
        event(4, "final", "silent", "silent", candidate=_OMIT, flow_id=DECISION),
    ]
    report = analysis.analyze([log_file(tmp_path, *rows)])
    profile = summary(report)
    assert profile["rates"]["classification_call_rate"]["value"] == 1
    assert profile["funnel"]["final"] == {"silent": 1}
    assert profile["generation"]["attempts"] == 0
    assert profile["rates"]["valid_respond_rate"]["value"] == 0
    assert not report["coverage"]["missing_prerequisites"]


def test_sessions_never_join_by_matching_candidate_or_group_alias(tmp_path):
    rows = [
        event(1, "candidate", "created", chat_ref="f" * 16),
        event(1, "classification", "started", session=SECOND, chat_ref="f" * 16),
        event(2, "final", "rejected", "timeout", session=SECOND, chat_ref="f" * 16),
    ]
    result = analysis.analyze([log_file(tmp_path, *rows)])
    assert len(result["coverage"]["sessions"]) == 2
    assert result["coverage"]["missing_prerequisites"] == {"classification.started_without_candidate.created": 1}
    assert result["coverage"]["diagnostics"]["candidates_without_observed_final"] == 1
    assert summary(result)["rates"]["classification_call_rate"]["value"] is None
    assert summary(result)["classification"]["attempts"] == 1


@pytest.mark.parametrize("disposition", ["timeout", "invalid_output", "model_error"])
def test_classification_failures_and_generation_silence_are_separate(tmp_path, disposition):
    rows = [
        event(1, "candidate", "created"),
        event(2, "classification", "started"),
        event(3, "classification_result", "rejected", disposition),
        event(4, "final", "rejected", disposition),
        event(5, "candidate", "created", candidate=SECOND),
        event(6, "classification", "started", candidate=SECOND),
        event(7, "classification_result", "respond", "casual_participation", candidate=SECOND),
        event(8, "generation", "started", candidate=SECOND),
        event(9, "generation", "silent", "silent", candidate=SECOND),
        event(10, "final", "silent", "silent", candidate=SECOND),
    ]
    result = summary(analysis.analyze([log_file(tmp_path, *rows)]))
    assert result["classification"]["attempts"] == 2
    assert result["rejection_reasons"]["classification_result"] == {disposition: 1}
    assert result["generation"] == {"attempts": 1, "send": 0, "silent": 1}
    assert result["funnel"]["final"] == {"rejected": 1, "silent": 1}
    assert result["rates"]["confirmed_delivery_rate"]["value"] is None


@pytest.mark.parametrize("phase", [
    "before_classification", "during_classification", "before_generation", "during_generation", "before_delivery",
])
def test_freshness_stages_distinguish_lifecycle_from_context_invalidation(tmp_path, phase):
    rows = [
        event(1, "context", "accepted", phase=phase),
        event(2, "context", "rejected", "target_missing", phase=phase),
        event(3, "context", "rejected", "unauthorized", phase=phase),
    ]
    result = summary(analysis.analyze([log_file(tmp_path, *rows)]))
    assert result["stale_reasons_by_phase"] == {phase: {"target_missing": 1}}
    assert result["context_rejection_reasons_by_phase"] == {phase: {"target_missing": 1, "unauthorized": 1}}
    assert result["rejection_reasons"]["context"] == {"target_missing": 1, "unauthorized": 1}
    assert result["rates"]["snapshot_invalidation_rate_by_phase"][phase]["value"] == pytest.approx(1 / 3)


def test_gate_denominators_do_not_treat_cooldown_or_preremption_as_budget(tmp_path):
    rows = [
        event(1, "action_gate", "accepted"),
        event(2, "action_gate", "rejected", "ordinary_cooldown", candidate=SECOND),
        event(3, "action_gate", "rejected", "group_rate_limited"),
        event(4, "action_gate", "rejected", "blocked_by_explicit_task", candidate=SECOND),
        event(5, "classification_gate", "accepted", candidate=SECOND),
        event(6, "classification_gate", "rejected", "busy"),
    ]
    result = summary(analysis.analyze([log_file(tmp_path, *rows)]))
    assert result["rates"]["budget_rejection_rate_by_gate"]["action_gate"]["value"] == 0.25
    assert result["rates"]["budget_rejection_rate_by_gate"]["classification_gate"]["value"] == 0
    assert result["rejection_reasons"]["action_gate"]["blocked_by_explicit_task"] == 1


def test_batch_closure_reasons_record_insufficient_messages_and_local_completion_budget(tmp_path):
    rows = [
        event(1, "batch", "created", candidate=_OMIT),
        event(2, "batch", "merged", candidate=_OMIT),
        event(3, "batch", "discarded", "insufficient_messages", candidate=_OMIT),
        event(4, "batch", "discarded", "group_rate_limited", candidate=_OMIT),
        event(5, "batch", "cancelled", "explicit_task", candidate=_OMIT),
        event(6, "batch", "closed", "quiet", candidate=_OMIT),
    ]
    result = summary(analysis.analyze([log_file(tmp_path, *rows)]))
    assert result["outcome_reasons"]["batch"]["discarded"] == {"insufficient_messages": 1, "group_rate_limited": 1}
    assert result["rejection_reasons"]["batch"]["insufficient_messages"] == 1
    assert result["rates"]["budget_rejection_rate_by_gate"]["batch"]["value"] == pytest.approx(1 / 3)


def test_explicit_failures_uncertain_acks_and_missing_acks_are_distinct(tmp_path):
    rows = successful_flow()
    for start, candidate, outcome in [
        (13, "1" * 32, "failed"), (16, "2" * 32, "uncertain"), (19, "3" * 32, None),
    ]:
        rows.append(event(start, "delivery", "attempted", candidate=candidate))
        if outcome:
            rows.append(event(start + 1, "delivery", outcome, f"delivery_{outcome}", candidate=candidate))
            rows.append(event(start + 2, "final", outcome, f"delivery_{outcome}", candidate=candidate))
    result = summary(analysis.analyze([log_file(tmp_path, *rows)]))
    assert result["delivery"] == {"attempts": 4, "confirmed": 1, "failed": 1, "uncertain": 1}
    assert result["rates"]["confirmed_delivery_rate"] == {
        "value": None, "numerator": 1, "denominator": 4, "unresolved": 1,
    }


def test_duplicate_attempt_callbacks_and_confirmed_outcomes_count_once(tmp_path):
    rows = successful_flow()
    path = log_file(tmp_path, *rows)
    duplicate = log_file(tmp_path, *rows[:4], rows[-2] | {"seq": 13}, rows[-1] | {"seq": 14}, name="rotated.log")
    report = analysis.analyze([path, duplicate])
    profile = summary(report)
    assert profile["classification"]["attempts"] == profile["delivery"]["confirmed"] == 1
    assert profile["funnel"]["final"] == {"confirmed": 1}
    assert report["coverage"]["diagnostics"]["duplicate_lines"] == 4
    assert report["coverage"]["diagnostics"]["duplicate_flow_events"] == 2


def test_replay_gate_rejection_does_not_override_canonical_attempt_or_imply_absence(tmp_path):
    replay = event(13, "classification_gate", "rejected", "duplicate", decision_id=DECISION)
    complete = summary(analysis.analyze([log_file(tmp_path, *successful_flow(), replay)]))
    assert complete["funnel"]["classification_gate"] == {"accepted": 1, "rejected": 1}
    assert complete["rates"]["classification_call_rate"]["value"] == 1
    input_path = log_file(tmp_path, event(1, "candidate", "created"), replay, name="cropped.log")
    cropped = summary(analysis.analyze([input_path]))
    assert cropped["rates"]["classification_call_rate"]["value"] is None


@pytest.mark.parametrize(("phase", "metric"), [
    ("before_classification", "classification_call_rate"),
    ("before_generation", "active_respond_to_generation_rate"),
])
def test_context_rejection_before_stage_proves_the_stage_did_not_start(tmp_path, phase, metric):
    rows = successful_flow()[:1 if phase == "before_classification" else 5]
    rows.extend([
        event(len(rows) + 1, "context", "rejected", "revision_changed", phase=phase),
        event(len(rows) + 2, "final", "rejected", "revision_changed"),
    ])
    result = summary(analysis.analyze([log_file(tmp_path, *rows)]))
    assert result["rates"][metric] == {"value": 0.0, "numerator": 0, "denominator": 1, "unresolved": 0}


def test_conflicting_receipts_and_final_rows_never_resolve_as_multiple_outcomes(tmp_path):
    rows = successful_flow() + [
        event(13, "delivery", "failed", "delivery_failed"),
        event(14, "final", "failed", "delivery_failed"),
    ]
    result = analysis.analyze([log_file(tmp_path, *rows)])
    profile = summary(result)
    assert profile["delivery"] == {"attempts": 1, "confirmed": 0, "failed": 0, "uncertain": 0}
    assert profile["funnel"].get("final") is None
    assert profile["rates"]["confirmed_delivery_rate"]["value"] is None
    assert result["coverage"]["diagnostics"]["conflicting_flow_outcomes"] == 2


def test_p4_window_events_and_successful_round_do_not_alias_next_round(tmp_path):
    scope = {"path": "conversation_continuation", "conversation_id": CONVERSATION}
    rows = [event(1, "window", "opened", "delivery_ok", candidate=_OMIT, **scope)]
    rows.extend(successful_flow(first=2, **scope))
    rows.extend([
        event(14, "window", "updated", "delivery_ok", **scope),
        event(15, "candidate", "created", candidate=SECOND, **scope),
        event(16, "classification", "started", candidate=SECOND, **scope),
        event(17, "classification_result", "silent", "already_answered", candidate=SECOND, **scope),
        event(18, "final", "silent", "silent", candidate=SECOND, **scope),
        event(19, "window", "closed", "window_expired", candidate=_OMIT, **scope),
    ])
    profile = summary(analysis.analyze([log_file(tmp_path, *rows)]), "conversation_continuation")
    assert profile["continuation"] == {
        "evaluations": 2, "confirmed_replies": 1, "window_updates": 1,
        "window_outcomes": {"opened": 1, "updated": 1, "closed": 1},
        "window_close_reasons": {"window_expired": 1},
    }
    assert profile["rates"]["continuation_evaluation_to_confirmed_rate"]["value"] == 0.5


def test_time_filters_ignore_overlapping_aggregate_and_preserve_full_count(tmp_path):
    rows = [
        event(1, "inbound", "accepted", "stored", path="group", candidate=_OMIT, count=4, since_ts=999),
        event(2, "inbound", "accepted", "stored", path="group", candidate=_OMIT, count=5, since_ts=1001),
        event(3, "inbound", "accepted", "stored", path="group", candidate=_OMIT, count=6, since_ts=1002),
    ]
    report = analysis.analyze([log_file(tmp_path, *rows)], since=1001, until=1003)
    assert summary(report, "group")["funnel"]["inbound"]["accepted"] == 5
    assert report["coverage"]["diagnostics"]["partially_overlapping_aggregates"] == 2
    assert report["participation_per_observed_valid_group_message"]["active"]["value"] is None


def test_participation_is_per_observed_group_ingress_only_with_closed_capture(tmp_path):
    rows = [
        event(1, "runtime", "started", path="group", candidate=_OMIT),
        *successful_flow(first=2),
        event(14, "inbound", "accepted", "stored", path="group", candidate=_OMIT, count=10, since_ts=1001),
        event(15, "inbound", "accepted", "normalized", path="group", candidate=_OMIT, count=10, since_ts=1001),
        event(16, "runtime", "stopped", "shutdown", path="group", candidate=_OMIT),
    ]
    report = analysis.analyze([log_file(tmp_path, *rows)])
    assert report["participation_per_observed_valid_group_message"]["active"]["value"] == 0.1
    partial = analysis.analyze([log_file(tmp_path, *rows[:-1], name="partial.log")])
    assert partial["participation_per_observed_valid_group_message"]["active"]["value"] is None


def test_missing_out_of_order_malformed_and_truncated_events_are_reported_without_raw_values(tmp_path):
    payload = "BOT_PRIVATE_TOKEN"
    report = analysis.analyze([log_file(
        tmp_path,
        event(5, "candidate", "created"), event(2, "classification", "started"),
        PREFIX + json.dumps(event(6, "candidate", "created", reason=payload)) + "\n",
        PREFIX + '{"version":',
    )])
    coverage = report["coverage"]
    assert coverage["diagnostics"]["sequence_gaps_within_capture"] == 2
    assert coverage["diagnostics"]["out_of_order_records"] == 1
    assert coverage["diagnostics"]["sessions_with_missing_prefix"] == 1
    assert coverage["diagnostics"]["malformed_events"] == 2
    assert coverage["diagnostics"]["truncated_last_lines"] == 1
    assert payload not in json.dumps(report)


def test_unlinked_terminal_and_conflicting_sequence_do_not_count(tmp_path):
    rows = [
        event(1, "final", "confirmed", "delivery_ok", candidate=_OMIT),
        event(2, "candidate", "created"),
        event(2, "final", "rejected"),
        event(3, "delivery", "attempted", candidate=_OMIT),
        event(4, "delivery", "confirmed", "delivery_ok", candidate=_OMIT),
        event(5, "window", "updated", "delivery_ok", candidate=_OMIT, path="conversation_continuation"),
    ]
    report = analysis.analyze([log_file(tmp_path, *rows)])
    diagnostics = report["coverage"]["diagnostics"]
    assert diagnostics["unlinked_events"] == 4
    assert diagnostics["unlinked_terminal_events"] == 3
    assert diagnostics["conflicting_sequence_lines"] == 1
    profile = summary(report)
    assert not profile["funnel"].get("final")
    assert profile["delivery"]["attempts"] == 1 and profile["delivery"]["confirmed"] == 0
    assert summary(report, "conversation_continuation")["continuation"]["window_updates"] == 0


def test_conflicting_candidate_identity_is_not_merged_with_other_flows(tmp_path):
    rows = [
        event(1, "candidate", "created", flow_id=DECISION),
        event(2, "candidate", "created", flow_id=DECISION, candidate=SECOND),
    ]
    report = analysis.analyze([log_file(tmp_path, *rows)])
    assert report["coverage"]["diagnostics"]["conflicting_flow_identities"] == 1
    assert not summary(report)["funnel"]


def test_analyzer_accepts_actual_telemetry_and_anchored_default_nonebot_prefix(tmp_path):
    logged = []
    telemetry = ParticipationTelemetry(logged.append, lambda _: "f" * 16, wall_clock=lambda: 1000.0)
    key = GroupKey("qq", "9999", 1234567)
    telemetry.count("off", "group", "inbound", "accepted", "stored")
    telemetry.flush()
    telemetry.emit("off", "general_conversation", "candidate", "created", "eligible", key=key, candidate_id=CANDIDATE)
    decorated = f"\x1b[32m12-08 20:21:22\x1b[0m [INFO] plugins.social | {logged[1]}\n"
    bad = f"12-08 20:21:22 [INFO] other | untrusted content {logged[1]}\n"
    report = analysis.analyze([log_file(tmp_path, logged[0] + "\n", decorated, bad)])
    assert summary(report, "group", "off")["funnel"]["inbound"]["accepted"] == 1
    assert summary(report, mode="off")["funnel"]["candidate"]["created"] == 1
    assert report["coverage"]["diagnostics"]["ignored_non_p51_lines"] == 1
    assert "1234567" not in json.dumps(report)


def test_parser_bounds_record_and_line_sizes_without_losing_following_records(tmp_path, monkeypatch):
    monkeypatch.setattr(analysis, "_MAX_RECORDS", 2)
    monkeypatch.setattr(analysis, "_MAX_LINE_BYTES", 512)
    report = analysis.analyze([log_file(tmp_path,
        PREFIX + "x" * 1024 + "\n",
        event(1, "candidate", "created"),
        event(2, "classification", "started"),
        event(3, "classification_result", "respond", "meaningful_contribution"),
    )])
    assert report["coverage"]["records_before_filters"] == 2
    assert report["coverage"]["diagnostics"]["over_capacity_records"] == 1
    assert report["coverage"]["diagnostics"]["oversized_lines"] == 1


@pytest.mark.parametrize("update", [
    {"reason": {"leak_text": "secret"}}, {"chat_ref": "123456789"}, {"ts": float("inf")},
    {"count": -1, "since_ts": 999}, {"count": 2}, {"timings_ms": {"untrusted": 1.0}},
    {"timings_ms": {"classification": -1.0}}, {"phase": "unknown"}, {"seq": True},
])
def test_schema_drops_invalid_and_untrusted_fields(tmp_path, update):
    row = event(1, "context", "rejected", "target_missing", phase="before_classification") | update
    result = analysis.analyze([log_file(tmp_path, row)])
    assert result["paths"] == {}
    assert result["coverage"]["diagnostics"]["malformed_events"] == 1


def test_stage_mode_mismatch_cannot_turn_shadow_into_delivery_success(tmp_path):
    report = analysis.analyze([log_file(tmp_path, event(1, "delivery", "confirmed", "delivery_ok", mode="shadow"))])
    assert not report["paths"]
    assert report["coverage"]["diagnostics"]["malformed_events"] == 1


def test_duration_percentiles_use_nearest_rank_and_report_small_samples():
    assert analysis._durations(list(range(1, 21))) == {
        "sample_count": 20, "median": 10.5, "p90": 18, "p95": 19, "max": 20, "insufficient_samples": False,
    }
    assert analysis._durations([])["sample_count"] == 0
    assert analysis._durations([0])["median"] == 0


@pytest.mark.parametrize("value", ["2026-12-08T19:30:00Z", "2026-12-09T03:30:00+08:00", "1796758200"])
def test_parse_time_bound_supports_explicit_timezones_and_epoch(value):
    assert analysis._time_bound(value) == 1796758200


def test_cli_accepts_explicit_paths_and_outputs_json(tmp_path, monkeypatch, capsys):
    path = log_file(tmp_path, *successful_flow())
    monkeypatch.setattr("sys.argv", [
        "social_analysis", str(Path(path)), "--since", "1001", "--until", "1013", "--path", "general_conversation",
    ])
    analysis.main()
    result = json.loads(capsys.readouterr().out)
    assert summary(result)["delivery"]["confirmed"] == 1
    assert result["selection"]["since"] == 1001
