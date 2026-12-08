import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import uuid4

from chatbot.social_context import SocialContext

from .budget import TurnBudget
from .llm_client import LLMClient
from .react import ReActEngine, RunResult, RunStatus, TerminationReason
from .session import ConversationHistory, SessionKey, SessionManager, SessionRejection, build_context
from .tool_registry import ToolRegistry
from .tools import QQ_TOOLS


logger = logging.getLogger(__name__)
MAX_TASK_CHARS = 2000
MAX_REPLY_CHARS = 1500
MAX_SOCIAL_INPUT_BYTES = 65536
SYSTEM_PROMPT = (
    "你是 QQ 机器人的任务助手。请简洁回复。涉及当前时间、计算、掷骰子、"
    "抛硬币或随机选择时，请使用相应工具。只有收到成功工具回执才可报告其实际结果。"
)


@dataclass(frozen=True)
class AgentRequest:
    session: SessionKey
    task: str = field(repr=False)
    turn_id: str = field(default_factory=lambda: uuid4().hex)
    social_context: SocialContext | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AgentReply:
    reason: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    message_id: int


type DeliverReply = Callable[[AgentReply], Awaitable[bool | DeliveryReceipt]]
type ConfirmedReply = Callable[[AgentReply, DeliveryReceipt], None]
type ChatSlot = tuple[str, str, str, int]

_BUSY = AgentReply("busy", "Agent 正忙，请稍后再试。")
_CLOSING = AgentReply("closing", "Agent 正在关闭，请稍后再试。")
_CAPACITY = AgentReply("session_capacity", "Agent 会话容量已满，请稍后再试。")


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


def _json_size(messages: list[dict[str, str]]) -> int:
    return len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _model_messages(
    request: AgentRequest, history: ConversationHistory,
) -> tuple[list[dict[str, str]], ConversationHistory]:
    context = request.social_context
    if context is None:
        return build_context(SYSTEM_PROMPT, history, request.task), history

    base = build_context(SYSTEM_PROMPT, ConversationHistory(), context.payload)
    remaining = MAX_SOCIAL_INPUT_BYTES - _json_size(base)
    if remaining < 0:
        raise ValueError("Social context could not fit in the model request.")

    kept = []
    for turn in reversed(history.turns):
        pair = [{"role": "user", "content": turn.user}, {"role": "assistant", "content": turn.assistant}]
        # Two list brackets are replaced with one additional separator.
        cost = _json_size(pair) - 1
        if cost > remaining:
            break
        kept.append(turn)
        remaining -= cost
    used_history = ConversationHistory(tuple(reversed(kept)))
    return build_context(SYSTEM_PROMPT, used_history, context.payload), used_history


class AgentService:
    """Own the model client and admit turns on a single event loop."""

    def __init__(
        self, client: LLMClient, registry: ToolRegistry, *,
        budget: TurnBudget = TurnBudget(), max_concurrent: int = 3,
        sessions: SessionManager | None = None,
    ) -> None:
        self._client = client
        self._engine = ReActEngine(client, registry)
        self._budget = budget
        self._max_concurrent = max_concurrent
        self._sessions = sessions if sessions is not None else SessionManager()
        self._active: dict[ChatSlot, asyncio.Task] = {}
        self._closing = False
        self._close_lock = asyncio.Lock()

    def reset(self, request: AgentRequest) -> AgentReply:
        if self._closing:
            return _CLOSING
        if not self._sessions.clear(request.session, turn_id=request.turn_id):
            return _BUSY
        return AgentReply("session_reset", "Agent 会话已清空。")

    def is_chat_active(self, session: SessionKey) -> bool:
        return (session.platform, session.bot_id, session.chat_type, session.chat_id) in self._active

    async def run(
        self, request: AgentRequest, *, deliver: DeliverReply | None = None,
        on_confirmed: ConfirmedReply | None = None,
    ) -> AgentReply:
        clock = asyncio.get_running_loop().time
        started = clock()
        session = request.session
        slot = (session.platform, session.bot_id, session.chat_type, session.chat_id)
        reason = "cancelled"
        try:
            # Admission and both reservations precede the first await.
            if self._closing:
                reply = _CLOSING
            elif slot in self._active or len(self._active) >= self._max_concurrent:
                reply = _BUSY
            else:
                history = self._sessions.acquire(session, turn_id=request.turn_id)
                if history is SessionRejection.CAPACITY:
                    reply = _CAPACITY
                elif history is SessionRejection.BUSY:
                    reply = _BUSY
                else:
                    task = asyncio.current_task()
                    assert task is not None
                    self._active[slot] = task
                    try:
                        reply = await self._run_turn(request, history, deliver, on_confirmed)
                    finally:
                        self._sessions.release(session, turn_id=request.turn_id)
                        del self._active[slot]
                        logger.info(
                            "agent_slot turn_id=%s chat_type=%s status=released",
                            request.turn_id, session.chat_type,
                        )
                    reason = reply.reason
                    return reply

            await self._deliver(request, reply, deliver)
            reason = reply.reason
            return reply
        finally:
            logger.info(
                "agent_request turn_id=%s chat_type=%s reason=%s elapsed=%.3f",
                request.turn_id, session.chat_type, reason, clock() - started,
            )

    async def _run_turn(
        self, request: AgentRequest, history: ConversationHistory, deliver: DeliverReply | None,
        on_confirmed: ConfirmedReply | None,
    ) -> AgentReply:
        turn_id = request.turn_id
        history_status: str | None = "cancelled"
        try:
            try:
                messages, used_history = _model_messages(request, history)
                logger.info(
                    "agent_context turn_id=%s history_turns=%d history_chars=%d",
                    turn_id, len(used_history.turns), used_history.char_count,
                )
                if (context := request.social_context) is not None:
                    logger.info(
                        "agent_social_input turn_id=%s revision=%d context_messages=%d "
                        "context_chars=%d context_bytes=%d input_bytes=%d",
                        turn_id, context.revision, context.message_count, context.char_count,
                        context.serialized_bytes, _json_size(messages),
                    )
                result = await self._engine.run(
                    messages,
                    allowed_tools=QQ_TOOLS, budget=self._budget, turn_id=turn_id,
                )
                reply = _reply(result)
            except Exception:
                reply = AgentReply("internal_error", "Agent 处理失败，请稍后再试。")

            receipt = await self._deliver(request, reply, deliver)
            if reply.reason != TerminationReason.FINAL_REPLY:
                history_status = "turn_failed"
            elif receipt is False:
                history_status = "delivery_unconfirmed"
            else:
                self._sessions.commit(request.session, request.task, reply.text, turn_id=turn_id)
                history_status = None
                if on_confirmed is not None and isinstance(receipt, DeliveryReceipt):
                    try:
                        on_confirmed(reply, receipt)
                    except Exception:
                        logger.warning("agent_confirmation turn_id=%s status=failed", turn_id)
            return reply
        finally:
            if history_status is not None:
                logger.info("agent_history turn_id=%s status=%s", turn_id, history_status)

    async def _deliver(
        self, request: AgentRequest, reply: AgentReply, deliver: DeliverReply | None,
    ) -> bool | DeliveryReceipt:
        if deliver is None:
            return False
        try:
            receipt = await deliver(reply)
            return receipt if isinstance(receipt, DeliveryReceipt) else receipt is True
        except Exception:
            logger.info("agent_delivery turn_id=%s status=failed", request.turn_id)
            return False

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
