import os
from dataclasses import FrozenInstanceError

import pytest

from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import LLMConfigurationError
from chatbot.agent.session import SessionConfig


@pytest.fixture
def enabled_env():
    return {
        "AGENT_ENABLED": "true",
        "AGENT_API_KEY": "fake-agent-key-never-use",
        "AGENT_BASE_URL": "https://model.example.invalid/custom/v1",
        "AGENT_MODEL": "custom/test-model",
    }


def test_agent_is_disabled_by_default():
    config = AgentConfig.from_env({}, env_file=None)

    assert not config.enabled
    assert config.timeout == 30.0
    assert config.max_retries == 0
    assert config.api_key == config.base_url == config.model == ""


@pytest.mark.parametrize("value", ["false", "NO", " off ", "0", ""])
def test_disabled_agent_ignores_missing_and_invalid_model_settings(value):
    config = AgentConfig.from_env({
        "AGENT_ENABLED": value,
        "AGENT_BASE_URL": "not a URL",
        "AGENT_LLM_TIMEOUT": "NaN",
        "AGENT_LLM_MAX_RETRIES": "-1",
    }, env_file=None)

    assert config == AgentConfig()


@pytest.mark.parametrize("value", ["true", "YES", " On ", "1"])
def test_enabled_configuration_parses_values_and_is_immutable(enabled_env, value):
    config = AgentConfig.from_env({
        **enabled_env,
        "AGENT_ENABLED": value,
        "AGENT_LLM_TIMEOUT": "0.75",
        "AGENT_LLM_MAX_RETRIES": "2",
    }, env_file=None)

    assert config.enabled
    assert config.api_key == enabled_env["AGENT_API_KEY"]
    assert config.base_url == enabled_env["AGENT_BASE_URL"]
    assert config.model == enabled_env["AGENT_MODEL"]
    assert config.timeout == 0.75
    assert config.max_retries == 2
    with pytest.raises(FrozenInstanceError):
        config.model = "other"


def test_unrecognized_enabled_value_is_a_configuration_error():
    with pytest.raises(LLMConfigurationError, match="AGENT_ENABLED"):
        AgentConfig.from_env({"AGENT_ENABLED": "maybe"}, env_file=None)


@pytest.mark.parametrize("key", ["AGENT_API_KEY", "AGENT_BASE_URL", "AGENT_MODEL"])
def test_enabled_configuration_requires_each_model_setting(enabled_env, key):
    del enabled_env[key]

    with pytest.raises(LLMConfigurationError, match=key):
        AgentConfig.from_env(enabled_env, env_file=None)


@pytest.mark.parametrize("url", [
    "https://model.example.invalid",
    "http://localhost:11434/v1",
    "http://127.0.0.1:8000/service/v1/",
    "http://[::1]:8000/v1",
    "https://模型.example/v1",
])
def test_accepts_http_https_and_local_model_urls(enabled_env, url):
    config = AgentConfig.from_env({**enabled_env, "AGENT_BASE_URL": url}, env_file=None)

    assert config.base_url == url


@pytest.mark.parametrize("url", [
    "localhost:8000/v1",
    "ftp://localhost/v1",
    "https:///v1",
    "http://bad host/v1",
    "http://localhost:seven/v1",
    "http://localhost:65536/v1",
    "http://[::1/v1",
    "http://😀.example/v1",
    "http://user:password@localhost/v1",
    "http://localhost/v1?session=private",
    "http://localhost/v1#fragment",
])
def test_rejects_malformed_or_credentialed_base_urls(enabled_env, url):
    with pytest.raises(LLMConfigurationError, match="AGENT_BASE_URL"):
        AgentConfig.from_env({**enabled_env, "AGENT_BASE_URL": url}, env_file=None)


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "inf", "1e1000", "not-a-number", ""])
def test_rejects_invalid_timeout(enabled_env, value):
    with pytest.raises(LLMConfigurationError, match="AGENT_LLM_TIMEOUT"):
        AgentConfig.from_env({**enabled_env, "AGENT_LLM_TIMEOUT": value}, env_file=None)


@pytest.mark.parametrize("value", ["-1", "1.5", "not-an-integer", ""])
def test_rejects_invalid_retry_count(enabled_env, value):
    with pytest.raises(LLMConfigurationError, match="AGENT_LLM_MAX_RETRIES"):
        AgentConfig.from_env({**enabled_env, "AGENT_LLM_MAX_RETRIES": value}, env_file=None)


def test_environment_values_override_dotenv_without_changing_process_environment(
    tmp_path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "AGENT_ENABLED=true\n"
        "AGENT_API_KEY=file-key\n"
        "AGENT_BASE_URL=http://127.0.0.1:8000/v1\n"
        "AGENT_MODEL=file-model\n"
        "AGENT_LLM_TIMEOUT=15\n",
        encoding="utf-8",
    )
    for key in ("AGENT_ENABLED", "AGENT_API_KEY", "AGENT_BASE_URL", "AGENT_MODEL",
                "AGENT_LLM_TIMEOUT", "AGENT_LLM_MAX_RETRIES"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_MODEL", "env-model")

    config = AgentConfig.from_env()

    assert config.enabled
    assert config.api_key == "file-key"
    assert config.base_url == "http://127.0.0.1:8000/v1"
    assert config.model == "env-model"
    assert config.timeout == 15.0
    assert config.max_retries == 0
    assert "AGENT_API_KEY" not in os.environ


def test_project_dotenv_model_settings_are_selected_together(enabled_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "AGENT_ENABLED=true\n"
        "AGENT_API_KEY=project-key\n"
        "AGENT_BASE_URL=https://project.example.invalid/v1\n"
        "AGENT_MODEL=project-model\n"
        "AGENT_LLM_TIMEOUT=12\n"
        "AGENT_LLM_MAX_RETRIES=2\n"
        "AGENT_SESSION_MAX_TURNS=4\n",
        encoding="utf-8",
    )
    inherited = {
        **enabled_env,
        "AGENT_ENABLED": "false",
        "AGENT_API_KEY": "invalid shell key",
        "AGENT_LLM_TIMEOUT": "99",
        "AGENT_LLM_MAX_RETRIES": "9",
        "AGENT_SESSION_MAX_TURNS": "6",
    }

    config = AgentConfig.from_env(inherited, env_file=env_file, prefer_file_model=True)

    assert config == AgentConfig(
        enabled=True, api_key="project-key", base_url="https://project.example.invalid/v1",
        model="project-model", timeout=12, max_retries=2, session=SessionConfig(max_turns=6),
    )


@pytest.mark.parametrize("key", ["AGENT_API_KEY", "AGENT_BASE_URL", "AGENT_MODEL"])
def test_incomplete_project_model_settings_do_not_use_shell_values(enabled_env, tmp_path, key):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "".join(f"{name}={value}\n" for name, value in enabled_env.items() if name != key),
        encoding="utf-8",
    )

    with pytest.raises(LLMConfigurationError, match=key):
        AgentConfig.from_env(enabled_env, env_file=env_file, prefer_file_model=True)


def test_project_dotenv_can_explicitly_disable_shell_agent(enabled_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("AGENT_ENABLED=false\n", encoding="utf-8")

    assert AgentConfig.from_env(enabled_env, env_file=env_file, prefer_file_model=True) == AgentConfig()


def test_environment_only_model_settings_when_dotenv_has_no_enable_flag(enabled_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("AGENT_MODEL=project-model\nAGENT_SESSION_MAX_TURNS=4\n", encoding="utf-8")

    config = AgentConfig.from_env(enabled_env, env_file=env_file, prefer_file_model=True)

    assert config.enabled
    assert config.model == enabled_env["AGENT_MODEL"]
    assert config.session.max_turns == 4


def test_invalid_dotenv_encoding_uses_a_safe_configuration_error(tmp_path):
    env_file = tmp_path / "invalid.env"
    env_file.write_bytes(b"AGENT_API_KEY=fake-key\xff\n")

    with pytest.raises(LLMConfigurationError, match="无法读取 Agent 的 .env") as error:
        AgentConfig.from_env({}, env_file=env_file)

    assert error.value.__context__ is None


def test_configuration_representations_and_diagnostics_redact_credentials(enabled_env, caplog):
    key = enabled_env["AGENT_API_KEY"]
    config = AgentConfig.from_env(enabled_env, env_file=None)

    assert key not in repr(config)
    assert key not in str(config)
    with pytest.raises(LLMConfigurationError) as error:
        AgentConfig.from_env({**enabled_env, "AGENT_LLM_TIMEOUT": key}, env_file=None)

    assert key not in repr(error.value)
    assert error.value.__context__ is None
    assert key not in caplog.text


def test_session_settings_env_overrides_dotenv(enabled_env, tmp_path):
    assert AgentConfig.from_env(enabled_env, env_file=None).session == SessionConfig()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "AGENT_SESSION_MAX_TURNS=4\n"
        "AGENT_SESSION_MAX_CHARS=5700\n"
        "AGENT_SESSION_IDLE_TIMEOUT=2.5\n"
        "AGENT_SESSION_MAX_SESSIONS=17\n",
        encoding="utf-8",
    )
    config = AgentConfig.from_env(
        {**enabled_env, "AGENT_SESSION_MAX_TURNS": "6"}, env_file=env_file,
    )
    assert config.session == SessionConfig(max_turns=6, max_chars=5700, idle_timeout=2.5, max_sessions=17)


def test_group_queue_setting_is_opt_in_and_env_overrides_dotenv(enabled_env, tmp_path):
    assert not AgentConfig.from_env(enabled_env, env_file=None).group_queue_enabled
    env_file = tmp_path / ".env"
    env_file.write_text("AGENT_GROUP_QUEUE_ENABLED=true\n", encoding="utf-8")
    assert AgentConfig.from_env(enabled_env, env_file=env_file).group_queue_enabled
    override = {**enabled_env, "AGENT_GROUP_QUEUE_ENABLED": "false"}
    assert not AgentConfig.from_env(override, env_file=env_file).group_queue_enabled
    with pytest.raises(LLMConfigurationError, match="AGENT_GROUP_QUEUE_ENABLED"):
        AgentConfig.from_env({**enabled_env, "AGENT_GROUP_QUEUE_ENABLED": "invalid"}, env_file=None)


@pytest.mark.parametrize(("key", "value"), [
    ("MAX_TURNS", "0"),
    ("MAX_CHARS", "1.5"),
    ("IDLE_TIMEOUT", "nan"),
    ("IDLE_TIMEOUT", "inf"),
    ("IDLE_TIMEOUT", "-0.1"),
    ("MAX_SESSIONS", "invalid"),
])
def test_invalid_session_settings_report_only_the_setting_name(enabled_env, key, value):
    name = f"AGENT_SESSION_{key}"
    with pytest.raises(LLMConfigurationError, match=name) as error:
        AgentConfig.from_env({**enabled_env, name: value}, env_file=None)
    assert error.value.__context__ is None
