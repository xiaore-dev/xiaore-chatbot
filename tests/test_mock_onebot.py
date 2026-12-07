import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import PrivateMessageEvent
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosedOK
from websockets.frames import Close

import mock_onebot
from mock_onebot import (
    BOT_ID,
    URL,
    USER_ID,
    ApiCallError,
    OneBotClient,
    ProtocolError,
    ReplyTimeout,
    build_message_event,
    message_to_text,
    parse_args,
)


def test_build_message_event():
    raw_event = build_message_event("/echo 你好世界", 42)
    event = PrivateMessageEvent.model_validate(raw_event)

    assert isinstance(raw_event["time"], int)
    assert event.self_id == BOT_ID
    assert event.post_type == "message"
    assert event.message_type == "private"
    assert event.sub_type == "friend"
    assert event.message_id == 42
    assert event.user_id == event.sender.user_id == USER_ID
    assert event.raw_message == "/echo 你好世界"
    assert raw_event["message"] == [{"type": "text", "data": {"text": event.raw_message}}]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("hello", "hello"),
        ([], ""),
        ([{"type": "text", "data": {"text": "你好"}},
          {"type": "image", "data": {"file": "example.png"}},
          {"type": "text", "data": {"text": "世界"}}], "你好[image]世界"),
    ],
)
def test_message_to_text(message, expected):
    assert message_to_text(message) == expected


@pytest.mark.asyncio
async def test_message_ids_increase_and_request_echo_is_preserved():
    websocket = AsyncMock(spec=ClientConnection)
    echo = {"sequence": [17, "中文"]}
    requests = asyncio.Queue()
    websocket.recv.side_effect = requests.get

    async def send(frame):
        event = json.loads(frame)
        if "post_type" in event:
            await requests.put(json.dumps({
                "action": "send_msg",
                "params": {
                    "message_type": "private", "user_id": event["user_id"], "message": "你好",
                },
                "echo": echo,
            }))

    websocket.send.side_effect = send
    async with OneBotClient(websocket, timeout=1) as client:
        assert await client.exchange("/hello") == "你好"
        assert await client.exchange("/status") == "你好"

    first_event, first_response, second_event, second_response = [
        json.loads(call.args[0]) for call in websocket.send.await_args_list
    ]
    assert first_event["message_id"] == 1
    assert first_event["user_id"] == first_event["sender"]["user_id"] == USER_ID
    assert first_response == {
        "status": "ok", "retcode": 0, "data": {"message_id": 2}, "echo": echo,
    }
    assert second_event["message_id"] == 3
    assert second_event["user_id"] == second_event["sender"]["user_id"] == USER_ID + 1
    assert second_event["raw_message"] == "/status"
    assert second_response == {
        "status": "ok", "retcode": 0, "data": {"message_id": 4}, "echo": echo,
    }


@pytest.mark.asyncio
async def test_timeout_waiting_for_api_request():
    websocket = AsyncMock(spec=ClientConnection)
    websocket.recv.side_effect = asyncio.Event().wait

    async with OneBotClient(websocket, timeout=0.01) as client:
        with pytest.raises(ReplyTimeout, match="等待机器人回复超时"):
            await client.exchange("nihao")
    websocket.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_connection_closed_waiting_for_api_request():
    websocket = AsyncMock(spec=ClientConnection)
    close = Close(1000, "test shutdown")
    websocket.recv.side_effect = ConnectionClosedOK(close, close, True)

    async with OneBotClient(websocket, timeout=1) as client:
        with pytest.raises(ConnectionClosedOK, match="test shutdown"):
            await client.exchange("/hello")
    websocket.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", ["not JSON", '{"action":"get_status","params":{}}'])
async def test_malformed_api_request_is_rejected(frame):
    websocket = AsyncMock(spec=ClientConnection)
    websocket.recv.return_value = frame

    async with OneBotClient(websocket, timeout=1) as client:
        with pytest.raises(ProtocolError, match="收到格式无效"):
            await client.exchange("/hello")
    websocket.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "params", "retcode"),
    [
        ("get_status", {}, 1404),
        ("send_msg", {"message_type": "group", "user_id": USER_ID}, 1400),
        ("send_msg", {"message_type": "private", "user_id": USER_ID + 1}, 1400),
        ("send_msg", {"message_type": "private", "user_id": USER_ID, "message": 3}, 1400),
    ],
)
async def test_api_failure_returns_original_echo(action, params, retcode):
    websocket = AsyncMock(spec=ClientConnection)
    echo = {"request": 12}
    websocket.recv.return_value = json.dumps({"action": action, "params": params, "echo": echo})

    async with OneBotClient(websocket, timeout=1) as client:
        with pytest.raises(ApiCallError):
            await client.exchange("/hello")

    _, response = [json.loads(call.args[0]) for call in websocket.send.await_args_list]
    assert response == {"status": "failed", "retcode": retcode, "data": None, "echo": echo}


def test_default_cli_arguments():
    args = parse_args([])

    assert args.command == "/hello"
    assert args.interactive is False
    assert args.url == URL
    assert args.timeout == 10.0


def test_custom_cli_arguments():
    args = parse_args(["/echo 你好世界", "--url", "ws://localhost:1234/ws", "--timeout", "0.5"])

    assert args.command == "/echo 你好世界"
    assert args.url == "ws://localhost:1234/ws"
    assert args.timeout == 0.5
    assert parse_args(["--interactive"]).interactive is True


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "invalid"])
def test_invalid_timeout_is_rejected(value):
    with pytest.raises(SystemExit) as error:
        parse_args(["--timeout", value])
    assert error.value.code == 2


def test_interactive_and_command_are_mutually_exclusive():
    with pytest.raises(SystemExit) as error:
        parse_args(["--interactive", "/hello"])
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ConnectionRefusedError("connection refused"), "WebSocket 连接失败"),
        (TimeoutError(), "连接 WebSocket 超时"),
        (ReplyTimeout("等待机器人回复超时"), "等待机器人回复超时"),
        (ApiCallError("send_msg 参数格式无效"), "OneBot API 调用失败"),
        (ConnectionClosedOK(None, None, None), "WebSocket 连接已关闭"),
    ],
)
def test_cli_reports_connection_and_reply_errors(error, expected, monkeypatch, capsys):
    monkeypatch.setattr(mock_onebot, "run_client", AsyncMock(side_effect=error))

    assert mock_onebot.main([]) == 1
    captured = capsys.readouterr()
    assert expected in captured.err
    assert "[PASS]" not in captured.out
