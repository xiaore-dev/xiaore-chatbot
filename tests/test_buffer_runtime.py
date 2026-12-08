import asyncio
from dataclasses import dataclass
from unittest.mock import AsyncMock, Mock

import pytest

from chatbot.buffer_runtime import BufferScheduler
from chatbot.group_context import GroupContextSnapshot, GroupKey
from chatbot.message_buffer import BufferedMessage, MessageBufferConfig, PendingTurnManager
from chatbot.onebot import Adapter
from chatbot.perception import NormalizedMessage, SocialConfig, load_social_settings
from chatbot.wakeup import BotMessageRegistry, WakeupConfig, WakeupPolicy


GROUP = GroupKey("qq", "12", 23)


@dataclass
class Timer:
    when: float
    callback: object
    cancelled: bool = False

    def cancel(self):
        self.cancelled = True


class ManualLoop:
    now = 0.0

    def __init__(self):
        self.timers = []

    def time(self):
        return self.now

    def call_at(self, when, callback):
        timer = Timer(when, callback)
        self.timers.append(timer)
        return timer


def part(message_id, text, *, mention=False, group=23, user=34):
    return BufferedMessage(NormalizedMessage(
        "qq", "12", "group", group, user, message_id, text, ("12",) if mention else (),
        None, ("text",), 700,
    ))


def configure(loop, *, snapshot=None, dispatch=None, **limits):
    callback = Mock()
    dispatch = AsyncMock() if dispatch is None else dispatch
    if snapshot is None:
        snapshot = lambda key: GroupContextSnapshot(key, (), 1)
    scheduler = BufferScheduler(
        MessageBufferConfig(enabled=True, **limits), snapshot=snapshot, dispatch=dispatch,
        on_update=callback, loop=loop,
    )
    return scheduler, dispatch, callback


@pytest.mark.asyncio
async def test_extended_timer_ignores_stale_callbacks_and_dispatches_once():
    loop = ManualLoop()
    scheduler, dispatch, _ = configure(loop)
    scheduler.offer(part(1, "first", mention=True), source="mention")
    first = loop.timers[0]
    loop.now = 0.75
    scheduler.offer(part(2, "second"), source=None)
    assert loop.timers == [first]
    loop.now = first.when
    first.callback()
    second = loop.timers[1]
    assert second.when == pytest.approx(1.95)
    loop.now = second.when
    first.callback()
    second.callback()
    second.callback()
    await asyncio.sleep(0)
    dispatch.assert_awaited_once()
    assert dispatch.await_args.args[0].task == "first\nsecond"
    await scheduler.aclose()


@pytest.mark.asyncio
async def test_deadline_arrival_is_excluded_and_snapshot_frozen_synchronously():
    loop = ManualLoop()
    late = part(2, "late message")
    before = part(7, "earlier background")
    after = part(8, "newer background")
    history = GroupContextSnapshot(GROUP, (before.message, late.message), 2)
    scheduler, dispatch, _ = configure(loop, snapshot=lambda _: history)
    scheduler.offer(part(1, "first", mention=True), source="mention")
    timer = loop.timers[0]
    loop.now = timer.when
    scheduler.offer(late, source=None)
    history = GroupContextSnapshot(GROUP, (*history.messages, after.message), 3)
    timer.callback()
    await asyncio.sleep(0)
    dispatch.assert_awaited_once()
    batch, snapshot = dispatch.await_args.args
    assert batch.task == "first"
    assert snapshot.messages == (before.message,)
    assert snapshot.revision == 2
    await scheduler.aclose()


@pytest.mark.asyncio
async def test_explicit_owner_can_cancel_after_freeze_before_dispatch():
    loop = ManualLoop()
    scheduler, dispatch, report = configure(loop, max_messages=1)
    scheduler.offer(part(1, "ready", mention=True), source="mention")
    assert not scheduler.has_pending(GROUP)
    assert scheduler.has_waiting(GROUP)
    scheduler.cancel(GROUP, 99)
    scheduler.cancel(GROUP, 34)
    await asyncio.sleep(0)
    dispatch.assert_not_awaited()
    assert [(update.status, update.reason) for (update, _), _kwargs in report.call_args_list] == [
        ("frozen", "message_capacity"), ("cancelled", "explicit_command"),
    ]
    await scheduler.aclose()


@pytest.mark.asyncio
async def test_old_timer_cannot_dispatch_replacement_turn_after_owner_reset():
    loop = ManualLoop()
    scheduler, dispatch, _ = configure(loop)
    scheduler.offer(part(1, "discard", mention=True), source="mention")
    old = loop.timers[0]
    scheduler.cancel(GROUP, 34)
    scheduler.offer(part(2, "replacement", mention=True), source="mention")
    new = loop.timers[1]
    loop.now = new.when
    old.callback()
    new.callback()
    await asyncio.sleep(0)
    dispatch.assert_awaited_once()
    assert dispatch.await_args.args[0].task == "replacement"
    await scheduler.aclose()


@pytest.mark.asyncio
async def test_following_mention_can_open_as_soon_as_the_previous_job_returns():
    loop = ManualLoop()
    scheduler, dispatch, _ = configure(loop, max_messages=1)
    scheduler.offer(part(1, "first", mention=True), source="mention")
    await asyncio.sleep(0)
    scheduler.offer(part(2, "second", mention=True), source="mention")
    await asyncio.sleep(0)
    assert [call.args[0].task for call in dispatch.await_args_list] == ["first", "second"]
    await scheduler.aclose()


@pytest.mark.asyncio
async def test_shutdown_cancels_pending_timers_and_joins_dispatch():
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def dispatch(*_):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    loop = ManualLoop()
    scheduler, _, report = configure(loop, dispatch=dispatch)
    scheduler.offer(part(1, "ready", mention=True), source="mention")
    loop.now = loop.timers[0].when
    loop.timers[0].callback()
    await entered.wait()
    scheduler.offer(part(2, "", mention=True, group=24), source="mention")
    waiting = loop.timers[1]
    await scheduler.aclose()
    assert waiting.cancelled and stopped.is_set()
    waiting.callback()
    scheduler.offer(part(3, "closed", mention=True), source="mention")
    assert len(loop.timers) == 2
    assert sum(
        update.status == "cancelled" and update.reason == "shutdown"
        for (update, _), _kwargs in report.call_args_list
    ) == 2


@pytest.mark.asyncio
async def test_stalled_dispatch_cannot_create_unbounded_owned_tasks():
    loop = ManualLoop()
    scheduler, dispatch, report = configure(loop, max_messages=1, max_pending_groups=1)
    for group in range(23, 40):
        scheduler.offer(part(1, "ready", mention=True, group=group), source="mention")
    await asyncio.sleep(0)
    assert dispatch.await_count == 4
    assert sum(
        update.reason == "scheduler_capacity" for (update, _), _kwargs in report.call_args_list
    ) == 13
    await scheduler.aclose()


def test_buffer_file_bundle_does_not_inherit_stale_timing(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_BUFFER_ENABLED=true\nSOCIAL_BUFFER_MAX_MESSAGES=3\n", encoding="utf-8")
    settings = load_social_settings({
        "SOCIAL_ENABLED": "true",
        "SOCIAL_BUFFER_ENABLED": "false",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "99",
    }, env_file=env_file)
    assert settings["SOCIAL_ENABLED"] == "true"
    assert MessageBufferConfig.from_settings(settings) == MessageBufferConfig(enabled=True, max_messages=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("local_groups, transfer_groups", [((), (23,)), ((23,), ())])
async def test_dispatch_rechecks_both_authorizations_after_freeze(
    entertainment_plugin, monkeypatch, local_groups, transfer_groups,
):
    entertainment_plugin("agent")
    plugin = entertainment_plugin("social")
    adapter = object.__new__(Adapter)
    adapter.social_config = SocialConfig(enabled=True, group_allowlist=frozenset(local_groups))
    wakeup = plugin._Wakeup(
        WakeupConfig(enabled=True, transfer_group_allowlist=frozenset(transfer_groups)),
        WakeupPolicy(), BotMessageRegistry(), frozenset({23}),
    )
    monkeypatch.setattr(plugin, "_group_context", object())
    monkeypatch.setattr(plugin, "_wakeup", wakeup)
    monkeypatch.setattr(plugin, "get_adapters", lambda: {Adapter.get_name(): adapter})
    service = Mock()
    monkeypatch.setattr(plugin.agent_plugin, "get_agent_service", service)
    report = Mock()
    monkeypatch.setattr(plugin, "_log_buffer", report)

    manager = PendingTurnManager(MessageBufferConfig(enabled=True, max_messages=1))
    update = manager.offer(part(1, "already frozen", mention=True), source="mention")
    assert update.batch is not None
    await plugin._dispatch_buffer(update.batch, GroupContextSnapshot(GROUP, (), 1))
    service.assert_not_called()
    discarded, key = report.call_args.args
    assert (discarded.status, discarded.reason, key) == ("discarded", "authorization_inactive", GROUP)
