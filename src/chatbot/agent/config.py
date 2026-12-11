from collections.abc import Mapping
from dataclasses import dataclass, field
from os import PathLike, environ as process_environ
from sys import float_info
from urllib.parse import urlsplit

from dotenv import dotenv_values
from httpx2 import URL, InvalidURL

from .errors import LLMConfigurationError
from .session import SessionConfig


_TIMEOUT_ERROR = "AGENT_LLM_TIMEOUT 必须是有限的正数"
_RETRIES_ERROR = "AGENT_LLM_MAX_RETRIES 必须是非负整数"


def _read_env_file(env_file: str | PathLike[str]) -> dict[str, str | None]:
    try:
        return dotenv_values(env_file, encoding="utf-8", interpolate=False)
    except (OSError, UnicodeError):
        pass
    raise LLMConfigurationError("无法读取 Agent 的 .env 配置文件")


def _parse_enabled(value: str, name: str = "AGENT_ENABLED") -> bool:
    value = value.lower()
    if value in {"true", "yes", "on", "1"}:
        return True
    if value in {"", "false", "no", "off", "0"}:
        return False
    raise LLMConfigurationError(f"{name} 必须是布尔值")


def _parse_timeout(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        pass
    raise LLMConfigurationError(_TIMEOUT_ERROR)


def _parse_retries(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        pass
    raise LLMConfigurationError(_RETRIES_ERROR)


def _parse_positive[Number: (int, float)](
    value: str, name: str, convert: type[Number],
) -> Number:
    try:
        number = convert(value)
    except ValueError:
        pass
    else:
        if number > 0 and (convert is int or number <= float_info.max):
            return number
    expected = "正整数" if convert is int else "有限的正数"
    raise LLMConfigurationError(f"{name} 必须是{expected}")


def _is_valid_base_url(value: str) -> bool:
    if not isinstance(value, str) or any(
        char in "\\?#" or char.isspace() or ord(char) < 32 or ord(char) == 127
        for char in value
    ):
        return False

    try:
        parts = urlsplit(value)
        port = parts.port
        # Use the SDK transport's URL parser as well to check IDNA hostnames.
        URL(value)
    except (ValueError, InvalidURL):
        return False

    return (
        parts.scheme in {"http", "https"}
        and bool(parts.hostname)
        and parts.username is None
        and not parts.netloc.endswith(":")
        and (port is None or port > 0)
    )


@dataclass(frozen=True)
class AgentConfig:
    enabled: bool = False
    api_key: str = field(default="", repr=False)
    base_url: str = field(default="", repr=False)
    model: str = field(default="", repr=False)
    timeout: float = 30.0
    max_retries: int = 0
    session: SessionConfig = SessionConfig()
    group_queue_enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise LLMConfigurationError("AGENT_ENABLED 必须是布尔值")
        if not isinstance(self.group_queue_enabled, bool):
            raise LLMConfigurationError("AGENT_GROUP_QUEUE_ENABLED 必须是布尔值")
        if not self.enabled:
            return

        if not isinstance(self.api_key, str) or not self.api_key or any(
            not "!" <= char <= "~" for char in self.api_key
        ):
            raise LLMConfigurationError("AGENT_API_KEY 必须是非空且不含空白的 ASCII 令牌")
        if not _is_valid_base_url(self.base_url):
            raise LLMConfigurationError("AGENT_BASE_URL 必须是 HTTP 或 HTTPS 服务基址")
        if not isinstance(self.model, str) or not self.model.strip():
            raise LLMConfigurationError("AGENT_MODEL 不能为空")
        if type(self.timeout) not in {float, int} or not 0 < self.timeout <= float_info.max:
            raise LLMConfigurationError(_TIMEOUT_ERROR)
        if type(self.max_retries) is not int or self.max_retries < 0:
            raise LLMConfigurationError(_RETRIES_ERROR)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        env_file: str | PathLike[str] | None = ".env",
        prefer_file_model: bool = False,
    ) -> "AgentConfig":
        """Allow callers to use the dotenv model settings as a single configuration."""
        file_values = _read_env_file(env_file) if env_file is not None else {}
        values = file_values.copy()
        values.update(process_environ if environ is None else environ)
        model_values = file_values if prefer_file_model and "AGENT_ENABLED" in file_values else values

        def setting(source: Mapping[str, str | None], name: str, default: str = "") -> str:
            value = source.get(name)
            return default if value is None else value.strip()

        def model_setting(name: str, default: str = "") -> str:
            return setting(model_values, name, default)

        if not _parse_enabled(model_setting("AGENT_ENABLED")):
            return cls()

        def session_setting[Number: (int, float)](key: str, default: Number) -> Number:
            name = f"AGENT_SESSION_{key}"
            return _parse_positive(setting(values, name, str(default)), name, type(default))

        defaults = SessionConfig()
        return cls(
            enabled=True,
            api_key=model_setting("AGENT_API_KEY"),
            base_url=model_setting("AGENT_BASE_URL"),
            model=model_setting("AGENT_MODEL"),
            timeout=_parse_timeout(model_setting("AGENT_LLM_TIMEOUT", "30")),
            max_retries=_parse_retries(model_setting("AGENT_LLM_MAX_RETRIES", "0")),
            group_queue_enabled=_parse_enabled(setting(values, "AGENT_GROUP_QUEUE_ENABLED"), "AGENT_GROUP_QUEUE_ENABLED"),
            session=SessionConfig(
                max_turns=session_setting("MAX_TURNS", defaults.max_turns),
                max_chars=session_setting("MAX_CHARS", defaults.max_chars),
                idle_timeout=session_setting("IDLE_TIMEOUT", defaults.idle_timeout),
                max_sessions=session_setting("MAX_SESSIONS", defaults.max_sessions),
            ),
        )
