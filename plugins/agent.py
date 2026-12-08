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
from chatbot.agent.service import AgentRequest, AgentService, MAX_TASK_CHARS, SessionKey
from chatbot.agent.tools import build_qq_registry


USAGE = "用法：/agent <任务内容>，例如 /agent 掷 2 颗六面骰。仅支持纯文本任务。"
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


@get_driver().on_startup
async def start_agent() -> None:
    global _service
    logger.configure(patcher=_redact_event_log)
    _core_log.setLevel(logging.INFO)
    _core_log.addHandler(_log_bridge)
    _core_log.propagate = False
    try:
        config = AgentConfig.from_env()
        if config.enabled:
            registry = build_qq_registry()
            _service = AgentService(OpenAICompatibleClient(config), registry)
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


async def deliver(bot: Bot, event: MessageEvent, request: AgentRequest, text: str) -> None:
    delivery = "cancelled"
    try:
        await bot.send(event, MessageSegment.text(text))
        delivery = "ok"
    except Exception:
        delivery = "failed"
    finally:
        logger.info(
        "agent_delivery turn_id={} chat_type={} status={}",
        request.turn_id, request.session.kind, delivery,
    )


@agent_cmd.handle()
async def handle_agent(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    task = args.extract_plain_text().strip()
    session = (
        SessionKey(bot.self_id, "group", event.group_id)
        if isinstance(event, GroupMessageEvent)
        else SessionKey(bot.self_id, "private", event.user_id)
    )
    request = AgentRequest(session, task)
    service = _service
    if not task or any(not segment.is_text() for segment in args):
        reason, text = "usage", USAGE
    elif len(task) > MAX_TASK_CHARS:
        reason, text = "task_too_long", f"Agent 任务请控制在 {MAX_TASK_CHARS} 字以内。"
    elif service is None:
        reason, text = "unavailable", "Agent 当前未启用或配置不可用。"
    else:
        try:
            reply = await service.run(request)
        except asyncio.CancelledError:
            logger.info(
                "agent_delivery turn_id={} chat_type={} status=not_attempted",
                request.turn_id, session.kind,
            )
            raise
        reason, text = reply.reason, reply.text

    logger.info("agent_reply turn_id={} chat_type={} reason={}", request.turn_id, session.kind, reason)
    await deliver(bot, event, request, text)
