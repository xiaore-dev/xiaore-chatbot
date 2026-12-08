import asyncio
import logging
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from .budget import TurnBudget
from .llm_client import LLMClient
from .react import ReActEngine, RunResult, RunStatus
from .tool_registry import ToolRegistry
from .tools import QQ_TOOLS


logger = logging.getLogger(__name__)
MAX_TASK_CHARS = 2000
MAX_REPLY_CHARS = 1500
SYSTEM_PROMPT = (
    "你是 QQ 机器人的任务助手。请简洁回复。涉及当前时间、计算、掷骰子、"
    "抛硬币或随机选择时，请使用相应工具。只有收到成功工具回执才可报告其实际结果。"
)


@dataclass(frozen=True)
class SessionKey:
    bot_id: str
    kind: Literal["private", "group"]
    chat_id: int


@dataclass(frozen=True)
class AgentRequest:
    session: SessionKey
    task: str = field(repr=False)
    turn_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class AgentReply:
    reason: str
    text: str = field(repr=False)


def _reply(result: RunResult) -> AgentReply:
    match result.status:
        case RunStatus.TIMED_OUT:
            return AgentReply(result.reason, "Agent 请求超时，请稍后再试。")
        case RunStatus.BUDGET_EXHAUSTED:
            return AgentReply(result.reason, "Agent 已达到本次调用上限。")
        case RunStatus.FAILED:
            return AgentReply(result.reason, "Agent 模型调用失败，请稍后再试。")
    if result.tool_failures:
        return AgentReply("tool_failed", "Agent 本次有工具调用失败，请检查任务后再试。")
    text = (result.reply or "").strip()
    if len(text) > MAX_REPLY_CHARS:
        text = text[:MAX_REPLY_CHARS - 1] + "…"
    return AgentReply(result.reason, text)


class AgentService:
    """Own the model client and admit turns on a single event loop."""

    def __init__(
        self, client: LLMClient, registry: ToolRegistry, *,
        budget: TurnBudget = TurnBudget(), max_concurrent: int = 3,
    ) -> None:
        self._client = client
        self._engine = ReActEngine(client, registry)
        self._budget = budget
        self._max_concurrent = max_concurrent
        self._active: dict[SessionKey, asyncio.Task] = {}
        self._closing = False
        self._close_lock = asyncio.Lock()

    async def run(self, request: AgentRequest) -> AgentReply:
        clock = asyncio.get_running_loop().time
        started = clock()
        session = request.session
        reason = "cancelled"
        try:
            if self._closing:
                reason = "closing"
                return AgentReply(reason, "Agent 正在关闭，请稍后再试。")
            if session in self._active or len(self._active) >= self._max_concurrent:
                reason = "busy"
                return AgentReply(reason, "Agent 正忙，请稍后再试。")

            # Admission and reservation are one event-loop step.
            task = asyncio.current_task()
            assert task is not None
            self._active[session] = task
            try:
                result = await self._engine.run(
                    [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": request.task},
                    ],
                    allowed_tools=QQ_TOOLS, budget=self._budget, turn_id=request.turn_id,
                )
                reply = _reply(result)
                reason = reply.reason
                return reply
            except Exception:
                reason = "internal_error"
                return AgentReply(reason, "Agent 处理失败，请稍后再试。")
            finally:
                del self._active[session]
        finally:
            logger.info(
                "agent_request turn_id=%s chat_type=%s reason=%s elapsed=%.3f",
                request.turn_id, session.kind, reason, clock() - started,
            )

    async def aclose(self) -> None:
        async with self._close_lock:
            if self._closing:
                return
            self._closing = True
            tasks = tuple(self._active.values())
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await self._client.aclose()
