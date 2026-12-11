from asyncio import InvalidStateError, timeout
from collections.abc import Callable
from contextvars import ContextVar
from hashlib import blake2s
from json import dumps, loads
from logging import LogRecord, getLogger
from math import isfinite
from os import getenv
from pathlib import Path
from secrets import token_bytes
from typing import Any

from httpx2 import AsyncClient
from nonebot.adapters.onebot.v11 import Adapter as OneBotAdapter
from nonebot.adapters.onebot.v11 import Bot, Event, GroupMessageEvent, Message, MessageEvent, MessageSegment
from nonebot.adapters.onebot.v11.event import GroupRecallNoticeEvent
from nonebot.adapters.onebot.v11.exception import ApiNotAvailable
from nonebot.adapters.onebot.v11.utils import handle_api_result
from nonebot.drivers import HTTPClientMixin
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.message import event_preprocessor, run_preprocessor
from nonebot.message import handle_event as dispatch_event
from nonebot.utils import DataclassEncoder

from .onebot_message import describe_mention_segments, looks_like_command, mentions_current_bot
from .perception import SocialConfig


_at_diagnostics = getenv("CHATBOT_QQ_AT_DIAGNOSTICS") == "1"
_diagnostic_key = token_bytes(16)
_confirmed_http_request = ContextVar("onebot_confirmed_http_request", default=False)
_message_apis = frozenset({"send_msg", "send_group_msg", "send_private_msg"})


def _allow_http_log(_record: LogRecord) -> bool:
    # HTTPX logs complete URLs and its transport can log headers.
    return not _confirmed_http_request.get()


for _logger_name in (
    "httpx2", "httpcore2.connection", "httpcore2.http11", "httpcore2.http2", "httpcore2.proxy", "httpcore2.socks",
):
    getLogger(_logger_name).addFilter(_allow_http_log)


def _trace_ref(bot: Bot, event: GroupMessageEvent) -> str:
    return _message_ref(bot.self_id, event.group_id, event.message_id)


def _message_ref(bot_id: str, group_id: int, message_id: int) -> str:
    return blake2s(
        f"{bot_id}:{group_id}:{message_id}".encode(), key=_diagnostic_key, digest_size=8,
    ).hexdigest()


class ConfirmedMessageData(dict):
    """OneBot returned this message ID in a successful, synchronous API envelope."""


def delivery_timeout(configured: float | None) -> float:
    if configured is None or not isfinite(configured):
        return 30.0
    return max(0.0, min(configured, 60.0))


def _preserve_confirmation(envelope):
    if (
        isinstance(envelope, dict) and "post_type" not in envelope
        and envelope.get("status") == "ok"
        and type(envelope.get("retcode")) is int and envelope["retcode"] == 0
        and isinstance(data := envelope.get("data"), dict)
        and type(data.get("message_id")) is int
    ):
        return {**envelope, "data": ConfirmedMessageData(data)}
    return envelope


class Adapter(OneBotAdapter):
    """Retain native OneBot routing and avoid reply lookups for D1 messages."""

    social_config = SocialConfig()
    begin_social_priority: Callable[[Bot, GroupMessageEvent], Callable[[], None] | None] | None = None
    observe_context_boundary: Callable[[str, int | None], None] | None = None
    _outbound_tripped = False

    def _require_outbound(self) -> None:
        if not self._outbound_tripped and (marker := getenv("CHATBOT_QQ_OUTBOUND_STOP_FILE")):
            path = Path(marker)
            try:
                if not path.is_absolute():
                    raise ValueError
                # A missing parent is a configuration failure, not an absent marker.
                path.parent.stat()
                try:
                    path.lstat()
                except FileNotFoundError:
                    return
            except (OSError, ValueError):
                pass
            self._outbound_tripped = True
            logger.warning("qq_outbound status=tripped")
        if self._outbound_tripped:
            raise ApiNotAvailable

    @classmethod
    def json_to_event(cls, json_data):
        # The native transport strips the API envelope before bot.send returns.
        # Preserve confirmation without altering what callers read from data.
        envelope = _preserve_confirmation(json_data)
        if isinstance(envelope, dict) and "post_type" not in envelope:
            try:
                return super().json_to_event(envelope)
            except InvalidStateError:
                # An extra echo can reach the store before the waiter removes its completed future.
                return None
        event = super().json_to_event(envelope)
        if isinstance(event, GroupMessageEvent) and isinstance(json_data, dict):
            wire = json_data.get("message")
            event.__dict__["_social_structured_message"] = isinstance(wire, list)
            sender = json_data.get("sender")
            event.__dict__["_social_bot_sender"] = isinstance(sender, dict) and sender.get("is_bot") is True
            if _at_diagnostics:
                event.__dict__["_at_diagnostic_wire"] = (
                    "segments" if isinstance(wire, list) else "string" if isinstance(wire, str) else "other"
                )
        return event

    def allows_perception(self, bot: Bot, event: GroupMessageEvent) -> bool:
        config = self.social_config
        return (
            config.enabled
            and event.group_id in config.group_allowlist
            and str(event.self_id) == bot.self_id
            and event.user_id != event.self_id
            and not looks_like_command(
                event, prefixes={*self.config.command_start, "/"}, nicknames=self.config.nickname,
            )
        )

    async def send_agent_text(self, bot: Bot, event: MessageEvent, text: str) -> object:
        async with timeout(delivery_timeout(self.config.api_timeout)) as deadline:
            receipt = await bot.send(event, MessageSegment.text(text), _chatbot_confirm_receipt=True)
        if deadline.expired():
            raise TimeoutError
        return receipt

    async def _call_api(self, bot: Bot, api: str, **data: Any) -> Any:
        if api.removesuffix("_async") in _message_apis:
            self._require_outbound()
        confirm_receipt = data.pop("_chatbot_confirm_receipt", False)
        if confirm_receipt and api == "send_msg" and not self.connections.get(bot.self_id):
            return await self._send_confirmed_http(bot, api, data)
        return await super()._call_api(bot, api, **data)

    async def send_social_text(
        self, bot: Bot, group_id: int, text: str, admit: Callable[[], bool],
    ) -> object:
        self._require_outbound()
        message = Message(MessageSegment.text(text))
        if self.connections.get(bot.self_id):
            if not admit():
                return None
            # Awaitable Bot calling hooks could yield after the priority check.
            return await self._call_api(bot, "send_group_msg", group_id=group_id, message=message)

        return await self._send_confirmed_http(
            bot, "send_group_msg", {"group_id": group_id, "message": message}, admit=admit,
        )

    async def _send_confirmed_http(
        self, bot: Bot, api: str, data: dict[str, Any], *, admit: Callable[[], bool] | None = None,
    ) -> object:
        root = self.onebot_config.onebot_api_roots.get(bot.self_id)
        if root is None or not isinstance(self.driver, HTTPClientMixin):
            raise ApiNotAvailable

        headers = {"Content-Type": "application/json"}
        if self.onebot_config.onebot_access_token is not None:
            headers["Authorization"] = f"Bearer {self.onebot_config.onebot_access_token}"
        content = dumps(data, cls=DataclassEncoder)
        # Keep the HTTP envelope for confirmation. The native HTTP API returns
        # only its data and the stock driver follows redirects.
        timeout = data.get("_timeout", self.config.api_timeout)
        async with AsyncClient(timeout=timeout, follow_redirects=False) as client:
            request = client.build_request(
                "POST", f"{str(root).rstrip('/')}/{api}", headers=headers, content=content,
            )
            if admit is not None and not admit():
                return None
            self._require_outbound()
            token = _confirmed_http_request.set(True)
            try:
                response = await client.send(request)
            finally:
                _confirmed_http_request.reset(token)
            if response.is_success and response.content:
                return handle_api_result(_preserve_confirmation(loads(response.content)))
            return None

    def _trace_group(self, bot: Bot, event: GroupMessageEvent) -> bool:
        return (
            _at_diagnostics and self.social_config.enabled
            and event.group_id in self.social_config.group_allowlist
            and str(event.self_id) == bot.self_id and event.user_id != event.self_id
        )

    def _trace_message(self, bot: Bot, event: GroupMessageEvent, stage: str) -> None:
        logger.info(
            "qq_at_diagnostic ref={} stage={} wire={} original={} routed={} to_me={} "
            "structured_self_at={} command_shaped={}",
            _trace_ref(bot, event), stage, getattr(event, "_at_diagnostic_wire", "unknown"),
            describe_mention_segments(event.original_message, bot.self_id),
            describe_mention_segments(event.message, bot.self_id),
            event.to_me, mentions_current_bot(event, bot.self_id),
            looks_like_command(event, prefixes={*self.config.command_start, "/"}, nicknames=self.config.nickname),
        )

    def trace_context_storage(self, bot: Bot, event: GroupMessageEvent, outcome: str) -> None:
        if self._trace_group(bot, event):
            logger.info("qq_at_diagnostic ref={} stage=context_storage outcome={}", _trace_ref(bot, event), outcome)

    def trace_context_selection(
        self, bot: Bot, event: GroupMessageEvent, turn_id: str, message_ids: tuple[int, ...],
    ) -> None:
        if self._trace_group(bot, event):
            refs = ",".join(_message_ref(bot.self_id, event.group_id, message_id) for message_id in message_ids)
            logger.info(
                "qq_at_diagnostic ref={} stage=context_selected turn_id={} history_refs={}",
                _trace_ref(bot, event), turn_id, refs or "none",
            )

    def bot_connect(self, bot: Bot) -> None:
        native_handler = bot.handle_event

        async def dispatch(event: Event) -> None:
            if isinstance(event, GroupMessageEvent):
                if any(
                    segment.is_text() and not isinstance(segment.data.get("text"), str)
                    for segment in event.original_message
                ):
                    if self.allows_perception(bot, event):
                        logger.info("social_message status=invalid chat_type=group")
                    return
                if any(
                    segment.type == "reply" for segment in event.original_message
                ) and self.allows_perception(bot, event):
                    # The native Bot handler calls get_msg before NoneBot's matchers.
                    # The inbound reply segment already contains the ID D1 needs.
                    await dispatch_event(bot, event)
                    return
            await native_handler(event)

        async def handle_event(event: Event) -> None:
            if (
                self.observe_context_boundary is not None and isinstance(event, GroupRecallNoticeEvent)
                and str(event.self_id) == bot.self_id and self.social_config.enabled
                and event.group_id in self.social_config.group_allowlist
            ):
                self._context_boundary(bot.self_id, event.group_id)
            if isinstance(event, GroupMessageEvent) and self._trace_group(bot, event):
                self._trace_message(bot, event, "inbound")
            release = None
            begin = self.begin_social_priority
            if (
                begin is not None and isinstance(event, GroupMessageEvent)
                and event.user_id != event.self_id and str(event.self_id) == bot.self_id
                and (mentions_current_bot(event, bot.self_id) or looks_like_command(
                    event, prefixes={*self.config.command_start, "/"}, nicknames=self.config.nickname,
                ))
            ):
                release = begin(bot, event)
            try:
                await dispatch(event)
            finally:
                if release is not None:
                    release()

        bot.handle_event = handle_event
        super().bot_connect(bot)
        self._context_boundary(bot.self_id)

    def bot_disconnect(self, bot: Bot) -> None:
        try:
            super().bot_disconnect(bot)
        finally:
            self._context_boundary(bot.self_id)

    def _context_boundary(self, bot_id: str, group_id: int | None = None) -> None:
        if self.observe_context_boundary is not None:
            try:
                self.observe_context_boundary(bot_id, group_id)
            except Exception:
                logger.warning("social_freshness status=boundary_error")


if _at_diagnostics:
    @event_preprocessor
    async def _trace_routed_message(bot: Bot, event: GroupMessageEvent) -> None:
        if isinstance(bot.adapter, Adapter) and bot.adapter._trace_group(bot, event):
            bot.adapter._trace_message(bot, event, "routed")

    @run_preprocessor
    async def _trace_matcher(bot: Bot, event: GroupMessageEvent, matcher: Matcher) -> None:
        if isinstance(bot.adapter, Adapter) and bot.adapter._trace_group(bot, event):
            module = matcher.module_name
            route = (
                module.removeprefix("plugins.")
                if module in {"plugins.hello", "plugins.agent", "plugins.social"} else "other"
            )
            logger.info("qq_at_diagnostic ref={} stage=matcher route={}", _trace_ref(bot, event), route)
