import asyncio

import pytest

from chatbot.group_context import GroupKey
from chatbot.onebot import Adapter
from chatbot.perception import NormalizedMessage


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
