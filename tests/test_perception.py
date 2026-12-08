import asyncio
from dataclasses import FrozenInstanceError, replace

import pytest

from chatbot.group_context import GroupContextConfig
from chatbot.perception import (
    MessageDeduplicator, NormalizedMessage, SocialConfig, SocialConfigurationError,
    load_social_settings,
)
from chatbot.wakeup import WakeupConfig


@pytest.fixture
def message():
    return NormalizedMessage(
        platform="qq",
        bot_id="1234",
        chat_type="group",
        chat_id=2345,
        sender_id=3456,
        message_id=4567,
        text="perception-private-body",
        mentions=("private-mention",),
        reply_to=5678,
        segment_types=("at", "text", "reply"),
        timestamp=1_700_000_000,
    )


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


def test_dotenv_d1_bundle_blocks_inherited_d2_settings(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_ENABLED=true\nSOCIAL_GROUP_ALLOWLIST=123\n")
    settings = load_social_settings({
        "SOCIAL_GROUP_ALLOWLIST": "999",
        "SOCIAL_CONTEXT_ENABLED": "true",
        "SOCIAL_CONTEXT_MAX_CHARS": "42",
        "AGENT_API_KEY": "test-placeholder",
    }, env_file=env_file)
    assert SocialConfig.from_settings(settings).group_allowlist == frozenset({123})
    assert GroupContextConfig.from_settings(settings) == GroupContextConfig()
    assert "AGENT_API_KEY" not in settings


def test_explicit_dotenv_d2_bundle_preserves_environment_d1_scope(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_CONTEXT_ENABLED=true\nSOCIAL_CONTEXT_MAX_MESSAGES=5\n")
    settings = load_social_settings({
        "SOCIAL_ENABLED": "true",
        "SOCIAL_GROUP_ALLOWLIST": "456",
        "SOCIAL_CONTEXT_ENABLED": "false",
        "SOCIAL_CONTEXT_MAX_MESSAGES": "99",
        "SOCIAL_CONTEXT_MESSAGE_TTL": "5",
    }, env_file=env_file)
    assert SocialConfig.from_settings(settings).group_allowlist == frozenset({456})
    assert GroupContextConfig.from_settings(settings) == GroupContextConfig(
        enabled=True, max_messages=5,
    )


def test_d1_and_d2_can_be_configured_together_by_environment():
    settings = load_social_settings({
        "SOCIAL_ENABLED": "true",
        "SOCIAL_GROUP_ALLOWLIST": "789",
        "SOCIAL_CONTEXT_ENABLED": "true",
        "SOCIAL_CONTEXT_MESSAGE_TTL": "0.5",
    }, env_file=None)
    assert SocialConfig.from_settings(settings).enabled
    assert GroupContextConfig.from_settings(settings) == GroupContextConfig(
        enabled=True, message_ttl=0.5,
    )


def test_dotenv_d1_bundle_cannot_inherit_external_transfer_permission(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_ENABLED=true\nSOCIAL_GROUP_ALLOWLIST=123\nSOCIAL_WAKEUP_ENABLED=true\n")
    settings = load_social_settings({
        "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": "123",
        "SOCIAL_BOT_MESSAGE_TTL": "9",
    }, env_file=env_file)
    assert WakeupConfig.from_settings(settings) == WakeupConfig(enabled=True)


def test_explicit_dotenv_d3_bundle_includes_bot_message_settings(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SOCIAL_WAKEUP_ENABLED=true\nSOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST=123\nSOCIAL_BOT_MESSAGE_TTL=2\n",
    )
    settings = load_social_settings({
        "SOCIAL_ENABLED": "true",
        "SOCIAL_CONTEXT_ENABLED": "true",
        "SOCIAL_WAKEUP_ENABLED": "false",
        "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": "999",
        "SOCIAL_BOT_MESSAGE_MAX_ENTRIES": "9",
    }, env_file=env_file)
    assert SocialConfig.from_settings(settings).enabled
    assert GroupContextConfig.from_settings(settings).enabled
    assert WakeupConfig.from_settings(settings) == WakeupConfig(
        enabled=True, transfer_group_allowlist=frozenset({123}), bot_message_ttl=2.0,
    )


def test_dotenv_d1_cannot_inherit_candidate_evaluation_permission(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_ENABLED=true\nSOCIAL_GROUP_ALLOWLIST=123\nSOCIAL_GATE_ENABLED=true\n")
    settings = load_social_settings({"SOCIAL_GATE_GROUP_ALLOWLIST": "123"}, env_file=env_file)

    assert settings["SOCIAL_GATE_ENABLED"] == "true"
    assert "SOCIAL_GATE_GROUP_ALLOWLIST" not in settings


def test_explicit_dotenv_gate_bundle_preserves_external_stage_configuration(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_GATE_ENABLED=true\nSOCIAL_GATE_GROUP_ALLOWLIST=123\n")
    settings = load_social_settings({
        "SOCIAL_ENABLED": "true",
        "SOCIAL_BUFFER_ENABLED": "true",
        "SOCIAL_GATE_ENABLED": "false",
        "SOCIAL_GATE_GROUP_ALLOWLIST": "456",
        "SOCIAL_GATE_COOLDOWN_SECONDS": "5",
    }, env_file=env_file)

    assert settings["SOCIAL_ENABLED"] == settings["SOCIAL_BUFFER_ENABLED"] == "true"
    assert settings["SOCIAL_GATE_ENABLED"] == "true"
    assert settings["SOCIAL_GATE_GROUP_ALLOWLIST"] == "123"
    assert "SOCIAL_GATE_COOLDOWN_SECONDS" not in settings


def test_normalized_message_is_an_immutable_snapshot(message):
    with pytest.raises(FrozenInstanceError):
        message.text = "changed"
    assert isinstance(message.mentions, tuple)
    assert isinstance(message.segment_types, tuple)
    assert message.text not in repr(message)
    assert message.mentions[0] not in repr(message)


def test_social_configuration_defaults_to_no_groups():
    config = SocialConfig.from_env({}, env_file=None)
    assert config == SocialConfig(
        enabled=False, group_allowlist=frozenset(), max_message_chars=2000,
        dedup_ttl=300.0, dedup_max_entries=4096,
    )
    assert not SocialConfig.from_env({
        "SOCIAL_ENABLED": "true", "SOCIAL_GROUP_ALLOWLIST": "  ",
    }, env_file=None).group_allowlist


def test_social_environment_bundle_parses_and_normalizes_values(tmp_path):
    config = SocialConfig.from_env({
        "SOCIAL_ENABLED": " YES ",
        "SOCIAL_GROUP_ALLOWLIST": " 10001, 10002, 010001 ",
        "SOCIAL_MAX_MESSAGE_CHARS": "2500",
        "SOCIAL_DEDUP_TTL": "0.5",
        "SOCIAL_DEDUP_MAX_ENTRIES": "5",
    }, env_file=tmp_path / "absent.env")

    assert config == SocialConfig(
        enabled=True, group_allowlist=frozenset({10001, 10002}),
        max_message_chars=2500, dedup_ttl=0.5, dedup_max_entries=5,
    )
    with pytest.raises(FrozenInstanceError):
        config.enabled = False


def test_explicit_file_configuration_keeps_a_single_bundle(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_ENABLED=true\nSOCIAL_GROUP_ALLOWLIST=10001\n")

    config = SocialConfig.from_env({
        "SOCIAL_ENABLED": "false", "SOCIAL_GROUP_ALLOWLIST": "10002",
        "SOCIAL_DEDUP_TTL": "1",
    }, env_file=env_file)

    assert config == SocialConfig(enabled=True, group_allowlist=frozenset({10001}))


def test_file_disables_an_inherited_opt_in(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_ENABLED=false\n")

    assert SocialConfig.from_env({
        "SOCIAL_ENABLED": "true", "SOCIAL_GROUP_ALLOWLIST": "10002",
    }, env_file=env_file) == SocialConfig()


def test_opt_in_file_without_allowlist_does_not_use_stale_inherited_group(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_ENABLED=true\n")

    assert SocialConfig.from_env({
        "SOCIAL_GROUP_ALLOWLIST": "10002",
    }, env_file=env_file) == SocialConfig(enabled=True)


def test_environment_can_override_defaults_if_file_has_no_enable_flag(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_GROUP_ALLOWLIST=10001\n")
    with monkeypatch.context() as scoped:
        scoped.setenv("SOCIAL_ENABLED", "true")
        scoped.setenv("SOCIAL_GROUP_ALLOWLIST", "10002")
        config = SocialConfig.from_env(env_file=env_file)

    assert config.enabled
    assert config.group_allowlist == frozenset({10002})


@pytest.mark.parametrize("content", [b'SOCIAL_ENABLED="true', b"SOCIAL_ENABLED=\xff"])
def test_bad_file_fails_closed_with_safe_error(tmp_path, content):
    env_file = tmp_path / ".env"
    env_file.write_bytes(content)

    with pytest.raises(SocialConfigurationError, match=r"\.env") as error:
        SocialConfig.from_env({
            "SOCIAL_ENABLED": "true", "SOCIAL_GROUP_ALLOWLIST": "123456",
        }, env_file=env_file)
    assert "123456" not in str(error.value)
    assert error.value.__context__ is None


@pytest.mark.parametrize(("name", "value"), [
    ("SOCIAL_ENABLED", "other"),
    ("SOCIAL_GROUP_ALLOWLIST", "10001,"),
    ("SOCIAL_GROUP_ALLOWLIST", "10001;10002"),
    ("SOCIAL_GROUP_ALLOWLIST", "0"),
    ("SOCIAL_GROUP_ALLOWLIST", "-1"),
    ("SOCIAL_GROUP_ALLOWLIST", "１２３"),
    ("SOCIAL_GROUP_ALLOWLIST", str(2**63)),
    ("SOCIAL_MAX_MESSAGE_CHARS", "0"),
    ("SOCIAL_MAX_MESSAGE_CHARS", "20001"),
    ("SOCIAL_MAX_MESSAGE_CHARS", "1.5"),
    ("SOCIAL_DEDUP_TTL", "0"),
    ("SOCIAL_DEDUP_TTL", "NaN"),
    ("SOCIAL_DEDUP_TTL", "inf"),
    ("SOCIAL_DEDUP_TTL", "86401"),
    ("SOCIAL_DEDUP_MAX_ENTRIES", "0"),
    ("SOCIAL_DEDUP_MAX_ENTRIES", "65537"),
    ("SOCIAL_DEDUP_MAX_ENTRIES", "credential-like-private-value"),
])
def test_invalid_env_reports_only_the_field(name, value):
    with pytest.raises(SocialConfigurationError, match=name) as error:
        SocialConfig.from_env({"SOCIAL_ENABLED": "true", name: value}, env_file=None)

    assert error.value.__context__ is None
    assert "credential-like-private-value" not in str(error.value)


@pytest.mark.parametrize("kwargs", [
    {"enabled": 1},
    {"group_allowlist": {10001}},
    {"group_allowlist": frozenset({True})},
    {"group_allowlist": frozenset({2**63})},
    {"max_message_chars": True},
    {"dedup_ttl": float("-inf")},
    {"dedup_max_entries": 3.0},
])
def test_config_constructor_checks_types_and_bounds(kwargs):
    with pytest.raises(SocialConfigurationError):
        SocialConfig(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"ttl": 0},
    {"ttl": True},
    {"ttl": float("nan")},
    {"max_entries": True},
    {"max_entries": 65537},
])
def test_dedup_constructor_enforces_bounds(kwargs):
    with pytest.raises(SocialConfigurationError):
        MessageDeduplicator(**kwargs)


@pytest.mark.parametrize("changes", [
    {"platform": "other"},
    {"bot_id": "1235"},
    {"chat_type": "private"},
    {"chat_id": 2346},
    {"message_id": 4568},
])
def test_dedup_identity_is_scoped_to_platform_bot_chat_and_message(message, changes):
    dedup = MessageDeduplicator()
    assert dedup.accept(message)
    assert dedup.accept(replace(message, **changes))
    assert not dedup.accept(message)
    assert not dedup.accept(replace(message, sender_id=9999, text="another body"))
    assert len(dedup) == 2


def test_dedup_uses_first_seen_monotonic_time_and_inclusive_expiry(message):
    clock = FakeClock()
    dedup = MessageDeduplicator(ttl=5, clock=clock)
    assert dedup.accept(message)
    clock.now = 4.999
    assert not dedup.accept(replace(message, timestamp=99))
    assert len(dedup) == 1
    clock.now = 5
    assert len(dedup) == 0
    assert dedup.accept(message)


def test_dedup_evicts_oldest_key_without_refresh_on_repeat(message):
    clock = FakeClock()
    dedup = MessageDeduplicator(max_entries=2, clock=clock)
    second = replace(message, message_id=4568)
    third = replace(message, message_id=4569)

    assert dedup.accept(message)
    assert dedup.accept(second)
    assert not dedup.accept(message)
    assert dedup.accept(third)
    assert len(dedup) == 2
    assert not dedup.accept(second)
    assert dedup.accept(message)
    assert len(dedup) == 2


def test_dedup_keeps_only_message_identity_and_clock(message):
    dedup = MessageDeduplicator(clock=FakeClock())
    assert dedup.accept(message)
    assert dict(dedup._seen) == {("qq", "1234", "group", 2345, 4567): 0.0}


@pytest.mark.asyncio
async def test_concurrent_events_are_admitted_only_once(message):
    dedup = MessageDeduplicator()
    start = asyncio.Event()

    async def admit():
        await start.wait()
        return dedup.accept(message)

    tasks = [asyncio.create_task(admit()) for _ in range(64)]
    start.set()

    assert (await asyncio.gather(*tasks)).count(True) == 1
    assert len(dedup) == 1
