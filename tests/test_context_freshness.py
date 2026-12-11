import json
from dataclasses import replace
from weakref import ref

import pytest

from chatbot.context_delta import (
    MAX_CONTEXT_CHANGES, ChangeKind, ContextChange, ContextPoint, DeltaStatus, build_context_delta,
)
from chatbot.context_freshness import (
    CandidateKind, ContextResolution, FreshnessAction, FreshnessCandidate, FreshnessChecks, FreshnessStage,
    ModelInput, ModelProjection, RecheckState, evaluate_context_freshness,
)
from chatbot.continuation import ContinuationAnchor
from chatbot.conversation_decision import CONVERSATION_DECISION_PROMPT, build_conversation_context
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupContextSnapshot, GroupKey
from chatbot.observation_runtime import ObservationCandidate
from chatbot.perception import NormalizedMessage
from chatbot.social_decision import DecisionAction, DecisionConfig


GROUP = GroupKey("qq", "100", 200)
QUESTION = "我的通勤自行车后轮漏气，怎么判断是气门还是内胎？"
CHECKS = FreshnessChecks(2.0, True, True, False, True, DecisionAction.RESPOND, True, 1.0)


def message(message_id, text, *, key=GROUP, sender_id=300, reply_to=None, mentions=(), segments=("text",)):
    return NormalizedMessage(
        key.platform, key.bot_id, "group", key.chat_id, sender_id, message_id,
        text, mentions, reply_to, segments, 1000 + message_id,
    )


def point(*messages, revision=10, cursor=0, key=GROUP, run="run", instance="instance"):
    return ContextPoint(GroupContextSnapshot(key, messages, revision), run, instance, cursor)


@pytest.fixture
def original():
    return point(message(1, QUESTION))


def append(original, text="打足气后十分钟就软了", **fields):
    last_id = original.snapshot.messages[-1].message_id
    new_message = message(last_id + 1, text, **fields)
    return point(*original.snapshot.messages, new_message, revision=original.snapshot.revision + 7,
                 cursor=original.cursor + 1)


def candidate(original, *, kind=CandidateKind.ORDINARY, anchor=None, target_ids=(1,)):
    return FreshnessCandidate("candidate", kind, original, target_ids, 0.0, 20.0, 10.0, anchor)


def projection(point, state, *, decision_id=None, generation=False):
    targets = state.candidate.target_ids
    body = json.dumps([(entry.message_id, entry.text) for entry in point.snapshot.messages], ensure_ascii=False)
    return ModelProjection(
        state.candidate.candidate_id, decision_id or f"decision-{state.attempts_used}", state.attempts_used, point,
        ModelInput("classify", body), tuple((f"m{index}", target) for index, target in enumerate(targets, start=1)),
        tuple(entry.message_id for entry in point.snapshot.messages if entry.message_id not in targets),
        ModelInput("generate with the validated target binding", body) if generation else None,
        state.candidate.anchor,
    )


def evaluate(original, current, *changes, stage=FreshnessStage.AFTER_CLASSIFICATION,
             state=None, checks=CHECKS, **overrides):
    state = state or RecheckState(candidate(original))
    generation = stage in (FreshnessStage.AFTER_GENERATION, FreshnessStage.BEFORE_SEND)
    kwargs = {
        "original_input": projection(original, state, generation=generation),
        "current_input": projection(current, state, generation=generation) if current is not None else None,
        "changes": changes,
        "source_verified": True,
    }
    return evaluate_context_freshness(state, current, stage, checks, **(kwargs | overrides))


def test_revision_gaps_between_groups_are_not_an_append_count(original):
    current = append(original)
    result = build_context_delta(original, current, (ContextChange(original, current, ChangeKind.APPEND),),
                                 source_verified=True)
    assert result.status is DeltaStatus.COMPLETE
    assert result.current.snapshot.revision - result.original.snapshot.revision == 7
    assert result.observed_added_ids == (2,)
    assert [message.message_id for message in result.verified_appends] == [2]
    assert not result.observed_removed_ids and not result.observed_replaced_ids


def test_snapshot_only_reports_endpoint_observations(original):
    other = message(2, "补充")
    current = point(other, revision=11, cursor=1)
    result = build_context_delta(original, current)
    assert result.status is DeltaStatus.SOURCE_UNVERIFIED
    assert (result.observed_added_ids, result.observed_removed_ids, result.observed_replaced_ids) == ((2,), (1,), ())
    assert not result.verified_kinds and not result.verified_appends


def test_similar_endpoints_cannot_hide_a_missing_or_destructive_intermediate_step(original):
    middle = append(original)
    current = point(original.snapshot.messages[0], revision=18, cursor=2)
    missing = evaluate(original, current)
    assert (missing.action, missing.reason) == (FreshnessAction.DROP, "chain_discontinuous")
    proven = evaluate(original, current, ContextChange(original, middle, ChangeKind.APPEND),
                      ContextChange(middle, current, ChangeKind.RECALL))
    assert (proven.action, proven.reason) == (FreshnessAction.DROP, "destructive_change")
    assert proven.delta.status is DeltaStatus.COMPLETE
    assert not proven.delta.observed_added_ids and [m.message_id for m in proven.delta.verified_appends] == [2]
    recall = proven.delta.verified_changes[1]
    assert recall.kind is ChangeKind.RECALL and recall.before is middle and recall.after is current


@pytest.mark.parametrize("stage", list(FreshnessStage))
@pytest.mark.parametrize("changed", [False, True], ids=["no-change", "verified-metadata"])
def test_only_attested_no_effect_keeps_the_result(original, stage, changed):
    current = point(*original.snapshot.messages, revision=99, cursor=1) if changed else original
    changes = (ContextChange(original, current, ChangeKind.METADATA),) if changed else ()
    result = evaluate(original, current, *changes, stage=stage)
    assert result.action is FreshnessAction.KEEP
    assert result.verified_point is current and result.next_recheck is None
    assert result.input_delta.targets_valid and not result.input_delta.classification_changed
    assert not hasattr(result, "send_allowed")


def test_equal_snapshots_without_evidence_are_still_unknown(original):
    result = evaluate(original, original, source_verified=False)
    assert (result.action, result.reason) == (FreshnessAction.DROP, "source_unverified")


def test_unrelated_group_and_duplicate_do_not_change_the_local_delta(original):
    store = GroupContextManager(GroupContextConfig(enabled=True))
    target = original.snapshot.messages[0]
    assert store.append(target)
    before = ContextPoint(store.snapshot(GROUP), "run", "instance", 0)
    assert store.append(message(2, "另一群的问题", key=replace(GROUP, chat_id=201)))
    assert not store.append(target)
    after = replace(before, snapshot=store.snapshot(GROUP))
    assert evaluate(before, after).action is FreshnessAction.KEEP


@pytest.mark.parametrize("text", [
    "下周学校放假", "打足气后十分钟就软了", "我也遇到过", "确定是无内胎车胎",
    "已经换了气门芯，问题解决了", "其实没有漏气", "换个话题，我要问周末火车",
], ids=["unrelated", "same-topic", "ack", "important", "solved", "negated", "topic-switch"])
def test_unclassified_text_needs_recheck_before_generation_and_is_dropped_after(original, text):
    current = append(original, text)
    change = ContextChange(original, current, ChangeKind.APPEND)
    for stage in (FreshnessStage.AFTER_CLASSIFICATION, FreshnessStage.BEFORE_GENERATION):
        result = evaluate(original, current, change, stage=stage)
        assert (result.action, result.reason) == (FreshnessAction.RECHECK, "new_messages_before_generation")
        assert result.input_delta.classification_changed and result.input_delta.appends_projected
        assert result.verified_point is None and result.next_recheck.recheck_at is current
    for stage in (FreshnessStage.AFTER_GENERATION, FreshnessStage.BEFORE_SEND):
        result = evaluate(original, current, change, stage=stage)
        assert (result.action, result.reason) == (FreshnessAction.DROP, "new_messages_after_generation")


@pytest.mark.parametrize("fields", [
    {"reply_to": 1}, {"mentions": ("100",)}, {"segments": ("text", "image")},
], ids=["quoted-ack", "mentioned", "media"])
def test_structured_appends_are_outside_initial_recheck_contract(original, fields):
    current = append(original, "我也遇到过", **fields)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND))
    assert (result.action, result.reason) == (FreshnessAction.DROP, "unsupported_append")


def test_clipped_append_cannot_keep_or_recheck_old_model_input(original):
    current = append(original)
    state = RecheckState(candidate(original))
    old_input = projection(original, state)
    clipped_input = replace(old_input, point=current)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND),
                      state=state, original_input=old_input, current_input=clipped_input)
    assert result.reason == "append_not_projected" and result.action is FreshnessAction.DROP
    assert not result.input_delta.classification_changed and not result.input_delta.appends_projected


@pytest.mark.parametrize(("kind", "text", "expected"), [
    (ChangeKind.CORRECTION, "并没有漏气", "target_invalid"),
    (ChangeKind.RECALL, None, "target_invalid"),
    (ChangeKind.UNKNOWN, "无法确定", "change_unverifiable"),
    (ChangeKind.TRUNCATED, "被截断的补充", "change_unverifiable"),
])
def test_confirmed_target_mutations_and_unknown_changes_drop(kind, text, expected):
    background = message(2, "备用工具在家")
    original = point(message(1, QUESTION), background)
    current = point(*(message(1, text), background) if text is not None else (background,), revision=11, cursor=1)
    result = evaluate(original, current, ContextChange(original, current, kind))
    assert (result.action, result.reason) == (FreshnessAction.DROP, expected)
    if kind is ChangeKind.CORRECTION:
        assert result.delta.observed_replaced_ids == (1,)
    if kind is ChangeKind.RECALL:
        assert result.delta.observed_removed_ids == (1,)


@pytest.mark.parametrize("kind", [ChangeKind.EXPIRY, ChangeKind.CAPACITY])
@pytest.mark.parametrize("target_first", [False, True], ids=["background-lost", "target-lost"])
def test_expiry_and_capacity_from_the_real_group_store(kind, target_first):
    now = 0.0
    store = GroupContextManager(GroupContextConfig(enabled=True, max_messages=2, message_ttl=5),
                                clock=lambda: now)
    messages = [message(1, QUESTION), message(2, "备用工具在家")]
    if not target_first:
        messages.reverse()
    assert store.append(messages[0])
    now = 1.0
    assert store.append(messages[1])
    original = ContextPoint(store.snapshot(GROUP), "run", "instance", 0)
    if kind is ChangeKind.EXPIRY:
        now = 5.0
    else:
        assert store.append(message(3, "重要补充"))
    latest = ContextPoint(store.snapshot(GROUP), "run", "instance", 1)
    delta = build_context_delta(original, latest, (ContextChange(original, latest, kind),), source_verified=True)
    assert delta.status is DeltaStatus.COMPLETE and delta.observed_removed_ids == (messages[0].message_id,)
    assert delta.observed_added_ids == ((3,) if kind is ChangeKind.CAPACITY else ())
    result = evaluate(original, latest, ContextChange(original, latest, kind))
    assert result.action is FreshnessAction.DROP
    assert result.reason == ("target_invalid" if target_first else "dependency_invalid")


@pytest.mark.parametrize("change_type", ["classification", "generation", "alias", "dependency", "missing-generation"])
def test_model_payload_and_bindings_cannot_change_under_metadata(original, change_type):
    current = point(*original.snapshot.messages, revision=11, cursor=1)
    state = RecheckState(candidate(original))
    before = projection(original, state, generation=True)
    after = replace(before, point=current)
    mutations = {
        "classification": {"classification": replace(after.classification, system="different system")},
        "generation": {"generation": replace(after.generation, user="different user")},
        "alias": {"target_bindings": (("m2", 1),)},
        "dependency": {"dependency_ids": (1,)},
        "missing-generation": {"generation": None},
    }
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.METADATA),
                      stage=FreshnessStage.BEFORE_SEND, state=state,
                      original_input=before, current_input=replace(after, **mutations[change_type]))
    assert result.action is FreshnessAction.DROP
    assert result.reason == ("projection_unverified" if change_type == "missing-generation" else "model_input_changed")


def test_removing_a_required_reference_drops_even_while_target_survives():
    original = point(message(2, "之前的症状"), message(1, QUESTION, reply_to=2))
    current = point(original.snapshot.messages[1], revision=11, cursor=1)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.RECALL))
    assert result.action is FreshnessAction.DROP and result.reason == "dependency_invalid"
    assert result.input_delta.targets_valid and not result.input_delta.required_dependencies_valid


@pytest.mark.parametrize(("changes", "reason"), [
    ({"authorized": False}, "unauthorized"),
    ({"explicit_pending": True}, "explicit_task"),
    ({"current_job": False}, "constraints_rejected"),
    ({"constraints_allowed": False}, "constraints_rejected"),
    ({"now": 20.0}, "candidate_expired"),
    ({"now": 10.0}, "classification_expired"),
    ({"decision": DecisionAction.SILENT}, "decision_unusable"),
    ({"decision": None}, "decision_unusable"),
    ({"resolution": ContextResolution.RESOLVED}, "context_resolved"),
    ({"resolution": ContextResolution.SUPERSEDED}, "context_superseded"),
    ({"classification_available": False}, "classification_budget"),
    ({"now": 9.0}, "insufficient_recheck_time"),
    ({"min_recheck_seconds": None}, "insufficient_recheck_time"),
    ({"now": float("nan")}, "invalid_input"),
    ({"authorized": 1}, "invalid_input"),
])
def test_recheck_preserves_hard_guards_and_absolute_deadlines(original, changes, reason):
    current = append(original)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND),
                      checks=replace(CHECKS, **changes))
    assert (result.action, result.reason, result.next_recheck) == (FreshnessAction.DROP, reason, None)


@pytest.mark.parametrize(("now", "valid", "reason"), [
    (3.0, True, "continuation_expired"), (2.0, False, "continuation_unavailable"), (2.0, True, "strict_path"),
])
def test_continuation_window_and_no_recheck_for_p4(original, now, valid, reason):
    current = append(original)
    anchor = ContinuationAnchor("conversation", 1, 0.0, 0.0, 3.0, 60.0, 10, "已投递回复", frozenset({300}), 0)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND),
                      state=RecheckState(candidate(original, kind=CandidateKind.CONTINUATION, anchor=anchor)),
                      checks=replace(CHECKS, now=now, continuation_valid=valid))
    assert (result.action, result.reason) == (FreshnessAction.DROP, reason)


def test_legacy_open_request_does_not_gain_recheck(original):
    current = append(original)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND),
                      state=RecheckState(candidate(original, kind=CandidateKind.OPEN_REQUEST)))
    assert (result.action, result.reason) == (FreshnessAction.DROP, "strict_path")


def test_only_fresh_decision_can_follow_the_one_recheck(original):
    current = append(original)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND))
    state = result.next_recheck
    assert state is not None and state.attempts_used == 1 and state.candidate.original is original
    assert (state.candidate.created_at, state.candidate.classification_deadline, state.candidate.deadline) == (0, 10, 20)
    old_result = projection(current, state, decision_id=state.superseded_decision_id)
    assert evaluate(current, current, state=state, original_input=old_result,
                    current_input=old_result).reason == "projection_unverified"
    assert evaluate(current, current, state=state).action is FreshnessAction.KEEP
    assert evaluate(current, current, state=state, stage=FreshnessStage.BEFORE_SEND).action is FreshnessAction.KEEP
    assert evaluate(current, current, state=state, checks=replace(CHECKS, decision=DecisionAction.SILENT)).reason == (
        "decision_unusable"
    )
    newer = append(current)
    next_result = evaluate(current, newer, ContextChange(current, newer, ChangeKind.APPEND), state=state)
    assert (next_result.action, next_result.reason, next_result.next_recheck) == (
        FreshnessAction.DROP, "recheck_exhausted", None,
    )


def test_final_checkpoint_rechecks_latest_observed_state(original):
    ready = evaluate(original, original, stage=FreshnessStage.AFTER_GENERATION)
    current = append(original)
    at_admit = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND),
                        stage=FreshnessStage.BEFORE_SEND)
    assert ready.action is FreshnessAction.KEEP and ready.verified_point is original
    assert at_admit.action is FreshnessAction.DROP and at_admit.verified_point is None


@pytest.mark.parametrize("scope", ["group", "bot", "run", "instance"])
def test_different_scopes_cannot_supply_continuity(original, scope):
    key = replace(GROUP, chat_id=201) if scope == "group" else (
        replace(GROUP, bot_id="101") if scope == "bot" else GROUP
    )
    current = point(message(1, QUESTION, key=key), key=key, run="new" if scope == "run" else "run",
                    instance="new" if scope == "instance" else "instance", revision=11, cursor=1)
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.METADATA))
    assert (result.action, result.reason) == (FreshnessAction.DROP, "scope_mismatch")
    assert not result.delta.observed_added_ids and not result.delta.observed_removed_ids


@pytest.mark.parametrize("issue", ["cursor", "false-metadata", "foreign-link", "cloned-target", "malformed"])
def test_each_link_must_match_snapshot_identity_and_declared_change(original, issue):
    current = append(original)
    before, after, kind = original, current, ChangeKind.APPEND
    if issue == "cursor":
        after = current = replace(current, cursor=2)
    elif issue == "false-metadata":
        kind = ChangeKind.METADATA
    elif issue == "foreign-link":
        before = replace(original, run_id="unrelated")
    elif issue == "cloned-target":
        after = current = point(replace(original.snapshot.messages[0]), current.snapshot.messages[1],
                                revision=17, cursor=1)
    else:
        after = replace(current, cursor=True)
    result = evaluate(original, current, ContextChange(before, after, kind))
    assert result.action is FreshnessAction.DROP
    assert result.reason == ("chain_discontinuous" if issue in ("cursor", "foreign-link") else "invalid_change")


def test_verified_history_is_bounded_by_operations(original):
    current = original
    changes = []
    for cursor in range(1, MAX_CONTEXT_CHANGES + 2):
        latest = point(*original.snapshot.messages, revision=10 + cursor, cursor=cursor)
        changes.append(ContextChange(current, latest, ChangeKind.METADATA))
        current = latest
    allowed = evaluate(original, changes[-2].after, *changes[:-1])
    rejected = evaluate(original, current, *changes)
    assert allowed.action is FreshnessAction.KEEP
    assert (rejected.action, rejected.reason) == (FreshnessAction.DROP, "capacity_exceeded")


@pytest.mark.parametrize("bad_projection", ["other-point", "other-candidate", "other-decision", "invalid-utf8", "missing"])
def test_bad_or_cross_bound_projection_drops(original, bad_projection):
    state = RecheckState(candidate(original))
    valid = projection(original, state)
    options = {
        "other-point": replace(valid, point=replace(original)),
        "other-candidate": replace(valid, candidate_id="other"),
        "other-decision": replace(valid, decision_id="other"),
        "invalid-utf8": replace(valid, classification=ModelInput("system", "\ud800")),
        "missing": None,
    }
    result = evaluate(original, original, state=state, current_input=options[bad_projection])
    assert (result.action, result.reason) == (FreshnessAction.DROP, "projection_unverified")


def test_missing_and_malformed_snapshot_fail_closed(original):
    assert evaluate(original, None).reason == "snapshot_unavailable"
    malformed = point(original.snapshot.messages[0], original.snapshot.messages[0], revision=11, cursor=1)
    assert evaluate(original, malformed).reason == "invalid_snapshot"
    wrong_chat_type = point(replace(original.snapshot.messages[0], chat_id=float(GROUP.chat_id)))
    assert evaluate(original, wrong_chat_type).reason == "invalid_snapshot"
    assert evaluate(original, original, changes=[]).reason == "invalid_change"


def test_real_conversation_projection_is_compared_verbatim(original):
    state = RecheckState(candidate(original))
    current = append(original)
    target = original.snapshot.messages[0]
    observation = ObservationCandidate("candidate", GROUP, (1,), 10, 1, 0.0, 0.0, _trigger_refs=(ref(target),))
    before = build_conversation_context(original.snapshot, observation, DecisionConfig())
    after = build_conversation_context(current.snapshot, observation, DecisionConfig())
    projections = [
        replace(projection(checkpoint, state),
                classification=ModelInput(CONVERSATION_DECISION_PROMPT, packed.context.payload))
        for checkpoint, packed in ((original, before), (current, after))
    ]
    result = evaluate(original, current, ContextChange(original, current, ChangeKind.APPEND), state=state,
                      original_input=projections[0], current_input=projections[1])
    assert result.action is FreshnessAction.RECHECK and result.input_delta.classification_changed
    assert QUESTION not in repr(result) and QUESTION not in repr(projections[0])
