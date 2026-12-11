import asyncio
import logging
from collections.abc import Callable
from typing import Literal

from nonebot import get_driver, on_command, on_message
from nonebot.adapters.onebot.v11 import (
    Bot, GroupMessageEvent, Message, MessageEvent, MessageSegment, PrivateMessageEvent,
)
from nonebot.log import LoguruHandler, logger
from nonebot.params import CommandArg, RawCommand

from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import LLMConfigurationError
from chatbot.agent.llm_client import OpenAICompatibleClient
from chatbot.agent.service import AgentReply, AgentRequest, AgentService, DeliveryReceipt, MAX_TASK_CHARS
from chatbot.agent.session import SessionKey, SessionManager
from chatbot.agent.tools import build_qq_registry
from chatbot.group_context import GroupKey
from chatbot.onebot import Adapter, ConfirmedMessageData
from chatbot.onebot_message import looks_like_command, mentions_current_bot
from chatbot.wakeup import BotMessageRegistry


USAGE = (
    "用法：/agent <任务内容>，例如 /agent 掷 2 颗六面骰。仅支持纯文本任务。\n"
    "私聊可以直接发文字。\n"
    "群聊中先 @机器人，再输入 /agent <任务内容>。\n"
    "/agent --reset 清空当前会话。"
)
_service: AgentService | None = None
_reply_registry: BotMessageRegistry | None = None
_reply_groups: frozenset[int] = frozenset()
_cancel_pending: Callable[[SessionKey], None] | None = None
_log_bridge = LoguruHandler()
_core_log = logging.getLogger("chatbot.agent")


def _redact_event_log(record):
    # NoneBot logs the full event before dispatching matchers.
    if (
        record["name"] == "nonebot.message"
        and record["function"] == "handle_event"
        and record["level"].name == "SUCCESS"
    ):
        record["message"] = "收到事件"
    elif (
        record["name"] == "nonebot.utils"
        and record["function"] == "log"
        and record["message"].startswith((
            "OneBot V11 | Event Parser Error",
            "OneBot V11 | Failed to parse event.",
            "OneBot V11 | Error when getting message reply info:",
            "OneBot V11 | Error while process data from websocket",
            "OneBot V11 | User is calling me",
        ))
    ):
        record["message"] = "OneBot 事件或连接诊断已脱敏"
        record["exception"] = None


@get_driver().on_startup
async def start_agent() -> None:
    global _service
    logger.configure(patcher=_redact_event_log)
    _core_log.setLevel(logging.INFO)
    _core_log.addHandler(_log_bridge)
    _core_log.propagate = False
    try:
        config = AgentConfig.from_env(prefer_file_model=True)
        if config.enabled:
            registry = build_qq_registry()
            _service = AgentService(
                OpenAICompatibleClient(config), registry, sessions=SessionManager(config.session),
                group_queue_enabled=config.group_queue_enabled,
            )
    except LLMConfigurationError as error:
        logger.warning("agent_startup status=configuration_error reason={}", error)
    else:
        logger.info("agent_startup status={}", "enabled" if config.enabled else "disabled")
        if config.enabled and config.group_queue_enabled:
            logger.info("agent_group_queue_startup status=enabled")


@get_driver().on_shutdown
async def stop_agent() -> None:
    global _service
    try:
        if _service is not None:
            await _service.aclose()
    except Exception:
        logger.warning("agent_shutdown status=close_failed")
    finally:
        _service = None
        _core_log.removeHandler(_log_bridge)


async def is_explicit_user_command(event: MessageEvent, command: str = RawCommand()) -> bool:
    return (
        command == "/agent"
        and isinstance(event, (PrivateMessageEvent, GroupMessageEvent))
        and event.user_id != event.self_id
    )


agent_cmd = on_command(
    "agent", rule=is_explicit_user_command, force_whitespace=True, priority=10, block=True,
)


def is_private_text(bot: Bot, event: MessageEvent) -> bool:
    if (
        _service is None or not isinstance(event, PrivateMessageEvent)
        or str(event.self_id) != bot.self_id or str(event.user_id) in bot.adapter.bots
        or event.user_id == event.self_id or getattr(event.sender, "is_bot", False) is True
    ):
        return False
    message = event.original_message
    prefixes = {prefix for prefix in bot.adapter.config.command_start if prefix} | {"/"}
    return (
        all(segment.is_text() for segment in message) and bool(message.extract_plain_text().strip())
        and not looks_like_command(event, prefixes=prefixes, nicknames=bot.adapter.config.nickname)
    )


private_text = on_message(rule=is_private_text, priority=20, block=False)


def get_agent_service() -> AgentService | None:
    return _service


def set_reply_registry(registry: BotMessageRegistry | None, groups: frozenset[int] = frozenset()) -> None:
    global _reply_registry, _reply_groups
    _reply_registry, _reply_groups = registry, groups


def set_pending_turn_canceller(callback: Callable[[SessionKey], None] | None) -> None:
    global _cancel_pending
    _cancel_pending = callback


async def deliver(
    bot: Bot, event: MessageEvent, request: AgentRequest, reply: AgentReply, *,
    verify_receipt: bool = False,
) -> bool | DeliveryReceipt:
    chat_type = request.session.chat_type
    logger.info("agent_reply turn_id={} chat_type={} reason={}", request.turn_id, chat_type, reply.reason)
    delivery = "cancelled"
    try:
        if verify_receipt and isinstance(bot.adapter, Adapter):
            receipt = await bot.adapter.send_agent_text(bot, event, reply.text)
        else:
            receipt = await bot.send(event, MessageSegment.text(reply.text))
        confirmed = isinstance(receipt, dict) and type(receipt.get("message_id")) is int
        if verify_receipt:
            confirmed = confirmed and isinstance(receipt, ConfirmedMessageData)
        delivery = "ok" if confirmed else "unconfirmed"
    except Exception:
        delivery = "failed"
    finally:
        logger.info(
            "agent_delivery turn_id={} chat_type={} status={}",
            request.turn_id, chat_type, delivery,
        )
    if verify_receipt and delivery == "ok":
        return DeliveryReceipt(receipt["message_id"])
    return delivery == "ok"


async def run_agent_request(
    bot: Bot, event: MessageEvent, service: AgentService, request: AgentRequest,
    *, source: Literal["agent", "wakeup"] = "agent",
) -> AgentReply:
    registry = _reply_registry
    register = (
        registry is not None and isinstance(event, GroupMessageEvent)
        and event.group_id in _reply_groups and str(event.self_id) == bot.self_id
    )
    delivery_started = False

    async def send_reply(reply: AgentReply) -> bool | DeliveryReceipt:
        nonlocal delivery_started
        delivery_started = True
        return await deliver(bot, event, request, reply, verify_receipt=True)

    def remember_reply(reply: AgentReply, receipt: DeliveryReceipt) -> None:
        if registry is not None and _reply_registry is registry:
            session = request.session
            registry.register(
                GroupKey(session.platform, session.bot_id, session.chat_id), receipt.message_id,
                source=source, text=reply.text, turn_id=request.turn_id,
            )

    try:
        if register:
            return await service.run(request, deliver=send_reply, on_confirmed=remember_reply)
        return await service.run(request, deliver=send_reply)
    except asyncio.CancelledError:
        if not delivery_started:
            logger.info(
                "agent_delivery turn_id={} chat_type={} status=not_attempted",
                request.turn_id, request.session.chat_type,
            )
        raise


async def _handle_task(bot: Bot, event: MessageEvent, task: str, *, command_args: Message | None = None) -> None:
    group = isinstance(event, GroupMessageEvent)
    if group and task and task != "--reset" and not mentions_current_bot(event, bot.self_id):
        return
    session = SessionKey(
        platform="qq", bot_id=bot.self_id, chat_type="group" if group else "private",
        chat_id=event.group_id if group else event.user_id, user_id=event.user_id,
    )
    request = AgentRequest(session, task)
    service = _service
    if command_args is not None and (not task or any(not segment.is_text() for segment in command_args)):
        reply = AgentReply("usage", USAGE)
    elif len(task) > MAX_TASK_CHARS:
        reply = AgentReply("task_too_long", f"Agent 任务请控制在 {MAX_TASK_CHARS} 字以内。")
    elif service is None:
        reply = AgentReply("unavailable", "Agent 当前未启用或配置不可用。")
    else:
        if group and _cancel_pending is not None:
            _cancel_pending(session)
        if command_args is not None and task == "--reset":
            reply = service.reset(request)
        else:
            await run_agent_request(bot, event, service, request)
            return

    await deliver(bot, event, request, reply)


@agent_cmd.handle()
async def handle_agent(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    await _handle_task(bot, event, args.extract_plain_text().strip(), command_args=args)


@private_text.handle()
async def handle_private_text(bot: Bot, event: PrivateMessageEvent) -> None:
    await _handle_task(bot, event, event.original_message.extract_plain_text().strip())
