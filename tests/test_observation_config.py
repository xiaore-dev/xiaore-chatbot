from dataclasses import replace
from pathlib import Path

from dotenv import dotenv_values
import pytest

from chatbot.observation_config import ObservationConfig
from chatbot.perception import SocialConfigurationError, load_social_settings


def test_observation_defaults_deny_access_and_match_template():
    example = Path(__file__).parents[1] / ".env.example"
    config = ObservationConfig.from_settings(dotenv_values(example, interpolate=False))
    assert config == ObservationConfig()
    assert not config.enabled and not config.group_allowlist
    assert not config.address_aliases and not config.matches_direct_address("小热，在吗？")
    assert (config.quiet_seconds, config.max_wait_seconds, config.min_messages, config.max_messages) == (1.5, 5, 3, 12)
    assert (config.cooldown_seconds, config.max_per_group_hour, config.max_global_hour) == (15, 10, 60)
    assert (config.max_pending_groups, config.state_ttl, config.max_tracked_groups) == (64, 600, 64)


def test_observation_reads_all_settings_as_one_bundle():
    settings = {
        "ENABLED": "true", "GROUP_ALLOWLIST": "31002,31003,31002",
        "QUIET_SECONDS": "0.5", "MAX_WAIT_SECONDS": "6.25", "MIN_MESSAGES": "2",
        "MAX_MESSAGES": "16", "COOLDOWN_SECONDS": "23.5", "MAX_PER_GROUP_HOUR": "8",
        "MAX_GLOBAL_HOUR": "16", "MAX_PENDING_GROUPS": "12", "STATE_TTL": "1200",
        "MAX_TRACKED_GROUPS": "32",
    }
    config = ObservationConfig.from_settings({
        f"SOCIAL_OBSERVATION_{key}": value for key, value in settings.items()
    })
    assert config == ObservationConfig(
        enabled=True, group_allowlist=frozenset({31002, 31003}), quiet_seconds=0.5, max_wait_seconds=6.25,
        min_messages=2, max_messages=16, cooldown_seconds=23.5, max_per_group_hour=8,
        max_global_hour=16, max_pending_groups=12, state_ttl=1200, max_tracked_groups=32,
    )
    assert "31002" not in repr(config)


@pytest.mark.parametrize("text", [
    "小热", "小热？", "小热在吗", "小热你怎么看？", "小热，你怎么看？", "小热 你怎么看？", " 小热：在吗？ ",
    "我要小热回答我", "请小热帮我确认一下", "麻烦小热解释一下", "@小热 你怎么看？", "＠ 小热？",
    "krYPTon, what do you think?", "我要 Krypton 回答我",
    "- 小热", "- 小热，你怎么看？", "* 小热在吗？", "•\t小热",
])
def test_configured_aliases_recognize_direct_address(text):
    config = ObservationConfig.from_settings({"SOCIAL_OBSERVATION_ADDRESS_ALIASES": " 小热, Krypton "})
    assert config.address_aliases == frozenset({"小热", "Krypton"})
    assert config.matches_direct_address(text)


@pytest.mark.parametrize("text", [
    "小热猫，你怎么看？", "小热今天不在群里", "小热说他今天休息", "这个观点是小热提出的", "我看到小热了",
    "我要小热的回答", "请小热猫帮我看看", "我在跟小热聊天", "有人说小热在吗", "我想问小热的近况",
    "“小热，你怎么看？”", "[CQ:at,qq=123]小热", "小热 /agent help", "@小热 /agent help",
    "小热， /agent help", "请小热：/agent help", "@小热bot /agent help", "KryptonX, hello", "/agent 小热",
    "-小热", "> - 小热", "- > 小热", "- 他说小热在吗", "- 小热说他今天休息", "- 小热 /agent help",
])
def test_alias_search_excludes_chatter_about_bot_and_commands(text):
    config = ObservationConfig(address_aliases=frozenset({"小热", "Krypton"}))
    assert not config.matches_direct_address(text)


@pytest.mark.parametrize("value", ["小热,,Krypton", "小热,", "小热/agent", "小热\n另一行", "_", "热" * 33, "热," * 8 + "猫", 1])
def test_invalid_address_aliases_fail_configuration_without_exposing_input(value):
    with pytest.raises(SocialConfigurationError, match="SOCIAL_OBSERVATION_ADDRESS_ALIASES") as error:
        ObservationConfig.from_settings({"SOCIAL_OBSERVATION_ADDRESS_ALIASES": value})
    assert "小热" not in str(error.value)


@pytest.mark.parametrize(("setting", "value"), [
    ("ENABLED", "unsupported"), ("GROUP_ALLOWLIST", "private-value"), ("GROUP_ALLOWLIST", "0"),
    ("QUIET_SECONDS", "NaN"), ("QUIET_SECONDS", "0"), ("QUIET_SECONDS", "6"),
    ("MAX_WAIT_SECONDS", "61"), ("COOLDOWN_SECONDS", "inf"), ("COOLDOWN_SECONDS", "3601"),
    ("STATE_TTL", "-1"), ("STATE_TTL", "86401"), ("MIN_MESSAGES", "13"),
    ("MAX_MESSAGES", "65"), ("MAX_MESSAGES", "3.5"), ("MAX_MESSAGES", "2"),
    ("MAX_PER_GROUP_HOUR", "1001"), ("MAX_GLOBAL_HOUR", "10001"),
    ("MAX_PENDING_GROUPS", "257"), ("MAX_TRACKED_GROUPS", "0"),
])
def test_invalid_observation_settings_reject_without_input_values(setting, value):
    key = f"SOCIAL_OBSERVATION_{setting}"
    with pytest.raises(SocialConfigurationError, match=key) as error:
        ObservationConfig.from_settings({key: value})
    if value == "private-value":
        assert value not in str(error.value)


@pytest.mark.parametrize(("field", "value"), [
    ("enabled", 1),
    ("group_allowlist", {123}),
    ("group_allowlist", frozenset({True})),
    ("group_allowlist", frozenset(range(1, 258))),
    ("group_allowlist", frozenset({2**63})),
    ("quiet_seconds", True),
    ("min_messages", 3.0),
])
def test_invalid_constructor_inputs_are_rejected(field, value):
    with pytest.raises(SocialConfigurationError, match=field.upper()):
        replace(ObservationConfig(), **{field: value})


def test_explicit_observation_file_switch_blocks_environment_overrides(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_OBSERVATION_ENABLED=false\nSOCIAL_OBSERVATION_STATE_TTL=360\n")
    settings = load_social_settings({
        "SOCIAL_OBSERVATION_ENABLED": "true",
        "SOCIAL_OBSERVATION_STATE_TTL": "120",
        "SOCIAL_OBSERVATION_GROUP_ALLOWLIST": "12",
        "SOCIAL_GATE_ENABLED": "true",
    }, env_file=env_file)
    assert settings["SOCIAL_GATE_ENABLED"] == "true"
    assert ObservationConfig.from_settings(settings) == ObservationConfig(state_ttl=360)


def test_observation_inherits_environment_before_local_bundle_ownership(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SOCIAL_OBSERVATION_STATE_TTL=360\n")
    settings = load_social_settings({
        "SOCIAL_OBSERVATION_ENABLED": "true",
        "SOCIAL_OBSERVATION_STATE_TTL": "120",
    }, env_file=env_file)
    assert ObservationConfig.from_settings(settings) == ObservationConfig(enabled=True, state_ttl=120)
