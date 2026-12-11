import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock, call

import httpx2
import pytest
from nonebot.adapters.onebot.v11 import Bot, PrivateMessageEvent
from nonebot.adapters.onebot.v11.config import Config
from nonebot.adapters.onebot.v11.exception import ActionFailed, ApiNotAvailable
from nonebot.drivers import HTTPClientMixin

from chatbot import onebot
from chatbot.onebot import Adapter, ConfirmedMessageData


TEXT = "这段是文字 [CQ:at,qq=all]"
TEXT_PARAMS = {"group_id": 100, "message": [{"type": "text", "data": {"text": TEXT}}]}


@pytest.fixture
def adapter():
    adapter = object.__new__(Adapter)
    adapter.driver = Mock(spec=HTTPClientMixin)
    adapter.driver.config = SimpleNamespace(api_timeout=1)
    adapter.onebot_config = Config(
        onebot_api_roots={"10": "http://onebot.invalid/v11"}, onebot_access_token="bridge-test-token",
    )
    adapter.connections = {}
    return adapter


def test_adapter_connection_transitions_report_bot_boundary_and_preserve_native_registration(adapter):
    adapter.bots = {}
    adapter.driver = Mock()
    callback = Mock()
    adapter.observe_context_boundary = callback
    first = Bot(adapter, "10")
    adapter.bot_connect(first)
    assert adapter.bots["10"] is first
    adapter.bot_disconnect(first)
    assert "10" not in adapter.bots
    second = Bot(adapter, "10")
    adapter.bot_connect(second)
    assert adapter.bots["10"] is second
    assert callback.call_args_list == [call("10", None)] * 3


@pytest.mark.asyncio
async def test_websocket_social_delivery_uses_native_echo_and_text_segment(adapter):
    requests = []

    async def send(payload):
        request = json.loads(payload)
        requests.append(request)
        echo = request["echo"]
        asyncio.get_running_loop().call_soon(Adapter.json_to_event, {
            "status": "ok", "retcode": 0, "data": {"message_id": 12}, "echo": echo,
        })

    adapter.connections["10"] = SimpleNamespace(send=send)
    bot = Bot(adapter, "10")

    assert await adapter.send_social_text(bot, 100, TEXT, lambda: False) is None
    receipt = await adapter.send_social_text(bot, 100, TEXT, lambda: True)

    [request] = requests
    assert request["action"] == "send_group_msg" and request["params"] == TEXT_PARAMS
    assert isinstance(receipt, ConfirmedMessageData) and receipt["message_id"] == 12


@pytest.mark.asyncio
async def test_outbound_marker_blocks_queued_websocket_and_latches(adapter, monkeypatch, tmp_path):
    marker = tmp_path / "stop"
    monkeypatch.setenv("CHATBOT_QQ_OUTBOUND_STOP_FILE", str(marker))
    send = Mock()
    adapter.connections["10"] = SimpleNamespace(send=send)
    bot = Bot(adapter, "10")
    release = asyncio.Event()

    async def queued_send():
        await release.wait()
        return await adapter.send_social_text(bot, 100, TEXT, lambda: True)

    queued = asyncio.create_task(queued_send())
    await asyncio.sleep(0)
    marker.touch()
    release.set()
    with pytest.raises(ApiNotAvailable):
        await queued
    marker.unlink()
    for api in ("send_msg", "send_group_msg", "send_private_msg", "send_msg_async"):
        with pytest.raises(ApiNotAvailable):
            await adapter._call_api(bot, api)
    send.assert_not_called()


@pytest.mark.asyncio
async def test_outbound_marker_is_checked_again_before_confirmed_http_send(adapter, monkeypatch, tmp_path):
    marker = tmp_path / "stop"
    monkeypatch.setenv("CHATBOT_QQ_OUTBOUND_STOP_FILE", str(marker))
    respond = Mock()
    monkeypatch.setattr(onebot, "AsyncClient", lambda **kwargs: httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), **kwargs,
    ))

    def admit():
        marker.touch()
        return True

    with pytest.raises(ApiNotAvailable):
        await adapter.send_social_text(Bot(adapter, "10"), 100, TEXT, admit)
    respond.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_websocket_receipt_keeps_first_result():
    seq = Adapter._result_store.get_seq()
    waiter = asyncio.create_task(Adapter._result_store.fetch(seq, 1))
    try:
        await asyncio.sleep(0)
        for message_id in (12, 13):
            assert Adapter.json_to_event({
                "status": "ok", "retcode": 0, "data": {"message_id": message_id}, "echo": str(seq),
            }) is None
        result = await waiter
        assert isinstance(result["data"], ConfirmedMessageData)
        assert result["data"]["message_id"] == 12
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "payload", "confirmed"), [
    (200, {"status": "ok", "retcode": 0, "data": {"message_id": 12}}, True),
    (200, {"status": "async", "retcode": 1, "data": {"message_id": 12}}, False),
    (200, {"status": "ok", "retcode": False, "data": {"message_id": 12}}, False),
    (200, {"status": "ok", "retcode": 0, "data": {"message_id": True}}, False),
    (200, {"status": "failed", "retcode": 100, "data": {"message_id": 12}}, False),
    (307, {"status": "ok", "retcode": 0, "data": {"message_id": 12}}, False),
])
async def test_http_social_delivery_validates_envelope_and_never_redirects(
    adapter, monkeypatch, status_code, payload, confirmed,
):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx2.Response(status_code, json=payload, headers={"Location": "/duplicate"})

    monkeypatch.setattr(onebot, "AsyncClient", lambda **kwargs: httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), **kwargs,
    ))
    bot = Bot(adapter, "10")

    assert await adapter.send_social_text(bot, 100, TEXT, lambda: False) is None
    if payload["status"] == "failed":
        with pytest.raises(ActionFailed):
            await adapter.send_social_text(bot, 100, TEXT, lambda: True)
    else:
        receipt = await adapter.send_social_text(bot, 100, TEXT, lambda: True)
        assert isinstance(receipt, ConfirmedMessageData) is confirmed
        if confirmed:
            assert receipt["message_id"] == 12

    [request] = requests
    assert request.method == "POST" and str(request.url) == "http://onebot.invalid/v11/send_group_msg"
    assert request.headers["Authorization"] == "Bearer bridge-test-token"
    assert json.loads(request.content) == TEXT_PARAMS


@pytest.mark.asyncio
async def test_social_delivery_without_an_available_transport_skips_admission(adapter):
    admit = Mock(return_value=True)
    with pytest.raises(ApiNotAvailable):
        await adapter.send_social_text(Bot(adapter, "20"), 100, TEXT, admit)
    admit.assert_not_called()


@pytest.mark.asyncio
async def test_active_http_request_does_not_log_url_credentials_or_headers(adapter, monkeypatch, caplog):
    adapter.onebot_config = Config(
        onebot_api_roots={"10": "http://fixture-user:fixture-password@onebot.invalid/v11"},
        onebot_access_token="fixture-bearer",
    )
    caplog.set_level(logging.DEBUG)

    def respond(request):
        logging.getLogger("httpcore2.http11").debug("headers=%s", request.headers)
        return httpx2.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 12}})

    monkeypatch.setattr(onebot, "AsyncClient", lambda **kwargs: httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), **kwargs,
    ))
    receipt = await adapter.send_social_text(Bot(adapter, "10"), 100, TEXT, lambda: True)

    assert isinstance(receipt, ConfirmedMessageData)
    assert "fixture-password" not in caplog.text and "fixture-bearer" not in caplog.text
    logging.getLogger("httpx2").info("unrelated log")
    assert "unrelated log" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "retcode", "confirmed"), [
    ("ok", 0, True),
    ("async", 1, False),
    ("ok", 1, False),
])
async def test_agent_http_send_uses_the_original_envelope(adapter, monkeypatch, status, retcode, confirmed):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx2.Response(200, json={"status": status, "retcode": retcode, "data": {"message_id": 12}})

    monkeypatch.setattr(onebot, "AsyncClient", lambda **kwargs: httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), **kwargs,
    ))
    event = PrivateMessageEvent.model_validate({
        "time": 1, "self_id": 10, "post_type": "message", "message_type": "private",
        "sub_type": "friend", "message_id": 1, "user_id": 20, "message": [],
        "original_message": [], "raw_message": "", "font": 0, "sender": {"user_id": 20},
    })

    receipt = await adapter.send_agent_text(Bot(adapter, "10"), event, TEXT)

    [request] = requests
    assert str(request.url) == "http://onebot.invalid/v11/send_msg"
    assert json.loads(request.content) == {
        "user_id": 20, "message_type": "private", "message": TEXT_PARAMS["message"],
    }
    assert isinstance(receipt, ConfirmedMessageData) is confirmed
    assert receipt["message_id"] == 12
