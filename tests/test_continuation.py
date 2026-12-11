from dataclasses import FrozenInstanceError, replace

import pytest

from chatbot.continuation import ContinuationConfig, ContinuationStateManager
from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupContextSnapshot, GroupKey
from chatbot.perception import NormalizedMessage, SocialConfigurationError, load_social_settings


GROUP = GroupKey("qq", "111111", 200001)
OTHER_GROUP = GroupKey("qq", "111111", 200002)
OTHER_ACCOUNT = GroupKey("qq", "111112", 200001)
MEMBER = 300001
OUTSIDER = 300002
RECEIPT = -400001
ANCHOR = "跟缓存的方向不同，调并发只是在控制排队。"
PREFIX = "SOCIAL_CONVERSATION_CONTINUATION_"
PERMISSIONS = {
    field: frozenset({GROUP.chat_id, OTHER_GROUP.chat_id})
    for field in (
        "group_allowlist", "decision_transfer_group_allowlist", "reply_transfer_group_allowlist", "active_group_allowlist",
    )
}


class Scenario:
    def __init__(self, *, on_rejection=None, **overrides):
        self.now = 10.0
        self.events = []
        self.authorized = True
        self.config = ContinuationConfig(**({"enabled": True} | PERMISSIONS | overrides))
        self.manager = ContinuationStateManager(
            self.config, authorized=lambda _: self.authorized, clock=lambda: self.now, on_event=self.events.append,
            on_rejection=on_rejection,
        )
        self.context = GroupContextManager(GroupContextConfig(enabled=True), clock=lambda: self.now)
        self.sequence = 500000

    def start(self, key=GROUP, message_id=RECEIPT, participants=None):
        return self.manager.open(key, message_id, ANCHOR, frozenset({MEMBER}) if participants is None else participants)

    def message(self, *, key=GROUP, sender=MEMBER, text="明白了，那长尾延迟呢？", reply_to=None, parts=None,
                mentions=(), chat_type="group"):
        self.sequence += 1
        if parts is None:
            parts = ("text",) if reply_to is None else ("reply", "text")
        return NormalizedMessage(
            key.platform, key.bot_id, chat_type, key.chat_id, sender, self.sequence, text, mentions, reply_to, parts,
            self.sequence,
        )

    def offer(self, message=None, *, key=GROUP, **rules):
        message = self.message(key=key) if message is None else message
        assert self.context.append(message)
        snapshot = self.context.snapshot(key)
        assert snapshot is not None
        return self.manager.offer(message, snapshot, **rules)

    def continued(self, *, receipt=RECEIPT + 1):
        candidate, consumed = self.offer()
        assert candidate is not None and consumed
        assert self.manager.begin_send(candidate)
        assert self.manager.confirm(candidate, receipt, "看上游有没有重试叠加。")
        return candidate


def test_configuration_uses_four_blank_allowlists_and_default_limits():
    config = ContinuationConfig.from_settings({})
    assert not config.enabled
    assert not config.allows(GROUP)
    assert (config.window_seconds, config.max_age_seconds, config.cooldown_seconds) == (15, 60, 3)
    assert (config.max_turns, config.max_evaluations, config.max_groups) == (3, 3, 64)
    assert config.allowed_groups == frozenset()


def test_configuration_precedence_preserves_existing_families(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        f"{PREFIX}ENABLED=true\n{PREFIX}GROUP_ALLOWLIST={GROUP.chat_id}\n"
        "SOCIAL_CONVERSATION_ACTIVE_ENABLED=true\n",
        encoding="utf-8",
    )
    settings = load_social_settings({
        f"{PREFIX}ENABLED": "false", f"{PREFIX}DECISION_TRANSFER_GROUP_ALLOWLIST": str(GROUP.chat_id),
        "SOCIAL_ACTIVE_SETTLE_SECONDS": "2", "SOCIAL_CONVERSATION_DECISION_ENABLED": "true",
    }, env_file=path)
    config = ContinuationConfig.from_settings(settings)
    assert config.enabled and config.group_allowlist == frozenset({GROUP.chat_id})
    assert not config.decision_transfer_group_allowlist
    assert not config.allows(GROUP)
    assert settings["SOCIAL_ACTIVE_SETTLE_SECONDS"] == "2"
    assert settings["SOCIAL_CONVERSATION_DECISION_ENABLED"] == "true"


@pytest.mark.parametrize(("setting", "value"), [
    ("ENABLED", "maybe"), ("GROUP_ALLOWLIST", "０１２"), ("DECISION_TRANSFER_GROUP_ALLOWLIST", "-2"),
    ("REPLY_TRANSFER_GROUP_ALLOWLIST", "1,,2"), ("ACTIVE_GROUP_ALLOWLIST", "0"),
    ("WINDOW_SECONDS", "nan"), ("WINDOW_SECONDS", "0"), ("WINDOW_SECONDS", "61"),
    ("MAX_AGE_SECONDS", "10"), ("MAX_AGE_SECONDS", "inf"), ("MAX_AGE_SECONDS", "121"),
    ("MAX_TURNS", "4"), ("MAX_TURNS", "1.5"), ("MAX_EVALUATIONS", "11"),
    ("COOLDOWN_SECONDS", "-1"), ("COOLDOWN_SECONDS", "61"), ("MAX_GROUPS", "0"), ("MAX_GROUPS", "257"),
])
def test_configuration_rejects_unsafe_values(setting, value):
    with pytest.raises(SocialConfigurationError):
        ContinuationConfig.from_settings({PREFIX + setting: value})


@pytest.mark.parametrize("field", PERMISSIONS)
def test_each_p4_allowlist_is_independent(field):
    scenario = Scenario(**{field: frozenset({OTHER_GROUP.chat_id})})
    assert not scenario.config.allows(GROUP)
    assert scenario.config.allows(OTHER_GROUP)
    assert not scenario.start()
    assert scenario.start(OTHER_GROUP)


def test_disabled_or_revoked_window_never_admits_messages():
    disabled = Scenario(enabled=False)
    assert not disabled.start()
    scenario = Scenario()
    assert scenario.start()
    scenario.authorized = False
    assert scenario.offer() == (None, False)
    assert scenario.events[-1].reason == "unauthorized"
    scenario.authorized = True
    assert scenario.manager.get(GROUP) is None


def test_rejection_observer_counts_every_offer_while_legacy_reports_once():
    reasons = []
    scenario = Scenario(on_rejection=reasons.append)
    assert scenario.start()

    for _ in range(3):
        assert scenario.offer(scenario.message(sender=OUTSIDER)) == (None, False)

    assert reasons == ["not_participant"] * 3
    assert [event.reason for event in scenario.events if event.kind == "rejected"] == ["not_participant"]
    assert scenario.events[-1].evaluations == 0


def test_rejection_observer_failure_preserves_window_and_candidate_admission():
    def broken_observer(reason):
        raise RuntimeError("observer unavailable")

    scenario = Scenario(on_rejection=broken_observer)
    assert scenario.start()
    anchor = scenario.manager.get(GROUP)
    assert scenario.offer(scenario.message(sender=OUTSIDER)) == (None, False)
    assert scenario.manager.get(GROUP) is anchor
    assert scenario.events[-1].evaluations == 0
    candidate, accepted = scenario.offer()

    assert accepted and scenario.manager.valid(candidate)
    assert scenario.events[-1].evaluations == 1


def test_observed_anchor_is_read_only_even_when_window_has_expired():
    scenario = Scenario()
    assert scenario.start()
    anchor = scenario.manager.get(GROUP)
    assert anchor is not None
    scenario.now = anchor.window_deadline

    assert scenario.manager.observed_anchor(GROUP) is anchor
    assert scenario.manager.observed_anchor(OTHER_GROUP) is None
    assert [event.kind for event in scenario.events] == ["opened"]
    assert scenario.manager.get(GROUP) is None
    assert scenario.manager.observed_anchor(GROUP) is None
    assert scenario.events[-1].reason == "window_expired"


@pytest.mark.parametrize(("receipt", "text", "participants"), [
    (True, ANCHOR, frozenset({MEMBER})), (2**63, ANCHOR, frozenset({MEMBER})),
    (RECEIPT, "", frozenset({MEMBER})), (RECEIPT, "长" * 301, frozenset({MEMBER})),
    (RECEIPT, ANCHOR, frozenset()), (RECEIPT, ANCHOR, frozenset({int(GROUP.bot_id)})),
    (RECEIPT, ANCHOR, frozenset(range(1, 14))),
])
def test_invalid_confirmed_anchor_fails_closed(receipt, text, participants):
    scenario = Scenario()
    assert not scenario.manager.open(GROUP, receipt, text, participants)
    assert scenario.manager.get(GROUP) is None


def test_only_current_authorized_completed_receipts_create_new_window():
    scenario = Scenario()
    assert scenario.start()
    first = scenario.manager.get(GROUP)
    assert (first.started_at, first.confirmed_at, first.window_deadline, first.hard_deadline) == (10, 10, 25, 70)
    assert first.message_id == RECEIPT
    assert first.text == ANCHOR
    assert first.participants == frozenset({MEMBER})
    scenario.now += 2
    assert not scenario.start()
    assert scenario.manager.get(GROUP) is first
    scenario.manager.cancel(GROUP, "explicit_task")
    assert not scenario.start()
    assert scenario.start(message_id=RECEIPT + 1)
    assert scenario.manager.get(GROUP).conversation_id != first.conversation_id


def test_plain_participant_single_message_mints_one_immutable_identity_checked_candidate():
    scenario = Scenario()
    assert scenario.start()
    message = scenario.message()
    candidate, consumed = scenario.offer(message)
    assert consumed and candidate.candidate_type == "conversation_continuation"
    assert candidate.message_count == 1 and candidate.trigger_message_ids == (message.message_id,)
    assert candidate.sender_id == MEMBER and not candidate.quoted
    with pytest.raises(FrozenInstanceError):
        candidate.anchor.successful_turns = 3
    assert scenario.manager.valid(candidate)
    assert not scenario.manager.valid(replace(candidate))
    snapshot = scenario.context.snapshot(GROUP)
    assert snapshot is not None and candidate.matches(snapshot)
    assert scenario.manager.offer(message, snapshot) == (None, True)
    assert scenario.manager.offer(replace(message), snapshot) == (None, False)
    assert not candidate.matches(replace(snapshot, messages=(replace(message),)))
    assert scenario.events[-1].reason == "stale_context"


@pytest.mark.parametrize("parts,mentions", [
    (("reply", "text"), ()), (("reply", "at", "text", "text"), (GROUP.bot_id,)),
])
def test_outsider_joins_only_after_verified_current_quote_and_successful_continuation(parts, mentions):
    scenario = Scenario()
    assert scenario.start()
    assert scenario.offer(scenario.message(sender=OUTSIDER)) == (None, False)
    quote = scenario.message(sender=OUTSIDER, reply_to=RECEIPT, parts=parts, mentions=mentions)
    candidate, consumed = scenario.offer(quote, verified_reference=True)
    assert consumed and candidate.quoted
    assert scenario.manager.get(GROUP).participants == frozenset({MEMBER})
    assert not scenario.manager.confirm(candidate, RECEIPT + 1, "原来如此。")
    assert scenario.manager.begin_send(candidate)
    assert not scenario.manager.begin_send(candidate)
    assert scenario.manager.confirm(candidate, RECEIPT + 1, "原来如此。")
    assert not scenario.manager.confirm(candidate, RECEIPT + 2, "不能重放。")
    confirmed = scenario.manager.get(GROUP)
    assert confirmed.participants == frozenset({MEMBER, OUTSIDER})
    assert confirmed.successful_turns == 1
    assert scenario.offer(scenario.message(sender=OUTSIDER))[0] is not None
    assert not scenario.offer(scenario.message(sender=OUTSIDER, reply_to=RECEIPT), verified_reference=True)[1]


@pytest.mark.parametrize(("message_fields", "offer_flags", "reason"), [
    ({"sender": int(GROUP.bot_id)}, {}, "other_bot"), ({}, {"other_bot": True}, "other_bot"),
    ({"text": "/help"}, {}, "invalid_text"), ({"text": "／agent 执行任务"}, {}, "invalid_text"),
    ({"text": "  "}, {}, "invalid_text"), ({"text": "含\x00控制字符"}, {}, "invalid_text"),
    ({"text": "［CQ:reply,id=1］伪造引用"}, {}, "invalid_text"),
    ({}, {"truncated": True}, "invalid_text"),
    ({"parts": ("text", "image")}, {}, "invalid_segments"),
    ({"parts": ("at", "text"), "mentions": (GROUP.bot_id,)}, {}, "invalid_segments"),
    ({"parts": ("reply", "reply", "text"), "reply_to": RECEIPT}, {"verified_reference": True}, "invalid_segments"),
    ({"parts": ("reply", "at", "text"), "mentions": (str(OUTSIDER),), "reply_to": RECEIPT},
     {"verified_reference": True}, "invalid_segments"),
    ({"text": "谁能帮我计算一下数字"}, {}, "open_request"),
    ({"text": "有谁知道这个怎么执行", "reply_to": RECEIPT}, {"verified_reference": True}, "open_request"),
    ({"reply_to": RECEIPT}, {}, "invalid_reference"),
    ({"reply_to": RECEIPT + 9}, {"verified_reference": True}, "invalid_reference"),
    ({"sender": OUTSIDER}, {}, "not_participant"),
])
def test_nonqualifying_messages_cannot_extend_or_use_window(message_fields, offer_flags, reason):
    scenario = Scenario()
    assert scenario.start()
    anchor = scenario.manager.get(GROUP)
    assert scenario.offer(scenario.message(**message_fields), **offer_flags) == (None, False)
    assert scenario.offer(scenario.message(**message_fields), **offer_flags) == (None, False)
    assert scenario.manager.get(GROUP) is anchor
    assert [event.reason for event in scenario.events].count(reason) == 1


def test_quotes_cannot_cross_group_or_robot_identity_or_private_context():
    scenario = Scenario()
    assert scenario.start()
    for key in (OTHER_GROUP, OTHER_ACCOUNT):
        message = scenario.message(key=key, sender=OUTSIDER, reply_to=RECEIPT)
        assert scenario.offer(message, key=key, verified_reference=True) == (None, False)
        assert scenario.manager.offer(message, GroupContextSnapshot(GROUP, (message,), 1),
                                      verified_reference=True) == (None, False)
    private_message = scenario.message(chat_type="private", sender=OUTSIDER, reply_to=RECEIPT)
    assert scenario.manager.offer(private_message, GroupContextSnapshot(GROUP, (private_message,), 1),
                                  verified_reference=True) == (None, False)


def test_oversized_participant_set_denies_quoted_joiner_even_when_verified():
    scenario = Scenario()
    assert scenario.start(participants=frozenset({MEMBER, *range(1, 12)}))
    quote = scenario.message(sender=OUTSIDER, reply_to=RECEIPT)
    assert scenario.offer(quote, verified_reference=True) == (None, False)
    assert scenario.events[-1].reason == "participant_limit"


def test_deadlines_refresh_only_on_ack_and_never_extend_hard_deadline():
    scenario = Scenario(window_seconds=10, max_age_seconds=15)
    assert scenario.start()
    first = scenario.manager.get(GROUP)
    candidate, _ = scenario.offer()
    assert scenario.manager.begin_send(candidate)
    assert scenario.manager.get(GROUP) is first
    scenario.now = 19
    assert scenario.manager.confirm(candidate, RECEIPT + 1, "确认后更新。")
    updated = scenario.manager.get(GROUP)
    assert updated.generation == 1 and updated.conversation_id == first.conversation_id
    assert (updated.started_at, updated.confirmed_at, updated.window_deadline, updated.hard_deadline) == (10, 19, 25, 25)
    scenario.now = 25
    assert scenario.manager.get(GROUP) is None
    assert scenario.events[-1].reason == "hard_deadline"


def test_ack_after_short_window_expires_cannot_revive_it():
    scenario = Scenario()
    assert scenario.start()
    candidate, _ = scenario.offer()
    assert scenario.manager.begin_send(candidate)
    scenario.now = 25
    assert not scenario.manager.confirm(candidate, RECEIPT + 1, "太迟。")
    assert scenario.manager.get(GROUP) is None
    assert scenario.events[-1].reason == "window_expired"


def test_old_confirmation_after_explicit_cancel_or_new_window_is_ignored():
    scenario = Scenario()
    assert scenario.start()
    candidate, _ = scenario.offer()
    assert scenario.manager.begin_send(candidate)
    scenario.manager.cancel(GROUP, "explicit_task")
    assert scenario.start(message_id=RECEIPT + 1)
    new = scenario.manager.get(GROUP)
    assert not scenario.manager.valid(candidate)
    assert not scenario.manager.confirm(candidate, RECEIPT + 2, "迟到回执。")
    assert scenario.manager.get(GROUP) is new


def test_confirmation_after_revocation_cannot_reopen_even_after_permission_returns():
    scenario = Scenario()
    assert scenario.start()
    candidate, _ = scenario.offer()
    assert scenario.manager.begin_send(candidate)
    scenario.authorized = False
    assert not scenario.manager.confirm(candidate, RECEIPT + 1, "许可撤销。")
    scenario.authorized = True
    assert not scenario.manager.confirm(candidate, RECEIPT + 2, "许可恢复。")
    assert scenario.manager.get(GROUP) is None
    assert scenario.events[-1].reason == "unauthorized"


def test_mode_cleanup_clears_all_windows_and_retains_duplicate_receipt_guard():
    scenario = Scenario()
    assert scenario.start()
    assert scenario.start(OTHER_GROUP)
    scenario.manager.clear("mode_limited")
    assert scenario.manager.get(GROUP) is None
    assert scenario.manager.get(OTHER_GROUP) is None
    assert [event.reason for event in scenario.events[-2:]] == ["mode_limited", "mode_limited"]
    assert not scenario.start()
    assert scenario.start(message_id=RECEIPT + 1)


def test_confirmed_turn_and_local_evaluation_limits_are_counted_separately():
    scenario = Scenario(max_turns=2, max_evaluations=3)
    assert scenario.start()
    silent, _ = scenario.offer()
    scenario.manager.finish(silent)
    assert not scenario.manager.begin_send(silent)
    assert scenario.manager.get(GROUP).successful_turns == 0
    scenario.continued()
    assert scenario.manager.get(GROUP).successful_turns == 1
    scenario.continued(receipt=RECEIPT + 2)
    assert scenario.manager.get(GROUP) is None
    assert scenario.events[-1].reason == "turn_limit"
    assert (scenario.events[-1].evaluations, scenario.events[-1].send_attempts) == (3, 2)


def test_evaluation_limit_blocks_fallback_and_keeps_last_admitted_candidate_live():
    scenario = Scenario(max_turns=1, max_evaluations=1)
    assert scenario.start()
    candidate, _ = scenario.offer()
    assert scenario.offer() == (None, True)
    assert scenario.manager.valid(candidate)
    scenario.manager.finish(candidate)
    assert scenario.manager.get(GROUP) is None
    assert [event.kind for event in scenario.events] == ["opened", "candidate", "rejected", "closed"]
    assert scenario.events[-1].reason == "evaluation_limit"
    assert scenario.events[-1].send_attempts == 0


def test_state_capacity_refuses_live_eviction_and_prunes_expired_windows():
    scenario = Scenario(max_groups=1)
    assert scenario.start()
    assert not scenario.start(OTHER_GROUP)
    assert scenario.events[-1].reason == "capacity"
    assert scenario.manager.get(GROUP) is not None
    scenario.now = 25
    scenario.manager.prune()
    assert scenario.start(OTHER_GROUP)
    assert scenario.manager.get(GROUP) is None
    scenario.manager.close()
    assert scenario.manager.get(OTHER_GROUP) is None
    assert not scenario.start(OTHER_GROUP, message_id=RECEIPT + 3)
    assert scenario.events[-1].reason == "shutdown"


def test_receipt_capacity_refuses_replay_and_recovers_only_after_ttl():
    scenario = Scenario(max_groups=1, max_turns=1)
    for receipt in range(RECEIPT, RECEIPT + 4):
        assert scenario.start(message_id=receipt)
    assert not scenario.start(message_id=RECEIPT + 4)
    assert scenario.events[-1].reason == "receipt_capacity"
    scenario.now = 10 + scenario.config.max_age_seconds
    assert scenario.start(message_id=RECEIPT + 4)


def test_events_exclude_raw_message_and_account_identifiers():
    scenario = Scenario()
    assert scenario.start()
    candidate = scenario.continued()
    assert scenario.events[-1].kind == "updated"
    assert scenario.events[-1].candidate_id == candidate.candidate_id
    assert scenario.events[-1].conversation_id == candidate.anchor.conversation_id
    log = repr(scenario.events)
    for sensitive_label in ("bot_id=", "chat_id=", "message_id=", "sender_id=", ANCHOR):
        assert sensitive_label not in log
