import asyncio
from dataclasses import replace
from gc import collect
from weakref import ref

import pytest

from chatbot.context_delta import ChangeKind, DeltaStatus
from chatbot.context_journal import ContextChangeJournal
from chatbot.group_context import GroupContextConfig, GroupContextManager

from test_conversation_action_runtime import FakeClock, GROUP, OTHER_BOT, SECOND, Scenario
from test_social_action_runtime import finish
from test_context_freshness import message


def store_with_journal(*, journal=None, on_event=None, **settings):
    clock = FakeClock()
    journal = journal if journal is not None else ContextChangeJournal()
    store = GroupContextManager(GroupContextConfig(enabled=True, **settings), clock=clock, journal=journal, on_event=on_event)
    return store, journal, clock


def test_record_is_committed_before_event_callback_and_other_groups_skip_only_global_revision():
    observed = []

    def on_event(event):
        point = journal.checkpoint(event.key, clock())
        observed.append((event.revision, point.snapshot.revision, point.cursor))

    store, journal, clock = store_with_journal(on_event=on_event)
    assert store.append(message(1, "first", key=GROUP))
    original = journal.checkpoint(GROUP, clock())
    assert store.append(message(2, "elsewhere", key=SECOND))
    assert store.append(message(3, "third", key=GROUP))
    evidence = journal.evidence(original, clock())
    assert evidence.local_status is DeltaStatus.COMPLETE and not evidence.platform_verified
    assert [change.kind for change in evidence.changes] == [ChangeKind.APPEND]
    assert observed == [(1, 1, 0), (2, 2, 0), (3, 3, 1)]
    assert evidence.current.snapshot == store.snapshot(GROUP)


def test_exact_duplicates_and_invalid_events_do_not_create_an_operation():
    store, journal, clock = store_with_journal()
    first = message(1, "first", key=GROUP)
    assert store.append(first)
    original = journal.checkpoint(GROUP, clock())
    store.observe_duplicate(replace(first))
    assert not store.append(replace(first))
    assert not store.append(replace(first, sender_id=-1))
    evidence = journal.evidence(original, clock())
    assert evidence.local_status is DeltaStatus.COMPLETE and evidence.changes == ()


@pytest.mark.parametrize("ingress", ["dedup", "cache"])
def test_same_id_conflict_ends_evidence_without_editing_d2(ingress):
    store, journal, clock = store_with_journal()
    first = message(1, "original", key=GROUP)
    assert store.append(first)
    original = journal.checkpoint(GROUP, clock())
    changed = replace(first, text="changed")
    if ingress == "dedup":
        store.observe_duplicate(changed)
    else:
        assert not store.append(changed)
    assert journal.evidence(original, clock()).local_status is DeltaStatus.SNAPSHOT_UNAVAILABLE
    assert store.snapshot(GROUP).messages[0] is first


@pytest.mark.parametrize(("mutation", "expected"), [("expire", ChangeKind.EXPIRY), ("append", ChangeKind.CAPACITY)])
def test_expiry_and_capacity_preserve_the_actual_mutation_in_one_revision(mutation, expected):
    store, journal, clock = store_with_journal(max_messages=2, message_ttl=5)
    assert store.append(message(1, "first", key=GROUP))
    clock.advance(1)
    assert store.append(message(2, "second", key=GROUP))
    original = journal.checkpoint(GROUP, clock())
    if mutation == "expire":
        clock.advance(4)
        assert journal.checkpoint(GROUP, clock()) is None
        assert store.revision(GROUP) == original.snapshot.revision
        store.prune()
    else:
        assert store.append(message(3, "third", key=GROUP))
    evidence = journal.evidence(original, clock())
    [change] = evidence.changes
    assert evidence.local_status is DeltaStatus.COMPLETE and change.kind is expected
    assert change.after.snapshot.revision == change.before.snapshot.revision + 1
    assert [row.message_id for row in change.after.snapshot.messages] == ([2] if mutation == "expire" else [2, 3])


def test_journal_does_not_keep_evicted_text_alive():
    store, journal, clock = store_with_journal(max_messages=1)
    first = message(1, "expired data", key=GROUP)
    weak = ref(first)
    assert store.append(first)
    assert store.append(message(2, "latest", key=GROUP))
    del first
    collect()
    assert weak() is None and journal.checkpoint(GROUP, clock()) is not None


def test_ambiguous_intermediate_loss_and_ring_overflow_are_incomplete():
    store, journal, clock = store_with_journal(journal=ContextChangeJournal(max_changes=2), max_messages=1)
    assert store.append(message(1, "similar", key=GROUP))
    original = journal.checkpoint(GROUP, clock())
    assert store.append(message(2, "transient", key=GROUP))
    assert store.append(message(1, "similar", key=GROUP))
    collect()
    assert journal.evidence(original, clock()).local_status is DeltaStatus.CHAIN_DISCONTINUOUS
    assert store.append(message(3, "latest", key=GROUP))
    assert journal.evidence(original, clock()).local_status is DeltaStatus.CHAIN_DISCONTINUOUS


@pytest.mark.parametrize("boundary", ["bot-connection", "recall", "capacity", "clear", "new-run"])
def test_boundaries_prevent_cross_incarnation_reconstruction(boundary):
    store, journal, clock = store_with_journal(max_groups=1)
    assert store.append(message(1, "before", key=GROUP))
    original = journal.checkpoint(GROUP, clock())
    if boundary == "bot-connection":
        journal.boundary(GROUP.bot_id)
    elif boundary == "recall":
        journal.boundary(GROUP.bot_id, GROUP)
    elif boundary == "capacity":
        assert store.append(message(2, "other group", key=SECOND))
    elif boundary == "clear":
        store.clear(GROUP)
    else:
        store, journal, clock = store_with_journal()
    assert store.append(message(3, "after", key=GROUP))
    assert journal.evidence(original, clock()).local_status is DeltaStatus.SCOPE_MISMATCH


def test_bot_boundary_does_not_cross_bot_scope():
    store, journal, clock = store_with_journal()
    assert store.append(message(1, "first", key=GROUP))
    assert store.append(message(1, "other bot", key=OTHER_BOT))
    original = journal.checkpoint(OTHER_BOT, clock())
    journal.boundary(GROUP.bot_id)
    assert journal.checkpoint(GROUP, clock()) is None
    assert journal.evidence(original, clock()).local_status is DeltaStatus.COMPLETE


def test_collector_failure_preserves_cache_and_discards_partial_evidence(monkeypatch):
    store, journal, clock = store_with_journal()
    assert store.append(message(1, "initial", key=GROUP))

    def broken_record(*_):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(journal, "record", broken_record)
    assert store.append(message(2, "accepted", key=GROUP))
    assert journal.checkpoint(GROUP, clock()) is None
    assert store.revision(GROUP) == 2 and store.snapshot(GROUP).messages[-1].message_id == 2


@pytest.mark.asyncio
async def test_concurrent_ingress_tasks_commit_serial_checkpoints():
    store, journal, clock = store_with_journal()
    assert store.append(message(1, "original", key=GROUP))
    original = journal.checkpoint(GROUP, clock())

    async def ingest(message_id):
        await asyncio.sleep(0)
        assert store.append(message(message_id, "concurrent", key=GROUP))
        assert journal.checkpoint(GROUP, clock()).snapshot == store.snapshot(GROUP)

    await asyncio.gather(*(ingest(item) for item in range(2, 8)))
    evidence = journal.evidence(original, clock())
    assert evidence.local_status is DeltaStatus.COMPLETE
    assert [step.after.cursor for step in evidence.changes] == list(range(1, 7))


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "verified", "expected"), [
    ("metadata", True, "keep"), ("append", True, "recheck"), ("append", False, "drop"),
])
async def test_shadow_can_disagree_with_strict_drop_but_never_admit_another_call(change, verified, expected):
    setup = Scenario(freshness_fixture=verified)
    try:
        setup.classification.step.pause()
        task = setup.offer(replace(setup.candidate(), candidate_id="f" * 32))
        await setup.classification.step.wait()
        if change == "append":
            setup.add("synthetic-input-marker")
        else:
            snapshot = setup.context.snapshot(GROUP)
            setup.journal.record(GROUP, "metadata", replace(snapshot, revision=snapshot.revision + 1), 600)
            setup.runtime.context_changed(GROUP)
        setup.classification.step.resume.set()
        await finish(task)
        [row] = setup.freshness_records
        assert (row["action"], row["strict_reason"], row["local_evidence"]) == (expected, "revision_changed", "complete")
        assert row["potential_recheck"] == (expected == "recheck")
        assert setup.decisions[-1].status == "stale_context"
        assert len(setup.classification.requests) == 1 and not setup.reply.requests and not setup.sends
        assert "synthetic-input-marker" not in str(row)
    finally:
        await setup.runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["evaluation-error", "new-revision"])
async def test_shadow_errors_and_a_second_change_stay_out_of_production_decisions(monkeypatch, failure):
    setup = Scenario(freshness_fixture=True)
    evaluate = setup.journal.evidence

    def unstable_evidence(original, now):
        if failure == "evaluation-error":
            raise RuntimeError("private diagnostic")
        result = evaluate(original, now)
        setup.add("revision during evaluation", notify=False)
        return result

    try:
        monkeypatch.setattr(setup.journal, "evidence", unstable_evidence)
        setup.classification.step.pause()
        task = setup.offer(replace(setup.candidate(), candidate_id="f" * 32))
        await setup.classification.step.wait()
        setup.add("invalidate production candidate first")
        setup.classification.step.resume.set()
        await finish(task)
        [row] = setup.freshness_records
        assert row["reason"] == ("shadow_error" if failure == "evaluation-error" else "evidence_changed")
        assert row["action"] == "drop" and "private diagnostic" not in str(row)
        assert setup.decisions[-1].status == "stale_context"
        assert len(setup.classification.requests) == 1 and not setup.reply.requests and not setup.sends
    finally:
        await setup.runtime.aclose()
