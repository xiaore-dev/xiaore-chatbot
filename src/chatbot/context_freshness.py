"""Pure, offline freshness decisions. Results carry no transport authorization."""

from dataclasses import dataclass, field
from enum import StrEnum

from .context_delta import ChangeKind, ContextChange, ContextDelta, ContextPoint, DeltaStatus, build_context_delta
from .continuation import ContinuationAnchor
from .conversation_decision import MAX_TARGETS
from .perception import NormalizedMessage
from .social_context import MAX_SOCIAL_PAYLOAD_BYTES
from .social_decision import DecisionAction


class FreshnessAction(StrEnum):
    KEEP = "keep"
    RECHECK = "recheck"
    DROP = "drop"


class FreshnessStage(StrEnum):
    AFTER_CLASSIFICATION = "after_classification"
    BEFORE_GENERATION = "before_generation"
    AFTER_GENERATION = "after_generation"
    BEFORE_SEND = "before_send"


class CandidateKind(StrEnum):
    ORDINARY = "general_conversation"
    CONTINUATION = "conversation_continuation"
    OPEN_REQUEST = "open_request"


class ContextResolution(StrEnum):
    RESOLVED = "context_resolved"
    SUPERSEDED = "context_superseded"


@dataclass(frozen=True, slots=True)
class ModelInput:
    """Exact system and user messages, including any trusted decision metadata."""

    system: str = field(repr=False)
    user: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ModelProjection:
    candidate_id: str = field(repr=False)
    decision_id: str = field(repr=False)
    attempt: int
    point: ContextPoint = field(repr=False)
    classification: ModelInput = field(repr=False)
    target_bindings: tuple[tuple[str, int], ...] = field(repr=False)
    dependency_ids: tuple[int, ...] = field(default=(), repr=False)
    generation: ModelInput | None = field(default=None, repr=False)
    anchor: ContinuationAnchor | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class InputDelta:
    targets_valid: bool
    classification_changed: bool | None = None
    generation_changed: bool | None = None
    bindings_changed: bool | None = None
    dependencies_changed: bool | None = None
    required_dependencies_valid: bool | None = None
    appends_projected: bool | None = None


@dataclass(frozen=True, slots=True)
class FreshnessCandidate:
    candidate_id: str = field(repr=False)
    kind: CandidateKind
    original: ContextPoint = field(repr=False)
    target_ids: tuple[int, ...] = field(repr=False)
    created_at: float
    deadline: float
    classification_deadline: float
    anchor: ContinuationAnchor | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class RecheckState:
    candidate: FreshnessCandidate = field(repr=False)
    recheck_at: ContextPoint | None = field(default=None, repr=False)
    superseded_decision_id: str | None = field(default=None, repr=False)

    @property
    def attempts_used(self) -> int:
        return int(self.recheck_at is not None)


@dataclass(frozen=True, slots=True)
class FreshnessChecks:
    """Observations from the caller. A subsequent runtime must check them again."""

    now: float
    authorized: bool
    current_job: bool
    explicit_pending: bool
    constraints_allowed: bool
    decision: DecisionAction | None
    classification_available: bool = False
    min_recheck_seconds: float | None = None
    continuation_valid: bool = False
    # Only a trusted caller may establish this from structured evidence.
    resolution: ContextResolution | None = None


@dataclass(frozen=True, slots=True)
class FreshnessDecision:
    action: FreshnessAction
    reason: str
    delta: ContextDelta | None = field(default=None, repr=False)
    input_delta: InputDelta | None = None
    verified_point: ContextPoint | None = field(default=None, repr=False)
    next_recheck: RecheckState | None = field(default=None, repr=False)


def _time(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 2**53


def _identifier(value: object) -> bool:
    return type(value) is str and 0 < len(value) <= 128


def _message_ids(values: object, max_count: int) -> bool:
    return (
        type(values) is tuple and len(values) <= max_count
        and all(type(item) is int and -(2**63) <= item < 2**63 for item in values)
        and len(set(values)) == len(values)
    )


def _candidate_failure(candidate: FreshnessCandidate, checks: FreshnessChecks) -> str | None:
    if (
        type(candidate) is not FreshnessCandidate
        or not _identifier(candidate.candidate_id)
        or type(candidate.kind) is not CandidateKind
        or not _message_ids(candidate.target_ids, MAX_TARGETS) or not candidate.target_ids
        or not all(_time(value) for value in (
            checks.now, candidate.created_at, candidate.classification_deadline, candidate.deadline,
        ))
        or not candidate.created_at <= checks.now
        or not candidate.created_at < candidate.classification_deadline <= candidate.deadline
        or any(type(flag) is not bool for flag in (
            checks.authorized, checks.current_job, checks.explicit_pending, checks.constraints_allowed,
            checks.classification_available, checks.continuation_valid,
        ))
        or (checks.decision is not None and type(checks.decision) is not DecisionAction)
        or (checks.resolution is not None and type(checks.resolution) is not ContextResolution)
    ):
        return "invalid_input"
    if not checks.authorized:
        return "unauthorized"
    if checks.explicit_pending:
        return "explicit_task"
    if not checks.current_job or not checks.constraints_allowed:
        return "constraints_rejected"
    if checks.now >= candidate.deadline:
        return "candidate_expired"
    anchor = candidate.anchor
    if candidate.kind is CandidateKind.CONTINUATION:
        if (
            type(anchor) is not ContinuationAnchor or not _time(anchor.window_deadline)
            or not _time(anchor.hard_deadline) or len(candidate.target_ids) != 1
        ):
            return "invalid_input"
        if checks.now >= min(anchor.window_deadline, anchor.hard_deadline):
            return "continuation_expired"
        if not checks.continuation_valid:
            return "continuation_unavailable"
    elif anchor is not None:
        return "invalid_input"
    if checks.resolution is not None:
        return checks.resolution.value
    if checks.decision is not DecisionAction.RESPOND:
        return "decision_unusable"
    return None


def _valid_input(model_input: ModelInput | None) -> bool:
    if type(model_input) is not ModelInput or not all(
        type(value) is str and 0 < len(value) <= MAX_SOCIAL_PAYLOAD_BYTES
        for value in (model_input.system, model_input.user)
    ):
        return False
    try:
        return all(len(value.encode("utf-8")) <= MAX_SOCIAL_PAYLOAD_BYTES
                   for value in (model_input.system, model_input.user))
    except UnicodeEncodeError:
        return False


def _valid_projection(
    projection: ModelProjection | None, point: ContextPoint, state: RecheckState,
    message_ids: set[int], require_generation: bool,
) -> bool:
    candidate = state.candidate
    if (
        type(projection) is not ModelProjection or projection.point is not point
        or type(projection.candidate_id) is not str or projection.candidate_id != candidate.candidate_id
        or not _identifier(projection.decision_id) or projection.decision_id == state.superseded_decision_id
        or type(projection.attempt) is not int
        or projection.attempt != state.attempts_used or projection.anchor is not candidate.anchor
        or not _valid_input(projection.classification)
        or ((require_generation or projection.generation is not None) and not _valid_input(projection.generation))
        or not _message_ids(projection.dependency_ids, len(message_ids))
        or not set(projection.dependency_ids) <= message_ids
        or type(projection.target_bindings) is not tuple or len(projection.target_bindings) != len(candidate.target_ids)
    ):
        return False
    labels = set()
    bound_ids = set()
    for binding in projection.target_bindings:
        if type(binding) is not tuple or len(binding) != 2:
            return False
        label, message_id = binding
        if type(label) is not str or not 0 < len(label) <= 32 or type(message_id) is not int:
            return False
        labels.add(label)
        bound_ids.add(message_id)
    return len(labels) == len(candidate.target_ids) and bound_ids == set(candidate.target_ids)


def _append_is_plain(message: NormalizedMessage) -> bool:
    return (
        bool(message.text.strip()) and bool(message.segment_types)
        and all(kind == "text" for kind in message.segment_types)
        and not message.mentions and message.reply_to is None
    )


def evaluate_context_freshness(
    state: RecheckState,
    current: ContextPoint | None,
    stage: FreshnessStage,
    checks: FreshnessChecks,
    *,
    original_input: ModelProjection | None,
    current_input: ModelProjection | None,
    changes: tuple[ContextChange, ...] = (),
    source_verified: bool = False,
) -> FreshnessDecision:
    """Evaluate one checkpoint. A RECHECK returns proposed state for a single admission.

    Capture the original projection when its request is admitted. Build the
    comparison projection from the current checkpoint with the same decision
    bindings. After a recheck, only projections for the new request at its
    admitted checkpoint can be used. The caller owns state and budget accounting.
    """
    if (
        type(state) is not RecheckState or type(checks) is not FreshnessChecks or type(stage) is not FreshnessStage
    ):
        return FreshnessDecision(FreshnessAction.DROP, "invalid_input")
    candidate = state.candidate
    if (reason := _candidate_failure(candidate, checks)) is not None:
        return FreshnessDecision(FreshnessAction.DROP, reason)
    if stage is FreshnessStage.AFTER_CLASSIFICATION and checks.now >= candidate.classification_deadline:
        return FreshnessDecision(FreshnessAction.DROP, "classification_expired")
    if (state.recheck_at is None) != (state.superseded_decision_id is None):
        return FreshnessDecision(FreshnessAction.DROP, "invalid_recheck_state")
    original = candidate.original if state.recheck_at is None else state.recheck_at
    if state.recheck_at is not None:
        # The one admitted recheck must still belong to the original candidate scope.
        origin = build_context_delta(candidate.original, original)
        if (
            origin.status is not DeltaStatus.SOURCE_UNVERIFIED or candidate.kind is not CandidateKind.ORDINARY
            or not _identifier(state.superseded_decision_id)
            or original.cursor <= candidate.original.cursor or original.snapshot.revision <= candidate.original.snapshot.revision
            or origin.observed_removed_ids or origin.observed_replaced_ids or not origin.observed_added_ids
        ):
            return FreshnessDecision(FreshnessAction.DROP, "invalid_recheck_state")

    delta = build_context_delta(original, current, changes, source_verified=source_verified)
    if delta.status is not DeltaStatus.COMPLETE or current is None:
        return FreshnessDecision(FreshnessAction.DROP, delta.status.value, delta)
    previous = {message.message_id: message for message in original.snapshot.messages}
    latest = {message.message_id: message for message in current.snapshot.messages}
    targets_valid = all(message_id in previous and previous[message_id] is latest.get(message_id)
                        for message_id in candidate.target_ids)
    if not targets_valid:
        return FreshnessDecision(FreshnessAction.DROP, "target_invalid", delta, InputDelta(False))

    after_generation = stage in (FreshnessStage.AFTER_GENERATION, FreshnessStage.BEFORE_SEND)
    if not (
        _valid_projection(original_input, original, state, set(previous), after_generation)
        and _valid_projection(current_input, current, state, set(latest), after_generation)
    ):
        return FreshnessDecision(FreshnessAction.DROP, "projection_unverified", delta, InputDelta(True))
    assert original_input is not None and current_input is not None
    if original_input.decision_id != current_input.decision_id:
        return FreshnessDecision(FreshnessAction.DROP, "projection_unverified", delta, InputDelta(True))
    dependencies_intact = all(
        message_id in current_input.dependency_ids and previous[message_id] is latest.get(message_id)
        for message_id in original_input.dependency_ids
    )
    input_delta = InputDelta(
        True, original_input.classification != current_input.classification,
        original_input.generation != current_input.generation if (
            original_input.generation is not None or current_input.generation is not None
        ) else None,
        original_input.target_bindings != current_input.target_bindings,
        not dependencies_intact or original_input.dependency_ids != current_input.dependency_ids,
        dependencies_intact,
        all(message.message_id in current_input.dependency_ids for message in delta.verified_appends),
    )
    action, reason = _evaluate_delta(state, delta, input_delta, checks, after_generation)
    return FreshnessDecision(
        action, reason, delta, input_delta,
        verified_point=current if action is FreshnessAction.KEEP else None,
        next_recheck=RecheckState(candidate, current, original_input.decision_id) if action is FreshnessAction.RECHECK else None,
    )


def _evaluate_delta(
    state: RecheckState, delta: ContextDelta, inputs: InputDelta, checks: FreshnessChecks,
    after_generation: bool,
) -> tuple[FreshnessAction, str]:
    if not inputs.required_dependencies_valid:
        return FreshnessAction.DROP, "dependency_invalid"
    if any(kind not in (ChangeKind.APPEND, ChangeKind.METADATA) for kind in delta.verified_kinds):
        return FreshnessAction.DROP, "destructive_change"
    if delta.verified_kinds and state.candidate.kind is not CandidateKind.ORDINARY:
        return FreshnessAction.DROP, "strict_path"
    if not delta.verified_appends:
        if inputs.classification_changed or inputs.generation_changed or inputs.bindings_changed or inputs.dependencies_changed:
            return FreshnessAction.DROP, "model_input_changed"
        return FreshnessAction.KEEP, "verified_unchanged"
    if after_generation:
        return FreshnessAction.DROP, "new_messages_after_generation"
    if not all(_append_is_plain(message) for message in delta.verified_appends):
        return FreshnessAction.DROP, "unsupported_append"
    if not inputs.appends_projected or not inputs.classification_changed:
        return FreshnessAction.DROP, "append_not_projected"
    if state.attempts_used:
        return FreshnessAction.DROP, "recheck_exhausted"
    if not checks.classification_available:
        return FreshnessAction.DROP, "classification_budget"
    if (
        not _time(checks.min_recheck_seconds) or not checks.min_recheck_seconds
        or state.candidate.classification_deadline - checks.now <= checks.min_recheck_seconds
    ):
        return FreshnessAction.DROP, "insufficient_recheck_time"
    return FreshnessAction.RECHECK, "new_messages_before_generation"
