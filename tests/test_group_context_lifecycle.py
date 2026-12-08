import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nonebot.adapters.onebot.v11 import Bot

from chatbot.group_context import GroupContextConfig, GroupContextManager, GroupKey
from chatbot.onebot import Adapter
from chatbot.perception import NormalizedMessage
from chatbot.social_action_runtime import DeliveryStatus
from chatbot.social_gate import SocialGate, SocialGateConfig


@pytest.fixture
def social_plugin(entertainment_plugin, monkeypatch):
    plugin = entertainment_plugin("social")
    adapter = object.__new__(Adapter)
    monkeypatch.setattr(plugin, "get_adapters", lambda: {Adapter.get_name(): adapter})
    return plugin, adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("settings, perception", [
    ({"SOCIAL_ENABLED": "false", "SOCIAL_CONTEXT_ENABLED": "true"}, False),
    ({"SOCIAL_ENABLED": "true", "SOCIAL_CONTEXT_ENABLED": "true"}, False),
    ({"SOCIAL_ENABLED": "true", "SOCIAL_GROUP_ALLOWLIST": "23"}, True),
    ({
        "SOCIAL_ENABLED": "true", "SOCIAL_GROUP_ALLOWLIST": "23",
        "SOCIAL_CONTEXT_ENABLED": "true", "SOCIAL_CONTEXT_MESSAGE_TTL": "invalid",
    }, True),
])
async def test_context_lifecycle_starts_only_when_both_stages_are_active(
    social_plugin, monkeypatch, settings, perception,
):
    plugin, adapter = social_plugin
    monkeypatch.setattr(plugin, "load_social_settings", lambda: settings)
    await plugin.start_perception()
    try:
        assert (plugin._dedup is not None) is perception
        assert adapter.social_config.enabled is perception
        assert plugin._group_context is None
        assert plugin._context_cleanup is None
    finally:
        await plugin.stop_perception()


@pytest.mark.asyncio
async def test_shutdown_joins_periodic_cleanup_and_clears_its_history(social_plugin, monkeypatch):
    plugin, adapter = social_plugin
    monkeypatch.setattr(plugin, "load_social_settings", lambda: {
        "SOCIAL_ENABLED": "true", "SOCIAL_GROUP_ALLOWLIST": "23", "SOCIAL_CONTEXT_ENABLED": "true",
    })
    await plugin.start_perception()
    try:
        context, cleanup = plugin._group_context, plugin._context_cleanup
        assert context is not None and cleanup is not None
        await asyncio.sleep(0)
        assert not cleanup.done()
        message = NormalizedMessage(
            "qq", "12", "group", 23, 34, 1, "test", (), None, ("text",), 1,
        )
        assert context.append(message)
        assert context.snapshot(GroupKey("qq", "12", 23)) is not None
    finally:
        await plugin.stop_perception()

    assert cleanup.cancelled()
    assert context.snapshot(GroupKey("qq", "12", 23)) is None
    assert plugin._context_cleanup is plugin._group_context is plugin._dedup is None
    assert not adapter.social_config.enabled


@pytest.mark.asyncio
async def test_group_context_cleanup_also_expires_idle_gate_admissions(social_plugin, monkeypatch):
    plugin, _ = social_plugin
    now = 0.0

    def clock():
        return now

    async def advance(_interval):
        nonlocal now
        if now:
            raise asyncio.CancelledError
        now = 3600.0

    monkeypatch.setattr(plugin, "asyncio", SimpleNamespace(sleep=advance))
    context = GroupContextManager(GroupContextConfig(enabled=True), clock=clock)
    gate = SocialGate(SocialGateConfig(enabled=True, group_allowlist=frozenset({23})), clock=clock)
    prune_gate = Mock(wraps=gate.prune)
    monkeypatch.setattr(gate, "prune", prune_gate)
    runtime = plugin._GateRuntime(gate, frozenset({23}), {})
    message = NormalizedMessage(
        "qq", "12", "group", 23, 34, 1, "有没有人知道这里如何报名？", (), None, ("text",), 1,
    )
    assert context.append(message)
    assert gate.evaluate(message, locally_authorized=True, context_revision=1).accepted

    with pytest.raises(asyncio.CancelledError):
        await plugin._prune_group_context(context, None, 1.0, runtime)

    prune_gate.assert_called_once_with()
    assert context.revision(GroupKey("qq", "12", 23)) is None
    decision = gate.evaluate(message, locally_authorized=True, context_revision=2)
    assert decision.accepted and decision.group_used == decision.global_used == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "expected"), [
    (None, 30), (float("inf"), 30), (float("nan"), 30), (120, 60), (2, 2), (0, 0),
])
async def test_active_send_without_receipt_uses_finite_deadline(social_plugin, monkeypatch, configured, expected):
    plugin, adapter = social_plugin
    adapter.driver = SimpleNamespace(config=SimpleNamespace(api_timeout=configured))
    adapter.bots = {"12": Bot(adapter, "12")}
    admitted = Mock(return_value=True)

    def expire_on_first_suspend(seconds):
        assert seconds == expected
        return asyncio.timeout(0)

    async def no_receipt(bot, group_id, text, admit):
        assert admit()
        await asyncio.Future()

    monkeypatch.setattr(plugin, "asyncio", SimpleNamespace(timeout=expire_on_first_suspend))
    monkeypatch.setattr(adapter, "send_social_text", no_receipt)

    result = await plugin._send_active(adapter, GroupKey("qq", "12", 23), "test", admitted)

    assert result is DeliveryStatus.UNCERTAIN
    admitted.assert_called_once_with()
