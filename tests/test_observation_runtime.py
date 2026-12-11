from collections.abc import Callable
from dataclasses import FrozenInstanceError, dataclass, replace
from functools import partial
from gc import collect
from weakref import ref

import pytest

from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.observation_config import ObservationConfig, ObservationPlan, ObservationTiming
from chatbot.observation_runtime import ObservationScheduler
from chatbot.perception import NormalizedMessage
from chatbot.social_gate import SocialGate, SocialGateConfig
from chatbot.social_activity import ActivityLevel, ActivitySnapshot
from chatbot.social_policy import ParticipationProfile, RuntimeTimingPolicy


GROUP = GroupKey("qq", "501", 601)
NEIGHBOUR = GroupKey("qq", "501", 602)
OTHER_BOT = GroupKey("qq", "502", 601)


@dataclass
class Timer:
    when: float
    callback: Callable[[], None]
    cancelled: bool = False
    fired: bool = False

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.fired = True
        self.callback()


class ManualLoop:
    def __init__(self):
        self.now = 0.0
        self.timers = []

    def time(self):
        return self.now

    def call_at(self, when, callback):
        timer = Timer(when, callback)
        self.timers.append(timer)
        return timer

    @property
    def pending(self):
        return [timer for timer in self.timers if not (timer.cancelled or timer.fired)]

    def advance_to(self, when):
        assert self.now <= when
        while (due := [timer for timer in self.pending if timer.when <= when]):
            timer = min(due, key=lambda item: item.when)
            self.now = max(self.now, timer.when)
            timer.fire()
        self.now = when


def message(message_id=1, *, key=GROUP, sender=701, text="今天的天气还不错", **changes):
    original = NormalizedMessage(
        key.platform, key.bot_id, "group", key.chat_id, sender, message_id, text,
        (), None, ("text",), 1700,
    )
    return replace(original, **changes)


class Runtime:
    def __init__(self, *, context=None, timing_policy=None, **settings):
        self.loop = ManualLoop()
        self.history = GroupContextManager(
            context or GroupContextConfig(enabled=True), clock=self.loop.time,
        )
        self.authorized = {GROUP, NEIGHBOUR, OTHER_BOT}
        self.conflicting = set()
        self.events = []
        config = ObservationConfig(**{
            "enabled": True, "group_allowlist": frozenset({GROUP.chat_id, NEIGHBOUR.chat_id}),
            **settings,
        })
        self.scheduler = ObservationScheduler(
            config, snapshot=partial(self.history.snapshot, touch=False), authorized=self.authorized.__contains__,
            conflicting=self.conflicting.__contains__, on_event=self.events.append, loop=self.loop,
            timing_policy=timing_policy,
        )

    @property
    def candidates(self):
        return [event.candidate for event in self.events if event.candidate is not None]

    def store(self, incoming):
        key = GroupKey(incoming.platform, incoming.bot_id, incoming.chat_id)
        assert self.history.append(incoming)
        return self.history.revision(key)

    def offer(self, message_id=1, *, truncated=False, other_bot=False, explicit_pending=False, **changes):
        incoming = message(message_id, **changes)
        revision = self.store(incoming)
        self.scheduler.offer(
            incoming, revision=revision, truncated=truncated, other_bot=other_bot, explicit_pending=explicit_pending,
        )
        return incoming, revision


def test_adaptive_batch_freezes_timing_and_recomputes_for_next_batch():
    level = ActivityLevel.MEDIUM
    calls = []

    def snapshot(key):
        calls.append(key)
        return ActivitySnapshot(level=level, fallback_reason=None, level_reason="medium_threshold")

    runtime = Runtime(
        quiet_seconds=4, max_wait_seconds=8, min_messages=1, cooldown_seconds=1,
        timing_policy=lambda key: policy(key),
    )
    policy = RuntimeTimingPolicy({GROUP.chat_id: ParticipationProfile.SOCIAL}, runtime.scheduler.config, snapshot)
    runtime.offer(1)
    first = runtime.events[-1]
    level = ActivityLevel.HIGH
    for now, message_id in ((1.0, 2), (2.0, 3)):
        runtime.loop.advance_to(now)
        runtime.offer(message_id)
    runtime.loop.advance_to(3.5)
    completed = runtime.events[-1]
    assert calls == [GROUP]
    assert completed.candidate is not None and completed.reason == "quiet"
    assert completed.batch_id == first.batch_id
    assert completed.plan is first.plan and completed.plan.timing.min_messages == 3

    runtime.loop.advance_to(23.499)
    runtime.offer(4)
    assert runtime.events[-1].reason == "cooldown"
    runtime.loop.advance_to(23.5)
    runtime.offer(5)
    second = runtime.events[-1]
    assert second.batch_id != first.batch_id
    assert second.plan.timing.min_messages == 6 and second.plan.timing.max_wait_seconds == 5
    for message_id, advance in enumerate((0.8, 1.6, 2.4, 3.2, 4.0, 4.8), start=6):
        runtime.loop.advance_to(23.5 + advance)
        runtime.offer(message_id)
    runtime.loop.advance_to(28.5)
    assert calls == [GROUP, GROUP, GROUP]
    assert runtime.events[-1].reason == "deadline"
    assert runtime.events[-1].batch_id == second.batch_id
    assert runtime.candidates[-1].created_at == 28.5


def test_adaptive_resolution_respects_authorization_explicit_priority_and_direct_address():
    calls = []
    runtime = Runtime(
        min_messages=1, address_aliases=frozenset({"小热"}),
        timing_policy=lambda key: calls.append(key),
    )
    runtime.authorized.remove(GROUP)
    runtime.offer(1)
    assert runtime.events[-1].reason == "unauthorized" and not calls
    runtime.authorized.add(GROUP)
    runtime.offer(2, explicit_pending=True)
    assert runtime.events[-1].reason == "explicit_task" and not calls
    runtime.offer(3)
    release = runtime.scheduler.begin_explicit(GROUP)
    assert runtime.events[-1].reason == "explicit_task"
    release()
    runtime.offer(4, text="小热，你在吗？")
    assert calls == [GROUP] and runtime.events[-1].reason == "addressed_to_bot"


@pytest.mark.parametrize("invalid", [True, False])
def test_scheduler_falls_back_when_timing_resolver_breaks(invalid):
    def resolve(_key):
        if invalid:
            return ObservationPlan(replace(fixed, max_wait_seconds=60), None, None, "bad", True)
        raise RuntimeError("private resolver exception")

    runtime = Runtime(min_messages=1, timing_policy=resolve)
    fixed = ObservationTiming.from_config(runtime.scheduler.config)
    runtime.offer()
    assert runtime.events[-1].plan == ObservationPlan(fixed, None, None, "policy_error")
    runtime.loop.advance_to(fixed.quiet_seconds)
    assert runtime.candidates[0].created_at == fixed.quiet_seconds


@pytest.mark.parametrize("condition", ["disabled", "new_allowlist_missing", "existing_allowlist_missing"])
def test_requires_all_local_authorizations_before_observation(condition):
    settings = {"min_messages": 1}
    if condition == "disabled":
        settings["enabled"] = False
    elif condition == "new_allowlist_missing":
        settings["group_allowlist"] = frozenset()
    runtime = Runtime(**settings)
    if condition == "existing_allowlist_missing":
        runtime.authorized.clear()

    runtime.offer()
    runtime.loop.advance_to(20)

    assert not runtime.loop.timers
    assert not runtime.candidates


def test_direct_address_can_close_an_ordinary_batch_without_the_minimum_or_wait():
    runtime = Runtime(address_aliases=frozenset({"小热"}), min_messages=3)
    runtime.offer(1)
    [timer] = runtime.loop.pending
    runtime.offer(2, text="我要小热回答我")

    [candidate] = runtime.candidates
    assert runtime.events[-1].reason == "addressed_to_bot"
    assert candidate.trigger_message_ids == (1, 2) and candidate.addressed_message_id == 2
    assert timer.cancelled and not runtime.loop.pending
    timer.fire()
    runtime.offer(3, text="今天天气不错")
    assert runtime.events[-1].reason == "cooldown" and runtime.candidates == [candidate]


@pytest.mark.parametrize(("quota", "reason"), [
    ("max_per_group_hour", "group_rate_limited"), ("max_global_hour", "global_rate_limited"),
])
def test_direct_address_skips_the_observation_cooldown_and_uses_shared_quota(quota, reason):
    runtime = Runtime(address_aliases=frozenset({"小热"}), min_messages=1, **{quota: 2})
    runtime.offer(1)
    runtime.loop.advance_to(2)
    runtime.offer(2, text="- 小热")
    ordinary, direct = runtime.candidates
    assert ordinary.addressed_message_id is None and direct.addressed_message_id == 2
    assert direct.created_at < ordinary.created_at + runtime.scheduler.config.cooldown_seconds
    runtime.offer(3, text="小热，你在吗？")
    assert runtime.events[-1].reason == reason and runtime.candidates == [ordinary, direct]


@pytest.mark.parametrize(("changes", "options", "reason"), [
    ({}, {}, "unauthorized"),
    ({"reply_to": 99}, {}, "not_plain_text"),
    ({}, {"other_bot": True}, "other_bot"),
    ({}, {"truncated": True}, "truncated"),
])
def test_direct_address_still_obeys_observation_admission(changes, options, reason):
    runtime = Runtime(address_aliases=frozenset({"小热"}))
    if reason == "unauthorized":
        runtime.authorized.clear()
    runtime.offer(text="小热", **changes, **options)

    assert not runtime.candidates and not runtime.loop.pending
    assert runtime.events[-1].reason == reason


@pytest.mark.parametrize(("changes", "options"), [
    ({"chat_type": "private"}, {}),
    ({"sender": 501}, {}),
    ({"text": " /agent 保密测试正文"}, {}),
    ({"mentions": ("501",), "segment_types": ("text", "at")}, {}),
    ({"reply_to": 4}, {}),
    ({"segment_types": ("text", "reply")}, {}),
    ({"segment_types": ("text", "image")}, {}),
    ({"text": "  \n\t"}, {}),
    ({"text": ""}, {}),
    ({"text": "正文\x00非法控制符"}, {}),
    ({"text": "正文\ud800非法代理码"}, {}),
    ({}, {"truncated": True}),
    ({}, {"other_bot": True}),
])
def test_excluded_messages_never_open_observation(changes, options):
    runtime = Runtime(min_messages=1)
    incoming = message(**changes)
    if incoming.chat_type == "group":
        revision = runtime.store(incoming)
    else:
        revision = 1
    runtime.scheduler.offer(incoming, revision=revision, **options)
    runtime.loop.advance_to(20)

    assert not runtime.loop.timers
    assert not runtime.candidates


@pytest.mark.parametrize("text", ["有没有人知道附近的书店？", "谁能帮我检查这个句子？", "有人会写这个字吗？"])
def test_existing_open_request_cannot_fall_back_to_observation(text):
    runtime = Runtime(min_messages=1)
    runtime.offer(text=text)
    runtime.loop.advance_to(20)

    assert not runtime.loop.timers
    assert not runtime.candidates


def test_same_group_messages_and_distinct_speakers_share_one_immutable_candidate():
    runtime = Runtime()
    runtime.offer(1, sender=701, text="观测正文一")
    runtime.loop.advance_to(0.2)
    runtime.offer(2, sender=702, text="观测正文二")
    runtime.loop.advance_to(0.4)
    _, revision = runtime.offer(3, sender=701, text="观测正文三")
    runtime.loop.advance_to(1.89)
    assert not runtime.candidates

    runtime.loop.advance_to(1.9)

    [candidate] = runtime.candidates
    assert candidate.group_key == GROUP
    assert candidate.candidate_type == "general_conversation"
    assert candidate.trigger_message_ids == (1, 2, 3)
    assert candidate.message_count == 3
    assert candidate.distinct_speaker_count == 2
    assert candidate.context_revision == revision
    assert candidate.batch_started_at == 0
    assert candidate.created_at == pytest.approx(1.9)
    assert "观测正文" not in repr(candidate)
    with pytest.raises(FrozenInstanceError):
        candidate.context_revision = 9
    runtime.loop.advance_to(20)
    assert runtime.candidates == [candidate]
    assert not runtime.loop.pending


def test_same_speaker_messages_can_form_candidate_and_duplicates_cannot_raise_count():
    runtime = Runtime(min_messages=2)
    original, revision = runtime.offer(1)
    runtime.scheduler.offer(original, revision=revision)
    assert not runtime.candidates
    runtime.offer(2)
    runtime.loop.advance_to(1.5)

    [candidate] = runtime.candidates
    assert candidate.trigger_message_ids == (1, 2)
    assert candidate.distinct_speaker_count == 1


def test_explicit_task_already_in_flight_prevents_opening_observation():
    runtime = Runtime(min_messages=1)
    runtime.conflicting.add(GROUP)
    runtime.offer()
    runtime.loop.advance_to(10)

    assert not runtime.candidates
    assert not runtime.loop.timers


def test_explicit_routes_hold_observation_until_all_same_group_work_exits():
    runtime = Runtime(min_messages=1, max_messages=1)
    first = runtime.scheduler.begin_explicit(GROUP)
    second = runtime.scheduler.begin_explicit(GROUP)
    first()
    runtime.offer(1)
    runtime.offer(2, key=NEIGHBOUR)
    second()
    runtime.offer(3)

    assert [item.trigger_message_ids for item in runtime.candidates] == [(2,), (3,)]


def test_explicit_tracking_overflow_pauses_observation_until_overflow_drains():
    runtime = Runtime(min_messages=1, max_pending_groups=1, max_tracked_groups=1)
    first = runtime.scheduler.begin_explicit(GROUP)
    runtime.offer(1, key=NEIGHBOUR)
    [armed] = runtime.loop.pending
    overflow = runtime.scheduler.begin_explicit(OTHER_BOT)
    assert armed.cancelled
    runtime.offer(2, key=NEIGHBOUR)
    assert not runtime.loop.pending

    overflow()
    runtime.offer(3, key=NEIGHBOUR)
    runtime.loop.advance_to(1.5)
    first()
    assert [item.trigger_message_ids for item in runtime.candidates] == [(3,)]


def test_candidates_are_scoped_by_group_and_robot_even_when_message_ids_overlap():
    runtime = Runtime(min_messages=2)
    for key, last_id in [(GROUP, 2), (NEIGHBOUR, 3), (OTHER_BOT, 4)]:
        runtime.offer(1, key=key)
        runtime.offer(last_id, key=key)
    runtime.loop.advance_to(1.5)

    assert {candidate.trigger_message_ids for candidate in runtime.candidates} == {(1, 2), (1, 3), (1, 4)}
    assert {candidate.group_key for candidate in runtime.candidates} == {GROUP, NEIGHBOUR, OTHER_BOT}
    assert len({candidate.candidate_id for candidate in runtime.candidates}) == 3


def test_insufficient_batch_retires_without_candidate_or_automatic_recurrence():
    runtime = Runtime(min_messages=3)
    runtime.offer(1)
    runtime.offer(2)
    runtime.loop.advance_to(1.5)
    assert not runtime.candidates
    assert not runtime.loop.pending

    runtime.loop.advance_to(30)
    assert not runtime.candidates
    for message_id in (3, 4, 5):
        runtime.offer(message_id)
    runtime.loop.advance_to(31.5)

    [candidate] = runtime.candidates
    assert candidate.trigger_message_ids == (3, 4, 5)


def test_continuous_activity_moves_quiet_deadline_but_not_the_hard_deadline():
    runtime = Runtime(quiet_seconds=2, max_wait_seconds=5)
    for message_id, instant in enumerate((0, 1, 2, 3, 4, 4.9), start=1):
        runtime.loop.advance_to(instant)
        runtime.offer(message_id)
        assert not runtime.candidates
    runtime.loop.advance_to(5)

    [candidate] = runtime.candidates
    assert candidate.trigger_message_ids == (1, 2, 3, 4, 5, 6)
    assert candidate.created_at == 5


def test_obsolete_quiet_callback_cannot_freeze_extended_batch():
    runtime = Runtime(min_messages=2)
    runtime.offer(1)
    [original] = runtime.loop.pending
    runtime.loop.advance_to(0.4)
    runtime.offer(2)
    runtime.loop.now = 1.5
    original.fire()
    original.fire()
    assert not runtime.candidates

    runtime.loop.advance_to(1.9)
    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1, 2)]


def test_maximum_batch_capacity_freezes_once_without_waiting_for_timer():
    runtime = Runtime(min_messages=2, max_messages=3)
    runtime.offer(1)
    [old_timer] = runtime.loop.pending
    runtime.offer(2)
    runtime.offer(3)
    assert len(runtime.candidates) == 1
    assert not runtime.loop.pending

    runtime.loop.advance_to(10)
    old_timer.fire()
    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1, 2, 3)]


@pytest.mark.parametrize("timer_first", [True, False])
def test_new_message_and_deadline_callback_cannot_generate_or_charge_twice(timer_first):
    runtime = Runtime(min_messages=2, quiet_seconds=1, max_wait_seconds=1)
    runtime.offer(1)
    runtime.offer(2)
    [timer] = runtime.loop.pending
    runtime.loop.now = 1
    if timer_first:
        timer.fire()
    runtime.offer(3)
    timer.fire()
    timer.fire()
    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1, 2)]
    assert not runtime.loop.pending


def test_cancelled_callback_cannot_end_a_replacement_batch():
    runtime = Runtime(min_messages=1, max_per_group_hour=1)
    runtime.offer(1)
    [cancelled] = runtime.loop.pending
    runtime.scheduler.cancel(GROUP)
    assert any(event.status == "cancelled" and event.reason == "explicit_task" for event in runtime.events)
    runtime.loop.advance_to(0.5)
    runtime.offer(2)
    runtime.loop.now = 1.5
    cancelled.fire()
    assert not runtime.candidates
    runtime.loop.advance_to(2)

    [candidate] = runtime.candidates
    assert candidate.trigger_message_ids == (2,)


@pytest.mark.parametrize("change", ["authorization", "task_conflict", "context_cleared", "message_expired", "evicted"])
def test_end_of_observation_rechecks_permissions_task_and_context(change):
    context = GroupContextConfig(
        enabled=True, message_ttl=1 if change == "message_expired" else 600,
        max_messages=2 if change == "evicted" else 30,
    )
    runtime = Runtime(context=context, min_messages=2)
    runtime.offer(1)
    runtime.offer(2)
    if change == "authorization":
        runtime.authorized.remove(GROUP)
    elif change == "task_conflict":
        runtime.conflicting.add(GROUP)
    elif change == "context_cleared":
        runtime.history.clear(GROUP)
    elif change == "evicted":
        runtime.store(message(3))
    runtime.loop.advance_to(1.5)

    assert not runtime.candidates
    assert not runtime.loop.pending


def test_close_cancels_all_timers_and_forbids_future_candidates():
    runtime = Runtime(min_messages=1)
    runtime.offer(1)
    runtime.offer(2, key=NEIGHBOUR)
    armed = runtime.loop.pending
    runtime.scheduler.close()
    runtime.scheduler.close()
    assert all(timer.cancelled for timer in armed)
    for timer in armed:
        timer.fire()
    runtime.offer(3)
    runtime.loop.advance_to(20)

    assert not runtime.candidates
    assert not runtime.loop.pending


def test_waiting_observation_does_not_retain_text_after_context_eviction():
    runtime = Runtime(min_messages=1)
    incoming, _ = runtime.offer()
    marker = ref(incoming)
    del incoming
    runtime.history.clear(GROUP)
    collect()

    assert marker() is None
    runtime.loop.advance_to(1.5)
    assert not runtime.candidates


def test_reused_message_id_cannot_substitute_for_evicted_trigger():
    runtime = Runtime(min_messages=1)
    original, _ = runtime.offer(1)
    runtime.history.clear(GROUP)
    runtime.store(replace(original, text="同一个消息标识的其他正文"))
    runtime.loop.advance_to(1.5)

    assert not runtime.candidates


def test_latest_context_revision_can_include_background_outside_observation_batch():
    runtime = Runtime(min_messages=1)
    runtime.offer(1)
    runtime.loop.advance_to(0.2)
    revision = runtime.store(message(2, text="有没有人知道附近的书店？"))
    runtime.loop.advance_to(1.5)

    [candidate] = runtime.candidates
    assert candidate.trigger_message_ids == (1,)
    assert candidate.context_revision == revision


def test_observation_context_check_does_not_touch_group_context_lru():
    context = GroupContextConfig(enabled=True, max_groups=2)
    runtime = Runtime(context=context, min_messages=1)
    runtime.offer(1)
    runtime.store(message(2, key=NEIGHBOUR))
    runtime.loop.advance_to(1.5)
    assert len(runtime.candidates) == 1

    runtime.store(message(3, key=OTHER_BOT))
    assert runtime.history.revision(GROUP) is None
    assert runtime.history.revision(NEIGHBOUR) is not None


@pytest.mark.parametrize("cause", ["ttl", "authorization_revoked"])
def test_prune_cancels_stale_pending_state_and_releases_capacity(cause):
    runtime = Runtime(min_messages=1, state_ttl=0.5, max_pending_groups=1)
    runtime.offer(1)
    [old_timer] = runtime.loop.pending
    if cause == "authorization_revoked":
        runtime.authorized.remove(GROUP)
    else:
        runtime.loop.now = 0.5
    runtime.scheduler.prune()
    assert old_timer.cancelled
    old_timer.fire()
    assert not runtime.candidates

    runtime.offer(2, key=NEIGHBOUR)
    assert len(runtime.loop.pending) == 1


@pytest.mark.parametrize("limit", ["max_pending_groups", "max_tracked_groups"])
def test_pending_capacity_denies_new_scope_until_cancel_frees_a_slot(limit):
    runtime = Runtime(min_messages=1, **{limit: 1})
    runtime.offer(1)
    runtime.offer(2, key=NEIGHBOUR)
    assert len(runtime.loop.pending) == 1
    runtime.scheduler.cancel(GROUP)
    runtime.offer(3, key=NEIGHBOUR)
    runtime.loop.advance_to(1.5)

    [candidate] = runtime.candidates
    assert candidate.trigger_message_ids == (3,)


def test_cooldown_blocks_new_batch_without_accumulating_messages():
    runtime = Runtime(min_messages=1, max_messages=1)
    runtime.offer(1)
    runtime.loop.advance_to(14.9)
    runtime.offer(2)
    assert not runtime.loop.pending
    runtime.loop.advance_to(15)
    runtime.offer(3)

    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1,), (3,)]


def test_group_limit_is_independent_and_global_limit_is_shared_on_rolling_window():
    runtime = Runtime(min_messages=1, max_messages=1, max_per_group_hour=1, max_global_hour=2)
    runtime.offer(1)
    runtime.loop.advance_to(15)
    runtime.offer(2)
    runtime.offer(3, key=NEIGHBOUR)
    runtime.offer(4, key=OTHER_BOT)
    runtime.loop.advance_to(3599.9)
    runtime.offer(5, key=OTHER_BOT)
    runtime.loop.advance_to(3600)
    runtime.offer(6, key=OTHER_BOT)

    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1,), (3,), (6,)]


def test_expiring_conversation_state_does_not_reset_cooldown_or_budget_ledger():
    runtime = Runtime(
        min_messages=1, max_messages=1, state_ttl=2, max_pending_groups=1,
        max_tracked_groups=1, max_per_group_hour=1,
    )
    runtime.offer(1)
    runtime.loop.advance_to(3)
    runtime.scheduler.prune()
    runtime.offer(2)
    runtime.offer(3, key=NEIGHBOUR)
    runtime.loop.advance_to(15)
    runtime.offer(4)
    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1,)]

    runtime.loop.advance_to(3600)
    runtime.scheduler.prune()
    runtime.offer(5, key=NEIGHBOUR)
    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1,), (5,)]


@pytest.mark.parametrize("observation_first", [True, False])
def test_local_candidate_does_not_spend_existing_open_request_budget(observation_first):
    runtime = Runtime(min_messages=1, max_messages=1, max_global_hour=1)
    gate = SocialGate(SocialGateConfig(
        enabled=True, group_allowlist=frozenset({GROUP.chat_id}), max_global_hour=1,
    ), clock=runtime.loop.time)

    if observation_first:
        runtime.offer(1)
    request = message(2, text="有没有人知道附近的书店？")
    revision = runtime.store(request)
    decision = gate.evaluate(request, locally_authorized=True, context_revision=revision)
    if not observation_first:
        runtime.offer(1)

    assert decision.accepted
    assert [candidate.trigger_message_ids for candidate in runtime.candidates] == [(1,)]
