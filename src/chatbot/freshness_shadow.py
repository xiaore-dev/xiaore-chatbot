"""Best-effort, read-only comparison with the strict social checkpoints."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from re import fullmatch
from time import monotonic

from .context_delta import ContextPoint, DeltaStatus
from .context_freshness import (
    CandidateKind, FreshnessAction, FreshnessCandidate, FreshnessChecks, FreshnessStage,
    ModelInput, ModelProjection, RecheckState, evaluate_context_freshness,
)
from .context_journal import ContextChangeJournal
from .conversation_decision import (
    CONVERSATION_DECISION_PROMPT, ConversationDecision, ConversationDecisionContext, build_conversation_context,
)
from .group_context import GroupContextSnapshot
from .observation_runtime import ObservationCandidate
from .social_decision import DecisionConfig
from .social_telemetry import REASONS


_STAGES = frozenset({
    FreshnessStage.AFTER_CLASSIFICATION, FreshnessStage.AFTER_GENERATION, FreshnessStage.BEFORE_SEND,
})
_REASONS = frozenset({
    "invalid_input", "unauthorized", "explicit_task", "constraints_rejected", "candidate_expired",
    "continuation_expired", "continuation_unavailable", "decision_unusable", "classification_expired",
    "invalid_recheck_state", "target_invalid", "projection_unverified", "dependency_invalid",
    "destructive_change", "strict_path", "model_input_changed", "verified_unchanged",
    "new_messages_after_generation", "unsupported_append", "append_not_projected", "recheck_exhausted",
    "classification_budget", "insufficient_recheck_time", "new_messages_before_generation",
    "context_resolved", "context_superseded", "evidence_changed", "shadow_error",
}) | frozenset(DeltaStatus)
_FIELDS = {
    "session", "ts", "mode", "candidate_id", "decision_id", "phase", "strict_reason", "action",
    "reason", "local_evidence", "platform_evidence", "target", "dependencies", "potential_recheck",
}


def valid_freshness_record(row: dict) -> bool:
    return (
        type(row) is dict and row.keys() == _FIELDS
        and all(type(row[field]) is str and fullmatch(r"[0-9a-f]{32}", row[field]) is not None
                for field in ("session", "candidate_id", "decision_id"))
        and type(row["ts"]) in (int, float) and 0 <= row["ts"] <= 253402300799
        and all(type(row[field]) is str for field in _FIELDS - {"ts", "potential_recheck"})
        and row["mode"] in ("active", "shadow") and row["phase"] in _STAGES
        and row["strict_reason"] in REASONS and row["action"] in tuple(FreshnessAction)
        and row["reason"] in _REASONS and row["local_evidence"] in tuple(DeltaStatus)
        and row["platform_evidence"] in ("unverified", "verified_fixture")
        and row["target"] in ("unknown", "present", "invalid")
        and row["dependencies"] in ("unknown", "present", "invalid")
        and type(row["potential_recheck"]) is bool and row["potential_recheck"] == (row["action"] == "recheck")
        and (row["action"] == "drop" or (row["platform_evidence"], row["local_evidence"]) == ("verified_fixture", "complete"))
    )


@dataclass(frozen=True, slots=True)
class FreshnessSample:
    original: ContextPoint | None = field(repr=False)
    candidate: ObservationCandidate = field(repr=False)
    packed: ConversationDecisionContext = field(repr=False)
    config: DecisionConfig = field(repr=False)
    decision: ConversationDecision | None = field(repr=False)
    generation: ModelInput | None = field(repr=False)
    decision_id: str
    mode: str
    phase: FreshnessStage
    strict_reason: str
    checks: FreshnessChecks
    still_authorized: Callable[[], bool] = field(repr=False)
    classification_deadline: float
    deadline: float


def _projection(
    sample: FreshnessSample, point: ContextPoint, packed: ConversationDecisionContext, targets: tuple[int, ...],
) -> ModelProjection:
    bindings = tuple(item for item in packed.trigger_bindings if item[1] in targets)
    dependencies = tuple(sorted(set(packed.context.history_message_ids)
                                | {item[1] for item in packed.trigger_bindings if item[1] not in targets}))
    generation = sample.generation if (
        sample.generation is not None and sample.generation.user == packed.context.payload
        and packed.context.payload == sample.packed.context.payload and packed.trigger_bindings == sample.packed.trigger_bindings
    ) else None
    return ModelProjection(
        sample.candidate.candidate_id, sample.decision_id, 0, point,
        ModelInput(CONVERSATION_DECISION_PROMPT, packed.context.payload), bindings, dependencies, generation,
    )


def _dependency_status(original: ContextPoint, current: ContextPoint, ids: tuple[int, ...]) -> str:
    before = {item.message_id: item for item in original.snapshot.messages}
    after = {item.message_id: item for item in current.snapshot.messages}
    return "present" if all(item in before and before[item] is after.get(item) for item in ids) else "invalid"


class FreshnessShadow:
    def __init__(
        self, journal: ContextChangeJournal, correlation: Callable[[], tuple[str, float]],
        sink: Callable[[dict], None], *, clock: Callable[[], float] = monotonic,
    ) -> None:
        self._journal = journal
        self._correlation = correlation
        self._sink = sink
        self._clock = clock
        self._closed = False

    def capture(self, snapshot: GroupContextSnapshot) -> ContextPoint | None:
        point = self._journal.checkpoint(snapshot.key, self._clock())
        if (
            point is not None and point.snapshot.revision == snapshot.revision
            and len(point.snapshot.messages) == len(snapshot.messages)
            and all(left is right for left, right in zip(point.snapshot.messages, snapshot.messages))
        ):
            return point
        return None

    def submit(self, sample: FreshnessSample) -> None:
        if not self._closed:
            stamp = self._journal.stamp(sample.candidate.group_key, self._clock())
            asyncio.get_running_loop().call_soon(self._observe, sample, stamp)

    def close(self) -> None:
        self._closed = True

    def _observe(self, sample: FreshnessSample, stamp: tuple[str, int] | None) -> None:
        if self._closed:
            return
        try:
            session, ts = self._correlation()
            row = {
                "session": session, "ts": ts, "mode": sample.mode, "candidate_id": sample.candidate.candidate_id,
                "decision_id": sample.decision_id, "phase": sample.phase.value, "strict_reason": sample.strict_reason,
                "action": "drop", "reason": "snapshot_unavailable", "local_evidence": "snapshot_unavailable",
                "platform_evidence": "unverified", "target": "unknown", "dependencies": "unknown",
                "potential_recheck": False,
            }
            try:
                if self._journal.stamp(sample.candidate.group_key, self._clock()) != stamp:
                    row["reason"] = "evidence_changed"
                elif not sample.checks.authorized or not sample.still_authorized():
                    row["reason"] = "unauthorized"
                elif sample.original is not None:
                    self._evaluate(sample, row)
                if self._journal.stamp(sample.candidate.group_key, self._clock()) != stamp:
                    row.update(action="drop", reason="evidence_changed", local_evidence="chain_discontinuous",
                               target="unknown", dependencies="unknown", potential_recheck=False)
            except Exception:
                row.update(action="drop", reason="shadow_error", local_evidence="invalid_change",
                           target="unknown", dependencies="unknown", potential_recheck=False)
            if valid_freshness_record(row):
                self._sink(row)
        except Exception:
            pass

    def _evaluate(self, sample: FreshnessSample, row: dict) -> None:
        original = sample.original
        evidence = self._journal.evidence(original, self._clock())
        row["local_evidence"] = evidence.local_status.value
        row["platform_evidence"] = "verified_fixture" if evidence.platform_verified else "unverified"
        current = evidence.current
        targets = tuple(
            message_id for label, message_id in sample.packed.trigger_bindings
            if sample.decision is not None and label in sample.decision.target_message_ids
        ) or sample.candidate.trigger_message_ids
        before = _projection(sample, original, sample.packed, targets)
        after = None
        if current is not None and evidence.local_status is not DeltaStatus.SCOPE_MISMATCH:
            row["target"] = _dependency_status(original, current, targets)
            row["dependencies"] = _dependency_status(original, current, before.dependency_ids)
            try:
                packed = build_conversation_context(current.snapshot, sample.candidate, sample.config)
            except (ValueError, RecursionError):
                pass
            else:
                after = _projection(sample, current, packed, targets)
                if row["dependencies"] == "present" and not set(before.dependency_ids) <= set(after.dependency_ids):
                    row["dependencies"] = "invalid"
        result = evaluate_context_freshness(
            RecheckState(FreshnessCandidate(
                sample.candidate.candidate_id, CandidateKind.ORDINARY, original, targets,
                sample.candidate.created_at, sample.deadline, sample.classification_deadline,
            )), current, sample.phase, replace(sample.checks, now=self._clock()),
            original_input=before, current_input=after, changes=evidence.changes,
            source_verified=evidence.platform_verified and evidence.local_status is DeltaStatus.COMPLETE,
        )
        row.update(action=result.action.value, reason=result.reason, potential_recheck=result.next_recheck is not None)
