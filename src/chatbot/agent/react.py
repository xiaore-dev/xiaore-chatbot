import asyncio
import logging
from collections.abc import Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .budget import TurnBudget
from .errors import LLMResponseError, LLMTimeoutError
from .llm_client import LLMClient, LLMResponse, ToolCall
from .tool_registry import ToolRegistry


logger = logging.getLogger(__name__)


class RunStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    BUDGET_EXHAUSTED = "budget_exhausted"


class TerminationReason(StrEnum):
    FINAL_REPLY = "final_reply"
    INVALID_RESPONSE = "invalid_response"
    MODEL_ERROR = "model_error"
    MODEL_TIMEOUT = "model_timeout"
    TOTAL_TIMEOUT = "total_timeout"
    MODEL_BUDGET = "model_budget"
    TOOL_BUDGET = "tool_budget"


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    reason: TerminationReason
    reply: str | None = field(repr=False)
    model_calls: int
    tool_calls: int
    elapsed_seconds: float
    tool_failures: int = 0
    recovered_tool_failures: int = 0


class ReActEngine:
    """Run one turn of Chat Completions tool calling with a per-run allowlist."""

    def __init__(self, llm: LLMClient, registry: ToolRegistry) -> None:
        self._llm = llm
        self._registry = registry

    async def run(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        allowed_tools: Collection[str] = (),
        budget: TurnBudget = TurnBudget(),
        turn_id: str | None = None,
    ) -> RunResult:
        clock = asyncio.get_running_loop().time
        started = clock()
        deadline = started + budget.total_timeout
        model_calls = 0
        tool_calls = 0
        tool_failures = 0
        recovered_tool_failures = 0
        rejected_tool = None
        rejected_attempts = 0

        def finish(
            status: RunStatus, reason: TerminationReason, reply: str | None = None,
        ) -> RunResult:
            elapsed = clock() - started
            logger.info(
                "agent_run turn_id=%s status=%s reason=%s model_calls=%d tool_calls=%d elapsed=%.3f",
                turn_id, status, reason, model_calls, tool_calls, elapsed,
            )
            return RunResult(
                status, reason, reply, model_calls, tool_calls, elapsed,
                tool_failures=tool_failures, recovered_tool_failures=recovered_tool_failures,
            )

        history = deepcopy(list(messages))
        call_ids = {
            call["id"]
            for message in history if message["role"] == "assistant"
            for call in (message.get("tool_calls") or ())
        }
        schemas = self._registry.schemas(allowed_tools)
        bound_tools = frozenset(schema["function"]["name"] for schema in schemas)

        try:
            while True:
                if clock() >= deadline:
                    return finish(RunStatus.TIMED_OUT, TerminationReason.TOTAL_TIMEOUT)
                if model_calls >= budget.max_model_calls:
                    return finish(RunStatus.BUDGET_EXHAUSTED, TerminationReason.MODEL_BUDGET)

                model_calls += 1
                model_started = clock()
                timer = asyncio.timeout_at(deadline)
                response = None
                model_error = None
                try:
                    async with timer:
                        response = await self._llm.chat(deepcopy(history), deepcopy(schemas) or None)
                except asyncio.CancelledError:
                    logger.info("agent_model turn_id=%s call=%d status=cancelled", turn_id, model_calls)
                    raise
                except (TimeoutError, LLMTimeoutError):
                    model_error = TerminationReason.MODEL_TIMEOUT
                except LLMResponseError:
                    model_error = TerminationReason.INVALID_RESPONSE
                except Exception:
                    model_error = TerminationReason.MODEL_ERROR

                if timer.expired() or clock() >= deadline:
                    model_error = TerminationReason.TOTAL_TIMEOUT
                if model_error is None and not _valid_response(response, call_ids):
                    model_error = TerminationReason.INVALID_RESPONSE
                usage = response.usage if isinstance(response, LLMResponse) else None
                logger.info(
                    "agent_model turn_id=%s call=%d status=%s usage=%s elapsed=%.3f",
                    turn_id, model_calls, model_error or "ok", usage, clock() - model_started,
                )
                if model_error in (TerminationReason.TOTAL_TIMEOUT, TerminationReason.MODEL_TIMEOUT):
                    return finish(RunStatus.TIMED_OUT, model_error)
                if model_error is not None:
                    return finish(RunStatus.FAILED, model_error)

                if not response.tool_calls:
                    return finish(RunStatus.COMPLETED, TerminationReason.FINAL_REPLY, response.content)

                history.append(response.to_assistant_message())
                single_call = len(response.tool_calls) == 1
                for call in response.tool_calls:
                    tool_started = clock()
                    remaining = deadline - tool_started
                    if remaining <= 0:
                        return finish(RunStatus.TIMED_OUT, TerminationReason.TOTAL_TIMEOUT)
                    if tool_calls >= budget.max_tool_calls:
                        return finish(RunStatus.BUDGET_EXHAUSTED, TerminationReason.TOOL_BUDGET)

                    tool_calls += 1
                    tool_name = call.name if call.name in bound_tools else "unbound"
                    try:
                        async with asyncio.timeout_at(deadline):
                            result = await self._registry.execute(
                                call.name, call.arguments, allowed_tools=bound_tools,
                                timeout=min(remaining, budget.tool_timeout),
                            )
                    except asyncio.CancelledError:
                        logger.info(
                            "agent_tool turn_id=%s attempt=%d tool=%s status=cancelled",
                            turn_id, tool_calls, tool_name,
                        )
                        raise
                    except TimeoutError:
                        logger.info(
                            "agent_tool turn_id=%s attempt=%d tool=%s status=total_timeout elapsed=%.3f",
                            turn_id, tool_calls, tool_name, clock() - tool_started,
                        )
                        return finish(RunStatus.TIMED_OUT, TerminationReason.TOTAL_TIMEOUT)
                    logger.info(
                        "agent_tool turn_id=%s attempt=%d tool=%s status=%s elapsed=%.3f",
                        turn_id, tool_calls, tool_name, result.code or "ok", clock() - tool_started,
                    )
                    tool_failures += int(not result.ok)
                    # Associate a correction only with consecutive single calls to
                    # the same tool that were rejected before the handler could run.
                    if not single_call or call.name != rejected_tool:
                        rejected_tool = None
                        rejected_attempts = 0
                    if single_call and result.code in {"invalid_json", "invalid_arguments"}:
                        rejected_tool = call.name
                        rejected_attempts += 1
                    else:
                        if result.ok:
                            recovered_tool_failures += rejected_attempts
                        rejected_tool = None
                        rejected_attempts = 0
                    history.append({
                        "role": "tool", "tool_call_id": call.id, "content": result.to_json(),
                    })
                    call_ids.add(call.id)
        except asyncio.CancelledError:
            logger.info(
                "agent_run turn_id=%s status=cancelled reason=caller_cancelled "
                "model_calls=%d tool_calls=%d elapsed=%.3f",
                turn_id, model_calls, tool_calls, clock() - started,
            )
            raise


def _valid_response(response: object, used_ids: set[str]) -> bool:
    if not isinstance(response, LLMResponse):
        return False
    if response.content is not None and not isinstance(response.content, str):
        return False
    if not isinstance(response.tool_calls, tuple):
        return False
    if not response.tool_calls:
        return response.finish_reason in (None, "stop") and bool(response.content and response.content.strip())
    if response.finish_reason not in (None, "stop", "tool_calls"):
        return False

    response_ids = set()
    for call in response.tool_calls:
        if (
            not isinstance(call, ToolCall)
            or not isinstance(call.id, str) or not call.id.strip()
            or not isinstance(call.name, str)
            or not isinstance(call.arguments, str)
            or call.id in used_ids or call.id in response_ids
        ):
            return False
        response_ids.add(call.id)
    return True
