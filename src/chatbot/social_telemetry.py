"""Bounded, best-effort participation events for offline diagnostics."""

from collections.abc import Callable, Mapping
from hashlib import blake2s
from json import dumps
from math import isfinite
from re import fullmatch
from secrets import token_bytes
from time import monotonic, time
from uuid import uuid4

from .group_context import GroupKey
from .social_gate import SocialCandidate


PREFIX = "social_participation "
VERSION = 1
PATHS = frozenset({"group", "open_request", "general_conversation", "conversation_continuation"})
MODES = frozenset({"off", "shadow", "active"})
STAGE_OUTCOMES = {stage: frozenset(outcomes.split()) for stage, outcomes in {
    "runtime": "started stopped rejected",
    "inbound": "accepted rejected",
    "local_gate": "accepted rejected",
    "batch": "created merged closed discarded cancelled",
    "candidate": "created",
    "classification_gate": "accepted rejected",
    "classification": "started returned rejected",
    "classification_result": "respond silent rejected",
    "action_gate": "accepted rejected",
    "generation": "started send silent rejected",
    "context": "accepted rejected",
    "delivery_guard": "accepted rejected",
    "delivery": "attempted confirmed failed uncertain",
    "window": "opened updated closed rejected",
    "final": "confirmed failed uncertain silent rejected shadow local_only cancelled",
}.items()}
REASONS = frozenset("""
    accepted eligible created started shutdown returned decided valid send silent off disabled shadow
    mode_limited unauthorized runtime_unavailable configuration_error unknown
    normalized stored invalid_message duplicate context_unavailable context_rejected storage_rejected
    not_candidate ineligible invalid_text invalid_segments private self_message other_bot not_plain_text command
    truncated not_participant participant_limit invalid_reference participant quoted_reply no_active_window
    pending_task agent_busy pending_capacity capacity capacity_exceeded insufficient_messages quiet deadline addressed_to_bot
    explicit_task open_request open_request_priority stale_context state_expired cooldown
    ordinary_cooldown continuation_cooldown group_rate_limited global_rate_limited budget_capacity
    cancelled cancelled_before_send superseded blocked_by_explicit_task busy expired candidate_expired
    flow_deadline window_evicted invalid_context context_stale revision_changed target_missing
    target_replaced window_changed window_unavailable invalid_candidate invalid_decision invalid_output timeout
    model_error protocol_error output_truncated
    unanswered_open_request directed_to_others casual_conversation sensitive_topic insufficient_context uncertain
    already_answered directed_conversation low_participation_value meaningful_contribution
    casual_participation humor_opportunity emotional_acknowledgment conversation_continuation
    repetitive_content inappropriate_timing sensitive_context
    delivery_ok delivery_failed delivery_uncertain replaced hard_deadline window_expired turn_limit
    evaluation_limit invalid_receipt duplicate_receipt receipt_capacity
""".split())
PHASES = frozenset({
    "before_classification", "during_classification", "before_generation", "during_generation", "before_delivery",
})
TIMINGS = frozenset({
    "batch_wait", "candidate_to_classification", "classification", "classification_to_generation",
    "generation", "generation_to_send", "delivery_wait", "send_to_receipt", "total", "continuation_total",
})
_AGGREGATE_STAGES = frozenset({"inbound", "local_gate", "batch"})
_MAX_AGGREGATE_CELLS = 256
_MAX_COUNT = 2**31 - 1


def _identifier(value: object, digits: int) -> bool:
    return isinstance(value, str) and len(value) == digits and fullmatch("[0-9a-f]+", value) is not None


class ParticipationTelemetry:
    """Emit allowlisted scalars and aggregate frequent events without per-chat state."""

    def __init__(
        self, sink: Callable[[str], None], chat_ref: Callable[[GroupKey], str], *,
        clock: Callable[[], float] = monotonic, wall_clock: Callable[[], float] = time,
    ) -> None:
        self._sink = sink
        self._chat_ref = chat_ref
        self._clock = clock
        self._wall = wall_clock
        self._session = uuid4().hex
        self._key = token_bytes(16)
        self._seq = 0
        self._counts: dict[tuple[str, str, str, str, str], int] = {}
        self._started_at: float | None = None
        self._since_ts: float | None = None

    def correlation(self) -> tuple[str, float]:
        return self._session, self._wall()

    def legacy_candidate_id(self, candidate: SocialCandidate) -> str | None:
        try:
            key = candidate.key
            # Length-delimited JSON fields are only inputs to the keyed digest.
            scope = dumps((key.platform, key.bot_id, key.chat_id, candidate.message_id, candidate.created_at))
            return blake2s(scope.encode(), key=self._key, digest_size=16).hexdigest()
        except Exception:
            return None

    def emit(
        self, mode: str, path: str, stage: str, outcome: str, reason: str, *,
        key: GroupKey | None = None, candidate_id: str | None = None, decision_id: str | None = None,
        conversation_id: str | None = None, flow_id: str | None = None, phase: str | None = None,
        timings_ms: Mapping[str, float] | None = None,
    ) -> None:
        try:
            labels = self._labels(mode, path, stage, outcome, reason)
            if labels is None:
                return
            fields = {
                name: value for name, value in (
                    ("candidate_id", candidate_id), ("decision_id", decision_id), ("conversation_id", conversation_id),
                    ("flow_id", flow_id or candidate_id or decision_id),
                ) if _identifier(value, 32)
            }
            if key is not None:
                ref = self._chat_ref(key)
                if _identifier(ref, 16):
                    fields["chat_ref"] = ref
            if phase in PHASES:
                fields["phase"] = phase
            timings = {
                name: round(value, 3) for name, value in (timings_ms or {}).items()
                if name in TIMINGS and type(value) in (int, float) and isfinite(value) and 0 <= value
            }
            if timings:
                fields["timings_ms"] = timings
            self._write(labels, fields)
        except Exception:
            # The sink, clock and formatters are outside participation decisions.
            return

    def count(self, mode: str, path: str, stage: str, outcome: str, reason: str) -> None:
        try:
            if stage not in _AGGREGATE_STAGES or (labels := self._labels(mode, path, stage, outcome, reason)) is None:
                return
            now = self._clock()
            if self._started_at is not None and (
                now - self._started_at >= 15 or len(self._counts) >= _MAX_AGGREGATE_CELLS
                or self._counts.get(labels, 0) >= _MAX_COUNT
            ):
                self.flush()
            if self._started_at is None:
                self._started_at = now
                self._since_ts = self._wall()
            self._counts[labels] = self._counts.get(labels, 0) + 1
        except Exception:
            return

    def flush(self) -> None:
        counts, self._counts = self._counts, {}
        since_ts, self._since_ts = self._since_ts, None
        self._started_at = None
        for labels, count in counts.items():
            try:
                self._write(labels, {"count": count, "since_ts": since_ts})
            except Exception:
                continue

    @staticmethod
    def _labels(mode: str, path: str, stage: str, outcome: str, reason: str) -> tuple[str, str, str, str, str] | None:
        if mode not in MODES or path not in PATHS or outcome not in STAGE_OUTCOMES.get(stage, ()):
            return None
        return mode, path, stage, outcome, reason if reason in REASONS else "unknown"

    def _write(self, labels: tuple[str, str, str, str, str], fields: dict) -> None:
        mode, path, stage, outcome, reason = labels
        self._seq += 1
        self._sink(PREFIX + dumps({
            "version": VERSION, "session": self._session, "seq": self._seq, "ts": self._wall(),
            "mode": mode, "path": path, "stage": stage, "outcome": outcome, "reason": reason, **fields,
        }, ensure_ascii=True, separators=(",", ":"), allow_nan=False))
