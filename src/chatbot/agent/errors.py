class LLMError(Exception):
    """An Agent-facing error with a safe message and optional HTTP status."""

    category = "llm"

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMConfigurationError(LLMError):
    category = "configuration"


class LLMConnectionError(LLMError):
    category = "connection"


class LLMTimeoutError(LLMError):
    category = "timeout"


class LLMAuthenticationError(LLMError):
    category = "authentication"


class LLMRateLimitError(LLMError):
    category = "rate_limit"


class LLMRequestError(LLMError):
    category = "request"


class LLMServerError(LLMError):
    category = "server"


class LLMResponseError(LLMError):
    category = "response"


class LLMClientClosedError(LLMError):
    category = "closed"
