import asyncio
import logging

from nonebot import get_driver, on_command
from nonebot.adapters.onebot.v11 import (
    Bot, GroupMessageEvent, Message, MessageEvent, MessageSegment, PrivateMessageEvent,
)
from nonebot.log import LoguruHandler, logger
from nonebot.params import CommandArg, RawCommand

from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import LLMConfigurationError
from chatbot.agent.llm_client import OpenAICompatibleClient
from chatbot.agent.service import AgentReply, AgentRequest, AgentService, MAX_TASK_CHARS
from chatbot.agent.session import SessionKey, SessionManager
from chatbot.agent.tools import build_qq_registry


USAGE = "用法：/agent <任务内容>，例如 /agent 掷 2 颗六面骰。仅支持纯文本任务。\n/agent --reset 清空当前会话。"
_service: AgentService | None = None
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
            )
    except LLMConfigurationError as error:
        logger.warning("agent_startup status=configuration_error reason={}", error)
    else:
        logger.info("agent_startup status={}", "enabled" if config.enabled else "disabled")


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


async def deliver(bot: Bot, event: MessageEvent, request: AgentRequest, reply: AgentReply) -> bool:
    chat_type = request.session.chat_type
    logger.info("agent_reply turn_id={} chat_type={} reason={}", request.turn_id, chat_type, reply.reason)
    delivery = "cancelled"
    try:
        receipt = await bot.send(event, MessageSegment.text(reply.text))
        # OneBot send_msg returns an integer message ID on confirmed success.
        confirmed = isinstance(receipt, dict) and type(receipt.get("message_id")) is int
        delivery = "ok" if confirmed else "unconfirmed"
    except Exception:
        delivery = "failed"
    finally:
        logger.info(
            "agent_delivery turn_id={} chat_type={} status={}",
            request.turn_id, chat_type, delivery,
        )
    return delivery == "ok"


@agent_cmd.handle()
async def handle_agent(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    task = args.extract_plain_text().strip()
    group = isinstance(event, GroupMessageEvent)
    session = SessionKey(
        platform="qq", bot_id=bot.self_id, chat_type="group" if group else "private",
        chat_id=event.group_id if group else event.user_id, user_id=event.user_id,
    )
    request = AgentRequest(session, task)
    service = _service
    if not task or any(not segment.is_text() for segment in args):
        reply = AgentReply("usage", USAGE)
    elif len(task) > MAX_TASK_CHARS:
        reply = AgentReply("task_too_long", f"Agent 任务请控制在 {MAX_TASK_CHARS} 字以内。")
    elif service is None:
        reply = AgentReply("unavailable", "Agent 当前未启用或配置不可用。")
    elif task == "--reset":
        reply = service.reset(request)
    else:
        delivery_started = False

        async def send_reply(result: AgentReply) -> bool:
            nonlocal delivery_started
            delivery_started = True
            return await deliver(bot, event, request, result)

        try:
            await service.run(request, deliver=send_reply)
        except asyncio.CancelledError:
            if not delivery_started:
                logger.info(
                    "agent_delivery turn_id={} chat_type={} status=not_attempted",
                    request.turn_id, session.chat_type,
                )
            raise
        return

    await deliver(bot, event, request, reply)
