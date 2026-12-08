import asyncio
from collections import Counter
from contextlib import asynccontextmanager, suppress
from datetime import datetime
import json
import os
from pathlib import Path
import pty
import re
import signal
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from mock_onebot import BOT_ID, USER_ID, ReplyTimeout, build_message_event, connect_client


PROJECT_ROOT = Path(__file__).resolve().parents[1]
NO_REPLY_NOTICE = "机器人未回复，可能没有匹配到指令"
INPUT_PROMPT = "你> ".encode()
SOCIAL_GROUP = 9876543210123
SECOND_SOCIAL_GROUP = 9876543210124
SOCIAL_TEXT_LIMIT = 64
RPS_INSTRUCTIONS = (
    "✊ 石头剪刀布\n\n"
    "选一种手势和我比一局。石头胜剪刀，剪刀胜布，布胜石头，相同则平局。\n"
    "出拳方式：/猜拳 石头、/猜拳 剪刀、/猜拳 布"
)
pytestmark = pytest.mark.asyncio(loop_scope="module")

# 在单独的进程初始化 NoneBot，隔离运行配置及框架的全局 Driver 和 Matcher。
SERVER_SCRIPT = """
import json
import os
import sys
from pathlib import Path

import nonebot
import uvicorn
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageEvent
from nonebot.log import logger
from nonebot.message import event_postprocessor

mock_agent = len(sys.argv) > 2
social_mode = sys.argv[3] if len(sys.argv) > 3 else None
social_overrides = json.loads(sys.argv[6]) if len(sys.argv) > 6 else {}
fixture_agent_enabled = social_overrides.pop("_fixture_agent_enabled", "true")
os.environ["CHATBOT_QQ_AT_DIAGNOSTICS"] = social_overrides.pop("_fixture_at_diagnostics", "0")
from chatbot.onebot import Adapter
workdir = Path.cwd()
os.environ["AGENT_ENABLED"] = "false"
for key in tuple(os.environ):
    if key.startswith("SOCIAL_"):
        del os.environ[key]
if mock_agent:
    social_settings = ""
    if social_mode == "enabled":
        groups, limit = sys.argv[4:6]
        dedup_limit = social_overrides.pop("SOCIAL_DEDUP_MAX_ENTRIES", "64")
        social_settings = (
            "SOCIAL_ENABLED=true\\n"
            f"SOCIAL_GROUP_ALLOWLIST={groups}\\n"
            f"SOCIAL_MAX_MESSAGE_CHARS={limit}\\n"
            "SOCIAL_DEDUP_TTL=300\\n"
            f"SOCIAL_DEDUP_MAX_ENTRIES={dedup_limit}\\n"
        )
        os.environ.update(SOCIAL_ENABLED="false", SOCIAL_GROUP_ALLOWLIST="9876543210999")
        os.environ["SOCIAL_CONTEXT_ENABLED"] = (
            "false" if social_overrides.get("SOCIAL_CONTEXT_ENABLED") == "true" else "true"
        )
        os.environ.update(
            SOCIAL_WAKEUP_ENABLED="true", SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST=groups,
        )
        os.environ["SOCIAL_BUFFER_ENABLED"] = (
            "false" if social_overrides.get("SOCIAL_BUFFER_ENABLED") == "true" else "true"
        )
        os.environ.update(SOCIAL_GATE_ENABLED="true", SOCIAL_GATE_GROUP_ALLOWLIST=groups)
    if social_mode in {"empty_allowlist", "configuration_error"}:
        groups = "9876543210123,invalid" if social_mode == "configuration_error" else ""
        social_settings = f"SOCIAL_ENABLED=true\\nSOCIAL_GROUP_ALLOWLIST={groups}\\n"
    social_settings += "".join(f"{name}={value}\\n" for name, value in social_overrides.items())
    # Simulate starting from a shell with stale variables for a different provider.
    (workdir / ".env").write_text(
        f"AGENT_ENABLED={fixture_agent_enabled}\\n"
        "AGENT_API_KEY=test-key\\n"
        "AGENT_BASE_URL=http://127.0.0.1:1/v1\\n"
        "AGENT_MODEL=mock\\n"
        + social_settings,
        encoding="utf-8",
    )
    os.environ.update(
        AGENT_API_KEY="invalid shell key",
        AGENT_BASE_URL="https://stale.example.invalid/v1", AGENT_MODEL="stale-model",
        AGENT_SESSION_MAX_TURNS="8", AGENT_SESSION_MAX_CHARS="12000",
        AGENT_SESSION_IDLE_TIMEOUT="1800", AGENT_SESSION_MAX_SESSIONS="256",
    )
nonebot.init(
    driver="~fastapi", command_start={"/"}, command_sep={"."},
    onebot_access_token=None, log_level="INFO" if mock_agent else "WARNING",
    nickname={"测试助手"} if social_mode else set(),
)
project_root = sys.argv[1]
os.chdir(project_root)
sys.path.insert(0, project_root)
nonebot.get_driver().register_adapter(Adapter)
nonebot.load_from_toml("pyproject.toml")
os.chdir(workdir)
if mock_agent:
    import asyncio
    from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall

    class MockLLM:
        def __init__(self, config):
            assert config.enabled
            assert config.api_key == "test-key"
            assert config.base_url == "http://127.0.0.1:1/v1"
            assert config.model == "mock"
            self.resume = asyncio.Event()

        async def chat(self, messages, tools):
            import json

            current_user = max(i for i, message in enumerate(messages) if message["role"] == "user")
            task = messages[current_user]["content"]
            history = messages[1:current_user]
            assert all(set(message) == {"role", "content"} for message in history)
            assert [message["role"] for message in history] == ["user", "assistant"] * (len(history) // 2)
            assert all(message["content"] != "ordinary-stage-c-marker" for message in history)

            if task.startswith("{"):
                envelope = json.loads(task)
                assert envelope["kind"] == "group_wakeup"
                if "messages" in envelope["current"]:
                    return await self.chat_buffer(envelope, history, messages[current_user + 1:], tools)
                return await self.chat_wakeup(envelope, history, messages[current_user + 1:], tools)
            if task == "d4-check-history":
                assert history == [
                    {"role": "user", "content": "d4-alpha\\nd4-beta"},
                    {"role": "assistant", "content": "42"},
                ]
                return LLMResponse("批次会话核对通过。", (), "stop", None)
            if task == "d3-check-history":
                assert history == [
                    {"role": "user", "content": "remember d3-own-memory"},
                    {"role": "assistant", "content": "已记住。"},
                    {"role": "user", "content": "d3-context-tool"},
                    {"role": "assistant", "content": "1368"},
                ]
                return LLMResponse("会话核对通过。", (), "stop", None)

            if task.startswith("remember "):
                return LLMResponse("已记住。", (), "stop", None)
            if task == "recall":
                for user, assistant in reversed(list(zip(history[::2], history[1::2]))):
                    if user["content"].startswith("remember "):
                        assert assistant["content"] == "已记住。"
                        return LLMResponse(user["content"].removeprefix("remember "), (), "stop", None)
                return LLMResponse("当前没有代号。", (), "stop", None)
            if task == "hold":
                logger.info("mock_turn_waiting")
                await self.resume.wait()
                return LLMResponse("第一轮完成", (), "stop", None)
            if task == "release":
                self.resume.set()
                return LLMResponse("独立会话完成", (), "stop", None)
            if task not in ("private-marker", "multi", "reject-send", "use-history-add"):
                raise AssertionError("Unexpected task reached model")
            turn_messages = messages[current_user + 1:]
            receipts = [json.loads(m["content"]) for m in turn_messages if m["role"] == "tool"]
            usage = TokenUsage(10, 5, 15)
            if task == "use-history-add":
                assert history == [
                    {"role": "user", "content": "private-marker"},
                    {"role": "assistant", "content": "579 [CQ:at,qq=123]"},
                ]
                if not receipts:
                    previous_sum = int(history[-1]["content"].split()[0])
                    call = ToolCall("a", "add", json.dumps({"a": previous_sum, "b": 1}))
                    return LLMResponse(None, (call,), "tool_calls", usage, "hidden-reasoning")
                assert turn_messages[0]["reasoning_content"] == "hidden-reasoning"
                assert turn_messages[0]["tool_calls"][0]["id"] == turn_messages[1]["tool_call_id"] == "a"
            if not receipts:
                return LLMResponse(None, (ToolCall("a", "add", '{"a":123,"b":456}'),), "tool_calls", usage, "hidden-reasoning")
            total = receipts[-1]["result"]["sum"]
            if task == "multi" and len(receipts) == 1:
                return LLMResponse(None, (ToolCall("b", "add", json.dumps({"a": total, "b": 789})),), "tool_calls", usage)
            return LLMResponse(f"{total} [CQ:at,qq=123]", (), "stop", usage)

        async def chat_wakeup(self, envelope, history, turn_messages, tools):
            current = envelope["current"]
            task = current["text"]
            rows = envelope["context"]
            assert current["id"] == "current"
            assert all(row["id"] != "current" for row in rows)
            assert all(row["sender"].startswith("member_") for row in [*rows, current])
            assert all(isinstance(row["mentions"], list) for row in [*rows, current])
            if task == "d3-context-tool":
                assert [row["text"] for row in rows] == ["d3-public-context-a", "d3-public-context-b"]
                first, second = rows
                assert first["sender"] == current["sender"] != second["sender"]
                assert {"text", "image"} <= set(second["segment_types"])
                assert current["reply_to"] == first["id"]
                assert current["reply_status"] == "resolved"
                assert current["mentions"] == ["bot"]
                assert "reference" not in envelope
                assert history == [
                    {"role": "user", "content": "remember d3-own-memory"},
                    {"role": "assistant", "content": "已记住。"},
                ]
                payload = json.dumps(envelope)
                assert all(secret not in payload for secret in (
                    "6677889900311", "6677889900312", "9876543210123",
                    "d3-media-location", "d3-other-memory", "d3-other-group", "d3-private-memory",
                ))
                assert any(tool["function"]["name"] == "add" for tool in tools)
                if not turn_messages:
                    call = ToolCall("d3-add", "add", '{"a":579,"b":789}')
                    return LLMResponse(None, (call,), "tool_calls", None, "d3-private-reasoning")
                assert turn_messages[0]["reasoning_content"] == "d3-private-reasoning"
                assert turn_messages[0]["tool_calls"][0]["id"] == turn_messages[1]["tool_call_id"] == "d3-add"
                result = json.loads(turn_messages[1]["content"])["result"]["sum"]
                return LLMResponse(str(result), (), "stop", None)
            if task == "d3-quote-agent":
                assert current["reply_to"] == "bot_reply" and current["reply_status"] == "resolved"
                assert envelope["reference"] == {
                    "id": "bot_reply", "sender": "bot", "source": "agent", "text": "已记住。",
                }
            if task == "d3-quote-natural":
                assert current["mentions"] == ["bot"]
                assert current["reply_to"] == "bot_reply" and current["reply_status"] == "resolved"
                assert envelope["reference"] == {
                    "id": "bot_reply", "sender": "bot", "source": "wakeup", "text": "自然请求完成。",
                }
            if task.startswith("d3-quote-untrusted") or task == "d3-reference-after-ttl":
                assert current["mentions"] == ["bot"]
                assert "reference" not in envelope
            if task == "d3-hold":
                assert all(row["text"] != "d3-arrived-during-inference" for row in rows)
                if not turn_messages:
                    self.resume.clear()
                    logger.info("mock_turn_waiting")
                    await self.resume.wait()
                    return LLMResponse(None, (ToolCall("d3-hold-add", "add", '{"a":1,"b":2}'),), "tool_calls", None)
                assert json.loads(turn_messages[-1]["content"])["result"]["sum"] == 3
            if task == "d3-model-error":
                raise ValueError("d3-private-provider-error")
            if task == "d3-timeout":
                raise TimeoutError("d3-private-provider-error")
            if task == "d3-cancel":
                raise asyncio.CancelledError
            if task == "d3-check-empty-history":
                assert not history
                assert "reference" not in envelope
            return LLMResponse("自然请求完成。", (), "stop", None)

        async def chat_buffer(self, envelope, history, turn_messages, tools):
            current = envelope["current"]
            parts = current["messages"]
            texts = [part["text"] for part in parts]
            assert current["source"] == "mention"
            assert "text" not in current
            assert all(part["sender"] == current["sender"] for part in parts)
            assert current["sender"].startswith("member_")
            assert len({part["id"] for part in parts}) == len(parts)
            assert all(text not in [item["text"] for item in envelope["context"]] for text in texts)
            assert len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) <= 32768
            baseline = {
                "d4-alpha": ["d4-alpha", "d4-beta"],
                "d4-empty-follow-up": ["d4-empty-follow-up"],
                "d4-room-owner": ["d4-room-owner", "d4-room-finish"],
                "d4-fit": ["d4-fit"],
                "d4-hold": ["d4-hold"],
                "d4-quote-owner": ["d4-quote-owner", "d4-quote-part"],
                "d4-error": ["d4-error"],
                "d4-timeout": ["d4-timeout"],
                "d4-cancel": ["d4-cancel"],
                "d4-after-failure": ["d4-after-failure"],
                "d51-pending-anchor": ["d51-pending-anchor", "谁能帮我核对批次内容？"],
            }
            assert texts == baseline[texts[0]]
            if texts[0] == "d4-alpha":
                assert not history
                assert "trigger" not in current
                payload = json.dumps(envelope)
                assert all(item not in payload for item in ("9876543210123", "6677889900411", "d4-raw-media"))
                assert any(tool["function"]["name"] == "add" for tool in tools)
                if not turn_messages:
                    call = ToolCall("d4-add", "add", '{"a":20,"b":22}')
                    return LLMResponse(None, (call,), "tool_calls", None, "d4-private-reasoning")
                assert turn_messages[0]["reasoning_content"] == "d4-private-reasoning"
                assert turn_messages[0]["tool_calls"][0]["id"] == turn_messages[1]["tool_call_id"] == "d4-add"
                return LLMResponse(str(json.loads(turn_messages[1]["content"])["result"]["sum"]), (), "stop", None)
            if texts[0] == "d4-empty-follow-up":
                assert current["trigger"]["id"] == "trigger"
                assert "text" not in current["trigger"]
            if texts[0] == "d4-room-owner":
                [background] = [
                    row for row in envelope["context"] if row["text"] == "d4-room-ordinary"
                ]
                assert background["sender"] != current["sender"]
            if texts[0] == "d51-pending-anchor":
                [other_sender] = [
                    row for row in envelope["context"] if row["text"] == "谁能帮我核对其他内容？"
                ]
                assert other_sender["sender"] != current["sender"]
            if texts[0] == "d4-fit":
                assert all(not row["text"].startswith("d4-exceeds-capacity") for row in envelope["context"])
            if texts[0] == "d4-quote-owner":
                assert parts[1]["reply_to"] == "bot_reply" and parts[1]["reply_status"] == "resolved"
                assert envelope["references"] == [{
                    "id": "bot_reply", "sender": "bot", "source": "agent", "text": "已记住。",
                }]
                assert not history
            if texts[0] == "d4-hold":
                self.resume.clear()
                logger.info("mock_buffer_waiting")
                await self.resume.wait()
            if texts[0] == "d4-error":
                raise ValueError("d4-private-model-error")
            if texts[0] == "d4-timeout":
                raise TimeoutError("d4-private-model-error")
            if texts[0] == "d4-cancel":
                raise asyncio.CancelledError
            if texts[0] == "d4-after-failure":
                assert not history
            return LLMResponse("批次请求完成。", (), "stop", None)

        async def aclose(self):
            pass

    class MockDecisionLLM:
        decision_payload = None

        def __init__(self, config, *, classification_max_tokens):
            assert config.model == "mock" and config.api_key == "test-key"
            assert classification_max_tokens in (256, 1024) and config.max_retries == 0
            self.reply_stage = classification_max_tokens == 1024

        async def chat(self, messages, tools=None):
            import json

            assert tools is None and [item["role"] for item in messages] == ["system", "user"]
            payload = messages[1]["content"]
            data = json.loads(payload)
            assert set(data) == {"candidate", "background"}
            text = data["candidate"]["text"]
            assert payload.count(text) == 1
            assert not any(item in payload for item in ("d52-own-memory", "d53-own-memory", "test-key", "9876543210123"))
            if self.reply_stage:
                assert messages[0]["content"] != self.decision_payload[0]
                assert payload == self.decision_payload[1]
                logger.info("mock_active_reply_request")
                if "生成挂起" in text:
                    await asyncio.Event().wait()
                if "生成带工具" in text:
                    return LLMResponse(None, (ToolCall("mock", "add", "{}"),), "tool_calls", None)
                if "生成非法JSON" in text:
                    content = "```json {} ```"
                elif "生成额外字段" in text:
                    content = '{"action":"silent","image":"fixture-private-media"}'
                elif "生成CQ" in text:
                    content = '{"action":"send","text":"[CQ:at,qq=123]"}'
                elif "生成放弃" in text:
                    content = '{"action":"silent"}'
                else:
                    content = json.dumps({
                        "action": "send", "text": "谁能帮我补充检查这一步？先核对灯的电源指示。",
                    })
                return LLMResponse(content, (), "stop", TokenUsage(31, 23, 54), "d53-private-reasoning")

            MockDecisionLLM.decision_payload = (messages[0]["content"], payload)
            logger.info("mock_shadow_request")
            if "挂起" in text and "生成" not in text:
                await asyncio.Event().wait()
            if "非法" in text and "生成" not in text:
                return LLMResponse(None, (ToolCall("mock", "add", "{}"),), "tool_calls", None)
            if "回答过" in text or "d53-settle-answer" in payload:
                content = '{"action":"silent","reason":"already_answered"}'
            else:
                content = '{"action":"respond","reason":"unanswered_open_request"}'
            return LLMResponse(content, (), "stop", TokenUsage(25, 18, 43), "d52-private-reasoning")

        async def aclose(self):
            logger.info("mock_active_reply_closed" if self.reply_stage else "mock_shadow_closed")

    sys.modules["plugins.social"].OpenAICompatibleClient = MockDecisionLLM
    sys.modules["plugins.agent"].OpenAICompatibleClient = MockLLM
    logger.add(sys.argv[2], level="INFO", format="{message}", diagnose=False)
if social_mode:
    @event_postprocessor
    async def log_message_completion(event: MessageEvent):
        logger.info("d1_test_event_complete message_id={}", event.message_id)

    watcher = nonebot.on_message(priority=1000, block=False)

    @watcher.handle()
    async def check_other_matcher(event: GroupMessageEvent):
        if event.get_plaintext().startswith("d1-other-matcher-probe"):
            logger.info("d1_other_matcher_ran")
uvicorn.run(nonebot.get_asgi(), host="127.0.0.1", port=0)
"""


async def wait_for_server_url(process):
    startup_log = []
    try:
        async with asyncio.timeout(10):
            # 端口由内核分配。等待 Uvicorn 报告监听地址，确保服务已就绪。
            while line := await process.stdout.readline():
                line = line.decode(errors="replace")
                startup_log.append(line)
                match = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", line)
                if match:
                    return f"ws://127.0.0.1:{match[1]}/onebot/v11/ws"
    except TimeoutError as error:
        raise RuntimeError("NoneBot 测试服务启动超时\n" + "".join(startup_log)) from error
    raise RuntimeError("NoneBot 测试服务提前退出\n" + "".join(startup_log))


@asynccontextmanager
async def run_test_server(*arguments):
    with TemporaryDirectory(prefix="chatbot-nonebot-") as workdir:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", SERVER_SCRIPT, str(PROJECT_ROOT), *arguments,
            cwd=workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            yield await wait_for_server_url(process)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
            try:
                await asyncio.wait_for(process.communicate(), timeout=5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
                raise RuntimeError("NoneBot 测试服务未能在 5 秒内关闭") from None


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def server_url():
    async with run_test_server() as url:
        yield url


@pytest_asyncio.fixture(loop_scope="module")
async def bot_client(server_url, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    async with connect_client(server_url, timeout=3) as client:
        yield client


def assert_time_format(reply):
    assert re.fullmatch(r"当前时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", reply)
    datetime.strptime(reply, "当前时间：%Y-%m-%d %H:%M:%S")


async def test_hello(bot_client):
    assert await bot_client.exchange("/hello") == "你好，我是你的聊天机器人！"


async def test_help_lists_only_supported_commands(bot_client):
    reply = await bot_client.exchange("/help")
    command_lines = reply.splitlines()[1:]
    assert len(command_lines) == 12
    entries = dict(line.split(" - ", 1) for line in command_lines)
    assert set(entries) == {
        "/hello", "/help", "/time", "/echo <内容>", "/status",
        "/luck", "/dice [NdM]", "/coin", "/choose <选项>", "/moyu",
        "/猜拳 [石头|剪刀|布]", "/agent <任务内容>",
    }
    assert all(entries.values())
    assert "/agent --reset" in entries["/agent <任务内容>"]


async def test_time(bot_client):
    assert_time_format(await bot_client.exchange("/time"))


@pytest.mark.parametrize("content", ["hello world", "你好世界", "[CQ:at,qq=10002]"])
async def test_echo_as_plain_text(bot_client, content):
    assert await bot_client.exchange(f"/echo {content}") == content


@pytest.mark.parametrize("command", ["/echo", "/echo   \t"])
async def test_echo_with_missing_text(bot_client, command):
    reply = await bot_client.exchange(command)
    assert "请输入" in reply
    assert "/echo 你好世界" in reply


async def test_status_and_non_negative_uptime(bot_client):
    status, current, uptime = (await bot_client.exchange("/status")).splitlines()
    assert status == "运行状态：正常"
    assert_time_format(current)
    match = re.fullmatch(r"已运行：(-?\d+) 秒", uptime)
    assert match
    assert int(match[1]) >= 0


async def test_unknown_command_has_no_reply(bot_client):
    normal_timeout = bot_client.timeout
    bot_client.timeout = 0.5
    with pytest.raises(ReplyTimeout):
        await bot_client.exchange("/not_a_supported_command")

    bot_client.timeout = normal_timeout
    assert await bot_client.exchange("/echo connection still works") == "connection still works"


@pytest_asyncio.fixture(loop_scope="module")
async def onebot_socket(server_url):
    async with connect(
        server_url,
        additional_headers={"X-Self-ID": str(BOT_ID), "X-Client-Role": "Universal"},
        proxy=None,
        open_timeout=3,
        close_timeout=3,
    ) as websocket:
        yield websocket


def onebot_message_event(command, message_id, group_id, user_id=USER_ID, *, bot_id=BOT_ID):
    event = build_message_event(command, message_id, user_id)
    event["self_id"] = bot_id
    if group_id is not None:
        event.update(message_type="group", sub_type="normal", group_id=group_id)
    return event


def agent_task_event(task, message_id, group_id, user_id=USER_ID, *, bot_id=BOT_ID):
    event = onebot_message_event(f"/agent {task}", message_id, group_id, user_id, bot_id=bot_id)
    if group_id is not None:
        event["message"].insert(0, {"type": "at", "data": {"qq": str(bot_id)}})
    return event


async def receive_onebot_reply(websocket, event):
    request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=3))
    assert request["action"] == "send_msg"
    params = request["params"]
    assert params["message_type"] == event["message_type"]
    assert params["user_id"] == event["user_id"]
    assert params.get("group_id") == event.get("group_id")
    segments = params["message"]
    assert segments and all(segment["type"] == "text" for segment in segments)
    return request, "".join(segment["data"]["text"] for segment in segments)


async def acknowledge_onebot(websocket, request, *, status="ok", message_id=100):
    await websocket.send(json.dumps({
        "status": status, "retcode": 0 if status == "ok" else 1404,
        "data": {"message_id": message_id} if status == "ok" else None,
        "echo": request["echo"],
    }))


async def exchange_onebot(websocket, event):
    await websocket.send(json.dumps(event, ensure_ascii=False))
    request, reply = await receive_onebot_reply(websocket, event)
    await acknowledge_onebot(websocket, request, message_id=event["message_id"] + 100)
    return reply


@pytest.mark.parametrize("group_id", [None, 20001], ids=["private", "group"])
@pytest.mark.parametrize(
    ("command", "reply_pattern"),
    [
        ("/luck", r"今日人品：(?:100|[1-9]?\d)/100（[^）]+）\n.+\n宜：.+\n忌：.+"),
        ("/luck tomorrow", r"用法：/luck[^\n]*"),
        ("/dice", r"掷骰子（1d6）：[1-6]\n总点数：[1-6]"),
        ("/dice 0d6", r"用法：/dice[\s\S]*"),
        ("/coin", r"硬币结果：(正面|反面)"),
        ("/coin 2", r"用法：/coin[^\n]*"),
        ("/choose 火锅 烧烤 外卖", r"我选：(火锅|烧烤|外卖)"),
        ("/choose 在家写代码| 出去看电影 || 在家写代码", r"我选：(在家写代码|出去看电影)"),
        ("/choose [CQ:at,qq=10002]|[CQ:face,id=1]", r"我选：\[CQ:(at,qq=10002|face,id=1)\]"),
        ("/choose", r"用法：/choose[\s\S]*"),
        ("/moyu", r"摸鱼语录（(程序员|职场|生活|冷幽默)）\n.+"),
        ("/moyu 生活", r"用法：/moyu[^\n]*"),
    ],
    ids=[
        "luck", "luck-extra", "dice-default", "dice-invalid", "coin", "coin-extra",
        "choose-space", "choose-pipe", "choose-literal-text", "choose-missing",
        "moyu", "moyu-extra",
    ],
)
async def test_stage_a_commands(onebot_socket, group_id, command, reply_pattern):
    reply = await exchange_onebot(onebot_socket, onebot_message_event(command, 1, group_id))
    assert re.fullmatch(reply_pattern, reply), reply


async def test_dice_reports_each_roll_and_correct_total(onebot_socket):
    event = onebot_message_event("/dice 3d10", 1, group_id=20001)
    rolls, total = (await exchange_onebot(onebot_socket, event)).splitlines()
    match = re.fullmatch(r"掷骰子（3d10）：([\d、]+)", rolls)
    assert match
    points = list(map(int, match[1].split("、")))
    assert len(points) == 3
    assert all(1 <= point <= 10 for point in points)
    assert total == f"总点数：{sum(points)}"


async def test_luck_is_shared_across_private_chat_and_groups(onebot_socket, entertainment_plugin):
    luck = entertainment_plugin("luck")
    shanghai = ZoneInfo("Asia/Shanghai")
    start_day = datetime.now(shanghai).date()
    replies = []
    for message_id, group_id in enumerate((None, 20001, 20002, None), start=1):
        event = onebot_message_event("/luck", message_id, group_id)
        replies.append(await exchange_onebot(onebot_socket, event))

    # 测试恰好跨过上海午夜时，允许查询使用两个自然日的结果。
    end_day = datetime.now(shanghai).date()
    assert set(replies) <= {
        luck.format_luck(luck.daily_luck(USER_ID, day)) for day in (start_day, end_day)
    }


@pytest.mark.parametrize("group_id", [None, 20001], ids=["private", "group"])
async def test_stage_a_ignores_self_messages_plain_text_and_unknown_commands(onebot_socket, group_id):
    self_commands = ["/luck", "/dice", "/coin", "/choose 早睡|早起", "/moyu"]
    scenarios = [(command, BOT_ID) for command in self_commands]
    scenarios += [(command, USER_ID) for command in ("普通文本", "/luck_unknown", "/猜数字")]
    for message_id, (command, user_id) in enumerate(scenarios, start=1):
        event = onebot_message_event(command, message_id, group_id, user_id)
        await onebot_socket.send(json.dumps(event, ensure_ascii=False))

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(onebot_socket.recv(), timeout=0.5)

    event = onebot_message_event("/echo connection still works", len(scenarios) + 1, group_id)
    assert await exchange_onebot(onebot_socket, event) == "connection still works"


def assert_rps_round(reply, player_move):
    opponent = re.search(r"^我的出拳：(石头|剪刀|布) ", reply, flags=re.MULTILINE)
    assert opponent, reply
    bot_move = opponent[1]
    gestures = {"石头": "✊", "剪刀": "✌️", "布": "✋"}
    winning_pairs = {("石头", "剪刀"), ("剪刀", "布"), ("布", "石头")}
    if player_move == bot_move:
        result = "平局！这回想到一块儿了。"
    elif (player_move, bot_move) in winning_pairs:
        result = "恭喜，你赢了！"
    else:
        result = "这局我赢啦，下局再战！"

    assert reply == (
        "✊ 石头剪刀布\n\n"
        f"你的出拳：{player_move} {gestures[player_move]}\n"
        f"我的出拳：{bot_move} {gestures[bot_move]}\n\n"
        f"结果：{result}\n\n"
        "再来一局？输入 /猜拳"
    )


@pytest.mark.parametrize("player_move", ["石头", "剪刀", "布"], ids=["rock", "scissors", "paper"])
async def test_rps_private(bot_client, player_move):
    reply = await bot_client.exchange(f"/猜拳  \t{player_move}  ")
    assert_rps_round(reply, player_move)


async def test_rps_group(onebot_socket):
    event = onebot_message_event("/猜拳 布", 1, group_id=20001)
    assert_rps_round(await exchange_onebot(onebot_socket, event), "布")


@pytest.mark.parametrize("group_id", [None, 20001], ids=["private", "group"])
@pytest.mark.parametrize(
    "command", ["/猜拳", "/猜拳 锤子", "/猜拳 石头 布"], ids=["empty", "invalid", "extra"],
)
async def test_rps_instructions_for_empty_or_invalid_move(onebot_socket, group_id, command):
    event = onebot_message_event(command, 1, group_id)
    assert await exchange_onebot(onebot_socket, event) == RPS_INSTRUCTIONS


async def test_rps_rejects_non_text_argument_segments(onebot_socket):
    event = onebot_message_event("/猜拳 石头", 1, group_id=20001)
    event["message"].append({"type": "face", "data": {"id": "14"}})
    assert await exchange_onebot(onebot_socket, event) == RPS_INSTRUCTIONS


@pytest.mark.parametrize("group_id", [None, 20001], ids=["private", "group"])
async def test_rps_ignores_self_messages_and_unseparated_suffixes(onebot_socket, group_id):
    scenarios = [("/猜拳 石头", BOT_ID), ("/猜拳王", USER_ID), ("/猜拳石头", USER_ID)]
    for message_id, (command, user_id) in enumerate(scenarios, start=1):
        event = onebot_message_event(command, message_id, group_id, user_id)
        await onebot_socket.send(json.dumps(event, ensure_ascii=False))

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(onebot_socket.recv(), timeout=0.5)

    event = onebot_message_event("/猜拳 石头", len(scenarios) + 1, group_id)
    assert_rps_round(await exchange_onebot(onebot_socket, event), "石头")


@asynccontextmanager
async def run_mock_client(url, *arguments, timeout="3", stdin=asyncio.subprocess.PIPE):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "tests/mock_onebot.py", "--url", url, "--timeout", timeout, *arguments,
        cwd=PROJECT_ROOT,
        env=dict(os.environ, no_proxy="127.0.0.1"),
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


@pytest.mark.parametrize(
    ("input_bytes", "replies"),
    [
        (b"/hello\n/echo hello world\n/exit\n", ["你好，我是你的聊天机器人！", "hello world"]),
        (b"/hello\n/echo hello world\n", ["你好，我是你的聊天机器人！", "hello world"]),
        (None, []),
    ],
    ids=["exit", "pipe-eof", "devnull-eof"],
)
async def test_cli_interactive(server_url, input_bytes, replies):
    stdin = asyncio.subprocess.DEVNULL if input_bytes is None else asyncio.subprocess.PIPE
    async with run_mock_client(server_url, "--interactive", stdin=stdin) as process:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(input_bytes), timeout=10,
        )

    output = stdout.decode()
    assert process.returncode == 0, stderr.decode()
    assert not stderr
    assert output.count("客户端连接成功") == 1
    assert output.count("Bot> ") == len(replies)
    assert all(f"Bot> {reply}\n" in output for reply in replies)
    assert "连接已关闭" in output
    assert "[PASS]" not in output


async def test_cli_interactive_continues_after_plain_text_without_reply(server_url):
    async with run_mock_client(server_url, "--interactive", timeout="1") as process:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(b"nihao\n/hello\n/exit\n"), timeout=10,
        )

    output = stdout.decode()
    assert process.returncode == 0, stderr.decode()
    assert not stderr
    assert output.count("客户端连接成功") == 1
    assert output.count(NO_REPLY_NOTICE) == 1
    assert output.count("Bot> ") == 1
    assert output.index(NO_REPLY_NOTICE) < output.index("Bot> 你好，我是你的聊天机器人！")
    assert "连接已关闭" in output


async def test_cli_single_command_still_fails_when_bot_does_not_reply(server_url):
    async with run_mock_client(server_url, "nihao", timeout="1") as process:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)

    assert process.returncode == 1
    assert "等待机器人回复超时" in stderr.decode()
    assert NO_REPLY_NOTICE not in stdout.decode()
    assert "Bot> " not in stdout.decode()


async def test_cli_acknowledges_late_replies_without_mixing_turns():
    connected = asyncio.get_running_loop().create_future()

    async def accept(websocket):
        connected.set_result(websocket)
        await websocket.wait_closed()

    async with serve(accept, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
        async with run_mock_client(url, "--interactive", timeout="1") as process:
            async with asyncio.timeout(10):
                websocket = await connected

                async def reply(user_id, message, echo):
                    await websocket.send(json.dumps({
                        "action": "send_msg",
                        "params": {
                            "message_type": "private", "user_id": user_id, "message": message,
                        },
                        "echo": echo,
                    }))
                    ack = json.loads(await websocket.recv())
                    assert ack["status"] == "ok"
                    assert ack["retcode"] == 0
                    assert ack["echo"] == echo

                await process.stdout.readuntil(INPUT_PROMPT)
                process.stdin.write(b"nihao\n")
                await process.stdin.drain()
                first_event = json.loads(await websocket.recv())
                assert first_event["raw_message"] == "nihao"

                # 先等到超时提示和下一次输入提示，再发迟到回复，验证空闲时也会回执。
                timeout_output = (await process.stdout.readuntil(INPUT_PROMPT)).decode()
                assert NO_REPLY_NOTICE in timeout_output
                await reply(first_event["user_id"], "late while idle", "idle")

                process.stdin.write(b"/hello\n")
                await process.stdin.drain()
                second_event = json.loads(await websocket.recv())
                assert second_event["raw_message"] == "/hello"
                assert second_event["user_id"] != first_event["user_id"]

                await reply(first_event["user_id"], "late during next turn", "old")
                await reply(second_event["user_id"], "current reply", "current")
                stdout, stderr = await process.communicate(b"/exit\n")

        output = stdout.decode()
        assert process.returncode == 0, stderr.decode()
        assert not stderr
        assert output.count("Bot> ") == 1
        assert "Bot> current reply" in output
        assert "late while idle" not in output
        assert "late during next turn" not in output


async def test_cli_interrupt_restores_terminal(server_url):
    master_fd, slave_fd = pty.openpty()
    try:
        async with run_mock_client(server_url, "--interactive", stdin=slave_fd) as process:
            async with asyncio.timeout(10):
                await process.stdout.readuntil(INPUT_PROMPT)
                process.send_signal(signal.SIGINT)
                stdout, stderr = await process.communicate()

        assert process.returncode == 0, stderr.decode()
        assert not stderr
        assert "已中断" in stdout.decode()
        assert os.get_blocking(slave_fd)
    finally:
        os.close(master_fd)
        os.close(slave_fd)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def agent_server(tmp_path_factory):
    log = tmp_path_factory.mktemp("mock-agent") / "agent.log"
    async with run_test_server(str(log)) as url:
        yield url, log


@pytest_asyncio.fixture(loop_scope="module")
async def agent_socket(agent_server):
    url, _ = agent_server
    async with connect(
        url, additional_headers={"X-Self-ID": str(BOT_ID), "X-Client-Role": "Universal"},
        proxy=None, open_timeout=3, close_timeout=3,
    ) as websocket:
        yield websocket


async def test_agent_disabled_keeps_fixed_commands_available(bot_client):
    assert "未启用" in await bot_client.exchange("/agent 计算 1+2")
    assert_time_format(await bot_client.exchange("/time"))


@pytest.mark.parametrize(("task", "group", "total"), [
    ("private-marker", None, 579), ("multi", 20001, 1368),
])
async def test_agent_onebot_tool_round_trip(agent_socket, agent_server, task, group, total):
    _, log_file = agent_server
    reply = await exchange_onebot(agent_socket, agent_task_event(task, 1, group))
    assert reply == f"{total} [CQ:at,qq=123]"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(agent_socket.recv(), 0.15)
    log = log_file.read_text()
    reason = re.findall(r"agent_reply turn_id=(\w+) chat_type=\w+ reason=final_reply", log)[-1]
    assert f"agent_tool turn_id={reason} attempt=1 tool=add status=ok" in log
    if group:
        assert f"agent_tool turn_id={reason} attempt=2 tool=add status=ok" in log
    assert "TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)" in log
    assert re.search(rf"agent_delivery turn_id={reason} chat_type=\w+ status=ok", log)
    assert all(marker not in log for marker in ("private-marker", "hidden-reasoning", "test-key", "/agent multi"))


@pytest.mark.parametrize("group", [None, 20001], ids=["private", "group"])
async def test_agent_onebot_usage_and_filtering(agent_socket, agent_server, group):
    for message_id, (command, user) in enumerate([
        ("ordinary-private-text-marker", USER_ID), ("agent private-marker", USER_ID),
        ("/agentish", USER_ID), ("/agent.private-marker", USER_ID), ("/agent private-marker", BOT_ID),
    ], 1):
        await agent_socket.send(json.dumps(onebot_message_event(command, message_id, group, user)))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(agent_socket.recv(), 0.3)
    for command in ("/agent", "/agent   "):
        assert "用法：/agent" in await exchange_onebot(agent_socket, onebot_message_event(command, 6, group))
    mixed = agent_task_event("private-marker", 7, group)
    mixed["message"].append({"type": "face", "data": {"id": "14"}})
    assert "用法：/agent" in await exchange_onebot(agent_socket, mixed)
    assert "2000" in await exchange_onebot(agent_socket, agent_task_event("长" * 2001, 8, group))
    assert "ordinary-private-text-marker" not in agent_server[1].read_text()


async def test_agent_onebot_send_failure_is_not_retried(agent_socket, agent_server):
    await agent_socket.send(json.dumps(onebot_message_event("/agent reject-send", 1, None)))
    request = json.loads(await asyncio.wait_for(agent_socket.recv(), 3))
    assert request["action"] == "send_msg"
    await agent_socket.send(json.dumps({
        "status": "failed", "retcode": 1404, "echo": request["echo"], "message": "adapter-private-error",
    }))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(agent_socket.recv(), 0.3)
    log = agent_server[1].read_text()
    turn_id = re.findall(r"agent_reply turn_id=(\w+) chat_type=private reason=final_reply", log)[-1]
    assert f"agent_delivery turn_id={turn_id} chat_type=private status=failed" in log
    assert log.count(f"agent_model turn_id={turn_id} ") == 2
    assert "adapter-private-error" not in log
    assert_time_format(await exchange_onebot(agent_socket, onebot_message_event("/time", 2, None)))


async def test_agent_mock_cli_private_reply(agent_server):
    url, _ = agent_server
    async with run_mock_client(url, "/agent private-marker") as process:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
    assert process.returncode == 0, stderr.decode()
    assert "579 [CQ:at,qq=123]" in stdout.decode()


async def test_agent_onebot_group_limit_and_private_isolation(agent_socket, agent_server):
    log_file = agent_server[1]
    group = 20001
    hold = agent_task_event("hold", 1, group)
    await agent_socket.send(json.dumps(hold))
    async with asyncio.timeout(2):
        while "mock_turn_waiting" not in log_file.read_text():
            await asyncio.sleep(0.01)

    busy = agent_task_event("release", 2, group, user_id=USER_ID + 1)
    assert "正忙" in await exchange_onebot(agent_socket, busy)
    # Same sender's fixed command and a private Agent turn both run while the group turn is waiting.
    assert_time_format(await exchange_onebot(agent_socket, onebot_message_event("/time", 3, group)))

    private = onebot_message_event("/agent release", 4, None)
    await agent_socket.send(json.dumps(private))
    replies = {}
    for _ in range(2):
        send = json.loads(await asyncio.wait_for(agent_socket.recv(), 3))
        assert send["action"] == "send_msg"
        params = send["params"]
        assert params["user_id"] == USER_ID
        assert params.get("group_id") == (group if params["message_type"] == "group" else None)
        replies[params["message_type"]] = params["message"][0]["data"]["text"]
        await agent_socket.send(json.dumps({
            "status": "ok", "retcode": 0, "data": {"message_id": 100}, "echo": send["echo"],
        }))
    assert replies == {"private": "独立会话完成", "group": "第一轮完成"}


async def wait_for_agent_request_end(log_file, previous_length):
    # After OneBot receives the reply, the app still needs to process the acknowledgement.
    request_finished = r"agent_request turn_id=\w+ chat_type=\w+ reason=final_reply"
    async with asyncio.timeout(3):
        while not re.search(request_finished, log_file.read_text()[previous_length:]):
            await asyncio.sleep(0.01)


async def exchange_agent_turn(websocket, log_file, text, message_id, group, user):
    previous_length = len(log_file.read_text())
    reply = await exchange_onebot(websocket, agent_task_event(text, message_id, group, user))
    await wait_for_agent_request_end(log_file, previous_length)
    return reply


async def test_group_agent_task_requires_structured_bot_mention(agent_socket, agent_server):
    _, log_file = agent_server
    group, user = 21007, USER_ID + 7
    offset = len(log_file.read_text())
    ignored = [
        onebot_message_event("/agent remember 无艾特", 1, group, user),
        onebot_message_event(f"/agent [CQ:at,qq={BOT_ID}] remember 伪造艾特", 2, group, user),
        onebot_message_event("/agent remember 艾特别人", 3, group, user),
    ]
    ignored[-1]["message"].append({"type": "at", "data": {"qq": str(USER_ID)}})
    for event in ignored:
        await agent_socket.send(json.dumps(event))
    await assert_no_social_api(agent_socket)
    assert "agent_model " not in log_file.read_text()[offset:]

    assert "/agent --reset" in await exchange_onebot(
        agent_socket, onebot_message_event("/help", 4, group, user),
    )
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 5, group, user) == "当前没有代号。"
    assert await exchange_agent_turn(agent_socket, log_file, "remember 真正艾特", 6, group, user) == "已记住。"
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 7, group, user) == "真正艾特"

    reset = onebot_message_event("/agent --reset", 8, group, user)
    assert "清空" in await exchange_onebot(agent_socket, reset)
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 9, group, user) == "当前没有代号。"


async def test_agent_onebot_retains_history_after_ack_and_blocks_until_then(agent_socket, agent_server):
    _, log_file = agent_server
    user, group = USER_ID + 10, 21010
    first = agent_task_event("remember 海盐苏打", 1, group, user)
    previous_length = len(log_file.read_text())
    await agent_socket.send(json.dumps(first))
    request, reply = await receive_onebot_reply(agent_socket, first)
    assert reply == "已记住。"

    # The first reply is in flight. Keep the existing group admission rule and protect its history.
    competing = agent_task_event("recall", 2, group, user + 1)
    assert "正忙" in await exchange_onebot(agent_socket, competing)
    reset = onebot_message_event("/agent --reset", 3, group, user)
    assert "正忙" in await exchange_onebot(agent_socket, reset)
    await acknowledge_onebot(agent_socket, request)
    await wait_for_agent_request_end(log_file, previous_length)

    ordinary = onebot_message_event("ordinary-stage-c-marker", 4, group, user)
    await agent_socket.send(json.dumps(ordinary))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(agent_socket.recv(), 0.15)

    assert await exchange_agent_turn(agent_socket, log_file, "recall", 5, group, user) == "海盐苏打"
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 6, group, user + 1) == "当前没有代号。"
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 7, None, user) == "当前没有代号。"
    log = log_file.read_text()
    assert "ordinary-stage-c-marker" not in log
    assert "海盐苏打" not in log


@pytest.mark.parametrize("group", [None, 21031], ids=["private", "group_without_wakeup"])
@pytest.mark.parametrize(("status", "retcode", "message_id", "delivery"), [
    ("failed", 1404, None, "failed"),
    ("ok", 0, None, "unconfirmed"),
    ("async", 1, 100, "unconfirmed"),
    ("ok", 1, 100, "unconfirmed"),
])
async def test_agent_onebot_unconfirmed_delivery_does_not_enter_history(
    agent_socket, agent_server, group, status, retcode, message_id, delivery,
):
    _, log_file = agent_server
    user = USER_ID + 20
    event = agent_task_event("remember 失败回执代号", 1, group, user)
    previous_length = len(log_file.read_text())
    await agent_socket.send(json.dumps(event))
    request, reply = await receive_onebot_reply(agent_socket, event)
    assert reply == "已记住。"
    await agent_socket.send(json.dumps({
        "status": status, "retcode": retcode, "data": {"message_id": message_id},
        "echo": request["echo"],
    }))
    await wait_for_agent_request_end(log_file, previous_length)
    assert f"status={delivery}" in log_file.read_text()[previous_length:]
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 2, group, user) == "当前没有代号。"


async def test_agent_onebot_reset_clears_only_current_user_and_chat(agent_socket, agent_server):
    _, log_file = agent_server
    user, group = USER_ID + 30, 21030
    assert await exchange_agent_turn(agent_socket, log_file, "remember 甲", 1, group, user) == "已记住。"
    assert await exchange_agent_turn(agent_socket, log_file, "remember 乙", 2, group, user + 1) == "已记住。"
    assert await exchange_agent_turn(agent_socket, log_file, "remember 丙", 3, group + 1, user) == "已记住。"

    previous_length = len(log_file.read_text())
    for message_id in (4, 5):
        reset = onebot_message_event("/agent --reset", message_id, group, user)
        assert "清空" in await exchange_onebot(agent_socket, reset)
    assert "agent_model " not in log_file.read_text()[previous_length:]

    assert await exchange_agent_turn(agent_socket, log_file, "recall", 6, group, user) == "当前没有代号。"
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 7, group, user + 1) == "乙"
    assert await exchange_agent_turn(agent_socket, log_file, "recall", 8, group + 1, user) == "丙"


async def test_agent_onebot_reuses_tool_answer_without_previous_protocol_trace(agent_socket, agent_server):
    _, log_file = agent_server
    user = USER_ID + 40
    first = await exchange_agent_turn(agent_socket, log_file, "private-marker", 1, None, user)
    assert first == "579 [CQ:at,qq=123]"
    continuation = await exchange_agent_turn(agent_socket, log_file, "use-history-add", 2, None, user)
    assert continuation == "580 [CQ:at,qq=123]"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def social_server(tmp_path_factory):
    log = tmp_path_factory.mktemp("mock-social") / "social.log"
    groups = f"{SOCIAL_GROUP},{SECOND_SOCIAL_GROUP}"
    async with run_test_server(str(log), "enabled", groups, str(SOCIAL_TEXT_LIMIT)) as url:
        assert "social_startup status=enabled" in log.read_text()
        yield url, log


def social_websocket(url, bot_id=BOT_ID):
    return connect(
        url, additional_headers={"X-Self-ID": str(bot_id), "X-Client-Role": "Universal"},
        proxy=None, open_timeout=3, close_timeout=3,
    )


@pytest_asyncio.fixture(loop_scope="module")
async def social_socket(social_server):
    async with social_websocket(social_server[0]) as websocket:
        yield websocket


async def wait_for_social_events(log_file, previous_length, *message_ids):
    expected = Counter(map(str, message_ids))
    async with asyncio.timeout(3):
        while True:
            new_log = log_file.read_text()[previous_length:]
            completed = Counter(re.findall(r"d1_test_event_complete message_id=(-?\d+)", new_log))
            if expected <= completed:
                return new_log
            await asyncio.sleep(0.01)


def social_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines()
        if line.startswith("social_message ")
    ]


async def assert_no_social_api(websocket):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(websocket.recv(), timeout=0.15)


@pytest.mark.parametrize("mode", ["disabled", "empty_allowlist", "configuration_error"])
async def test_social_default_and_invalid_configuration_never_open_groups(tmp_path, mode):
    log_file = tmp_path / "social.log"
    async with run_test_server(str(log_file), mode) as url, social_websocket(url) as websocket:
        startup = log_file.read_text()
        assert f"social_startup status={mode}" in startup
        event = onebot_message_event("d1-nonpermitted-private-marker", 1001, SOCIAL_GROUP)
        await websocket.send(json.dumps(event))
        log = await wait_for_social_events(log_file, len(startup), event["message_id"])
        await assert_no_social_api(websocket)
        assert social_records(log) == []
        assert "agent_model " not in log
        assert "d1-nonpermitted-private-marker" not in log


async def test_social_filters_chat_scope_self_and_command_syntax(social_socket, social_server):
    _, log_file = social_server
    offset = len(log_file.read_text())
    ignored = [
        onebot_message_event("d1-private-marker", 1101, None),
        onebot_message_event("d1-unlisted-marker", 1102, SOCIAL_GROUP + 50),
        onebot_message_event("d1-self-marker", 1103, SOCIAL_GROUP, BOT_ID),
        onebot_message_event("   /agentish", 1104, SOCIAL_GROUP),
        onebot_message_event("/agent.private-marker", 1105, SOCIAL_GROUP),
        onebot_message_event("/unknown", 1106, SOCIAL_GROUP),
    ]
    ignored[-1]["message"].insert(0, {"type": "at", "data": {"qq": str(BOT_ID)}})
    for event in ignored:
        await social_socket.send(json.dumps(event))
    log = await wait_for_social_events(log_file, offset, *(event["message_id"] for event in ignored))
    await assert_no_social_api(social_socket)
    assert not social_records(log)
    assert "agent_model " not in log
    assert not any("marker" in record for record in log.splitlines())

    offset = len(log_file.read_text())
    command = onebot_message_event("/help", 1107, SOCIAL_GROUP)
    assert "/agent --reset" in await exchange_onebot(social_socket, command)
    assert not social_records(await wait_for_social_events(log_file, offset, command["message_id"]))


async def test_social_native_segments_have_no_api_traffic_or_payload_logs(social_socket, social_server):
    _, log_file = social_server
    offset = len(log_file.read_text())
    sender = 7766554433221
    first, second = "d1-private-part-one", " 和第二个片段"
    event = onebot_message_event("d1-raw-wire-payload", 1201, SOCIAL_GROUP, sender)
    event["message"] = [
        {"type": "reply", "data": {"id": "1122334455"}},
        {"type": "at", "data": {"qq": "1234567891234"}},
        {"type": "text", "data": {"text": first}},
        {"type": "image", "data": {"file": "d1-media-file-private"}},
        {"type": "text", "data": {"text": second}},
        {"type": "record", "data": {"file": "d1-record-private"}},
        {"type": "face", "data": {"id": "7"}},
        {"type": "d1-unknown-secret-type", "data": {"token": "d1-unknown-secret-content"}},
        {"type": "at", "data": {"qq": str(BOT_ID)}},
    ]
    await social_socket.send(json.dumps(event))
    await assert_no_social_api(social_socket)
    log = await wait_for_social_events(log_file, offset, event["message_id"])
    [record] = social_records(log)
    assert record["status"] == "accepted"
    assert record["chat_type"] == "group"
    assert record["text_chars"] == str(len(first + second))
    assert record["mentions_bot"] == record["has_reply"] == "true"
    assert record["duplicate"] == "false"
    assert {"reply", "at", "text", "image", "record", "face", "unknown"} == set(record["segment_types"].split(","))
    assert "agent_model " not in log
    hidden_values = (
        first, second, event["raw_message"], "1122334455", "1234567891234",
        str(sender), str(SOCIAL_GROUP), "d1-media", "d1-record", "d1-unknown-secret",
    )
    for hidden in hidden_values:
        assert hidden not in log


async def test_social_literal_cq_media_only_and_text_limit(social_socket, social_server):
    _, log_file = social_server
    raw = f"[CQ:at,qq={BOT_ID}][CQ:reply,id=1122334455]"
    fake = onebot_message_event(raw, 1301, SOCIAL_GROUP)
    media = onebot_message_event("d1-non-text-body", 1302, SOCIAL_GROUP)
    media["message"] = [{"type": "image", "data": {"file": "d1-media-only-private"}}]
    oversized = onebot_message_event("长" * (SOCIAL_TEXT_LIMIT + 3), 1303, SOCIAL_GROUP)
    expected = [
        (fake, "text", len(raw)),
        (media, "image", 0),
        (oversized, "text", SOCIAL_TEXT_LIMIT),
    ]
    for event, segment_types, count in expected:
        offset = len(log_file.read_text())
        await social_socket.send(json.dumps(event))
        log = await wait_for_social_events(log_file, offset, event["message_id"])
        [record] = social_records(log)
        assert record["status"] == "accepted"
        assert record["segment_types"] == segment_types
        assert record["text_chars"] == str(count)
        assert record["mentions_bot"] == record["has_reply"] == "false"
        assert event["raw_message"] not in log
    await assert_no_social_api(social_socket)


async def test_social_duplicate_identity_isolated_by_bot_and_group(social_socket, social_server):
    url, log_file = social_server
    offset = len(log_file.read_text())
    second_bot = 10021
    message_id = 1401
    first = onebot_message_event("d1-first-same-id", message_id, SOCIAL_GROUP)
    other_group = onebot_message_event("d1-second-group-same-id", message_id, SECOND_SOCIAL_GROUP)
    other_bot = onebot_message_event("d1-second-bot-same-id", message_id, SOCIAL_GROUP, bot_id=second_bot)
    async with social_websocket(url, second_bot) as second_socket:
        await asyncio.gather(
            *(social_socket.send(json.dumps(event)) for event in (first, first, other_group)),
            second_socket.send(json.dumps(other_bot)),
        )
        log = await wait_for_social_events(log_file, offset, message_id, message_id, message_id, message_id)
        await asyncio.gather(assert_no_social_api(social_socket), assert_no_social_api(second_socket))
    records = social_records(log)
    accepted = [record for record in records if record["status"] == "accepted"]
    duplicates = [record for record in records if record["status"] == "duplicate"]
    distinct_chats = {record["chat_ref"] for record in accepted}
    assert len(accepted) == len(distinct_chats) == 3
    [duplicate] = duplicates
    assert duplicate["chat_ref"] in distinct_chats
    assert duplicate["duplicate"] == "true"


async def test_social_no_model_or_session_mutation_and_keeps_other_matchers(social_socket, social_server):
    _, log_file = social_server
    sender = 6677889900112
    first = await exchange_agent_turn(social_socket, log_file, "remember 我只记得指令", 1501, SOCIAL_GROUP, sender)
    assert first == "已记住。"
    previous = len(log_file.read_text())
    ordinary = onebot_message_event("remember d1-not-agent-history", 1502, SOCIAL_GROUP, sender)
    watcher = onebot_message_event("d1-other-matcher-probe 私密正文", 1503, SOCIAL_GROUP, sender)
    for event in (ordinary, watcher):
        await social_socket.send(json.dumps(event))
    log = await wait_for_social_events(log_file, previous, 1502, 1503)
    await assert_no_social_api(social_socket)
    assert [record["status"] for record in social_records(log)] == ["accepted", "accepted"]
    assert "d1_other_matcher_ran" in log
    assert "agent_model " not in log
    assert "agent_history " not in log
    assert ordinary["raw_message"] not in log
    assert watcher["raw_message"] not in log

    previous = len(log_file.read_text())
    follow_up = await exchange_agent_turn(social_socket, log_file, "recall", 1504, SOCIAL_GROUP, sender)
    assert follow_up == "我只记得指令"
    log = log_file.read_text()[previous:]
    assert log.count("agent_model ") == 1
    assert "history_turns=1" in log
    assert not social_records(log)


async def test_social_keeps_native_reply_resolution_for_commands(social_socket, social_server):
    _, log_file = social_server
    before = len(log_file.read_text())
    command = onebot_message_event("/help", 1601, SOCIAL_GROUP)
    command["message"].insert(0, {"type": "reply", "data": {"id": "99911"}})
    await social_socket.send(json.dumps(command))
    request = json.loads(await asyncio.wait_for(social_socket.recv(), timeout=3))
    assert request["action"] == "get_msg"
    assert request["params"]["message_id"] == 99911
    await social_socket.send(json.dumps({
        "status": "ok", "retcode": 0, "echo": request["echo"],
        "data": {
            "time": command["time"], "message_type": "group", "message_id": 99911,
            "real_id": 99911, "sender": {"user_id": USER_ID, "nickname": "test"},
            "message": [{"type": "text", "data": {"text": "d1-replied-message-private"}}],
        },
    }))
    request, reply = await receive_onebot_reply(social_socket, command)
    assert "/agent --reset" in reply
    await acknowledge_onebot(social_socket, request)
    log = await wait_for_social_events(log_file, before, command["message_id"])
    assert not social_records(log)
    assert "d1-replied-message-private" not in log


async def test_social_malformed_event_keeps_wire_data_out_of_logs(social_socket, social_server):
    _, log_file = social_server
    offset = len(log_file.read_text())
    invalid = onebot_message_event("d1-invalid-event-private-text", 1701, SOCIAL_GROUP)
    invalid["time"] = "d1-invalid-event-private-timestamp"
    marker = onebot_message_event("d1-valid-after-malformed", 1702, SOCIAL_GROUP)
    await social_socket.send(json.dumps(invalid))
    await social_socket.send(json.dumps(marker))
    log = await wait_for_social_events(log_file, offset, marker["message_id"])
    [record] = social_records(log)
    assert record["status"] == "accepted"
    assert "d1-invalid-event-private" not in log
    await assert_no_social_api(social_socket)


@asynccontextmanager
async def run_group_context_server(log_file, *, social_mode="enabled", settings=None):
    if settings is None:
        settings = {"SOCIAL_CONTEXT_ENABLED": "true"}
    groups = f"{SOCIAL_GROUP},{SECOND_SOCIAL_GROUP}"
    async with run_test_server(
        str(log_file), social_mode, groups, str(SOCIAL_TEXT_LIMIT), json.dumps(settings),
    ) as url:
        yield url


def group_context_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines()
        if line.startswith("group_context ")
    ]


async def receive_social_event_log(websocket, log_file, event):
    offset = len(log_file.read_text())
    await websocket.send(json.dumps(event))
    return await wait_for_social_events(log_file, offset, event["message_id"])


def social_reply_event(text, message_id, group_id, reply_to, *, user_id=USER_ID, bot_id=BOT_ID):
    event = onebot_message_event(text, message_id, group_id, user_id, bot_id=bot_id)
    event["message"].insert(0, {"type": "reply", "data": {"id": str(reply_to)}})
    return event


@pytest.mark.parametrize(
    "social_mode,settings,startup_status,perceives",
    [
        ("enabled", {}, "disabled", True),
        ("disabled", {"SOCIAL_CONTEXT_ENABLED": "true"}, "perception_inactive", False),
        ("empty_allowlist", {"SOCIAL_CONTEXT_ENABLED": "true"}, "perception_inactive", False),
        (
            "enabled",
            {"SOCIAL_CONTEXT_ENABLED": "true", "SOCIAL_CONTEXT_MAX_MESSAGES": "bad-context-value"},
            "configuration_error",
            True,
        ),
    ],
)
async def test_group_context_requires_perception_and_explicit_valid_storage(
    tmp_path, social_mode, settings, startup_status, perceives,
):
    log_file = tmp_path / "context.log"
    async with run_group_context_server(
        log_file, social_mode=social_mode, settings=settings,
    ) as url, social_websocket(url) as websocket:
        startup = log_file.read_text()
        assert f"group_context_startup status={startup_status}" in startup
        assert "bad-context-value" not in startup
        event = onebot_message_event("d2-storage-disabled-body", 2001, SOCIAL_GROUP)
        log = await receive_social_event_log(websocket, log_file, event)
        assert bool(social_records(log)) is perceives
        assert not group_context_records(log)
        assert "agent_model " not in log
        assert "d2-storage-disabled-body" not in log
        await assert_no_social_api(websocket)


async def test_group_context_shares_history_per_group_and_resolves_only_local_references(tmp_path):
    log_file = tmp_path / "context.log"
    async with run_group_context_server(log_file) as url, social_websocket(url) as websocket:
        assert "group_context_startup status=enabled" in log_file.read_text()
        sender = 6677889901223
        first_text, second_text = "d2-original-body", "d2-reply-body"
        first = onebot_message_event(first_text, 2101, SOCIAL_GROUP, sender)
        first_log = await receive_social_event_log(websocket, log_file, first)
        [created] = group_context_records(first_log)
        assert (created["event"], created["messages"], created["reference"]) == ("created", "1", "none")
        assert created["chat_ref"] == social_records(first_log)[0]["chat_ref"]

        reply = social_reply_event(second_text, 2102, SOCIAL_GROUP, 2101, user_id=sender + 1)
        reply_log = await receive_social_event_log(websocket, log_file, reply)
        [appended] = group_context_records(reply_log)
        assert (appended["event"], appended["messages"], appended["reference"]) == (
            "appended", "2", "resolved",
        )
        assert appended["chat_ref"] == created["chat_ref"]
        assert int(appended["revision"]) > int(created["revision"])
        assert int(appended["chars"]) == len(first_text + second_text)

        cross_group = social_reply_event("d2-cross-group-body", 2103, SECOND_SOCIAL_GROUP, 2101)
        cross_group_log = await receive_social_event_log(websocket, log_file, cross_group)
        [group_record] = group_context_records(cross_group_log)
        assert (group_record["event"], group_record["messages"], group_record["reference"]) == (
            "created", "1", "unresolved",
        )
        assert group_record["chat_ref"] != created["chat_ref"]

        other_bot_id = BOT_ID + 41
        async with social_websocket(url, other_bot_id) as other_bot:
            cross_bot = social_reply_event("d2-cross-bot-body", 2104, SOCIAL_GROUP, 2101, bot_id=other_bot_id)
            cross_bot_log = await receive_social_event_log(other_bot, log_file, cross_bot)
            [bot_record] = group_context_records(cross_bot_log)
            assert (bot_record["messages"], bot_record["reference"]) == ("1", "unresolved")
            assert bot_record["chat_ref"] not in {created["chat_ref"], group_record["chat_ref"]}
            await assert_no_social_api(other_bot)
        await assert_no_social_api(websocket)

        event_logs = first_log + reply_log + cross_group_log + cross_bot_log
        assert "agent_model " not in event_logs
        assert "agent_history " not in event_logs
        assert all(secret not in event_logs for secret in (
            first_text, second_text, "d2-cross-group-body", "d2-cross-bot-body",
            str(sender), str(sender + 1), str(SOCIAL_GROUP), str(SECOND_SOCIAL_GROUP),
        ))


async def test_group_context_rejects_replay_after_d1_dedup_eviction(tmp_path):
    log_file = tmp_path / "context.log"
    settings = {"SOCIAL_CONTEXT_ENABLED": "true", "SOCIAL_DEDUP_MAX_ENTRIES": "2"}
    async with run_group_context_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        first = onebot_message_event("d2-replayed-body", 2201, SOCIAL_GROUP)
        first_log = await receive_social_event_log(websocket, log_file, first)
        assert group_context_records(first_log)[0]["event"] == "created"

        repeated_log = await receive_social_event_log(websocket, log_file, first)
        assert [item["status"] for item in social_records(repeated_log)] == ["duplicate"]
        assert not group_context_records(repeated_log)

        for message_id in (2202, 2203):
            filler = onebot_message_event("d2-filler-body", message_id, SOCIAL_GROUP)
            filler_log = await receive_social_event_log(websocket, log_file, filler)
        [before] = group_context_records(filler_log)
        assert before["messages"] == "3"

        replay_log = await receive_social_event_log(websocket, log_file, first)
        assert [item["status"] for item in social_records(replay_log)] == ["accepted"]
        [duplicate] = group_context_records(replay_log)
        assert duplicate["event"] == "duplicate"
        for field in ("messages", "chars", "revision", "chat_ref"):
            assert duplicate[field] == before[field]
        await assert_no_social_api(websocket)


async def test_group_context_rejects_oversized_messages_without_altering_window(tmp_path):
    log_file = tmp_path / "context.log"
    settings = {"SOCIAL_CONTEXT_ENABLED": "true", "SOCIAL_CONTEXT_MAX_CHARS": "32"}
    async with run_group_context_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        first = onebot_message_event("d2-short-body", 2251, SOCIAL_GROUP)
        log = await receive_social_event_log(websocket, log_file, first)
        [before] = group_context_records(log)
        assert (before["event"], before["messages"]) == ("created", "1")

        text = onebot_message_event("长" * 33, 2252, SOCIAL_GROUP)
        metadata = onebot_message_event("d2-excess-segments", 2253, SOCIAL_GROUP)
        metadata["message"].extend(
            {"type": "face", "data": {"id": "7"}} for _ in range(129)
        )
        for event in (text, metadata):
            log = await receive_social_event_log(websocket, log_file, event)
            assert [item["status"] for item in social_records(log)] == ["accepted"]
            [rejected] = group_context_records(log)
            assert rejected["event"] == "rejected"
            for field in ("messages", "chars", "revision", "chat_ref"):
                assert rejected[field] == before[field]
            assert event["raw_message"] not in log
        await assert_no_social_api(websocket)


async def test_group_context_applies_d1_filters_and_leaves_agent_session_unchanged(tmp_path):
    log_file = tmp_path / "context.log"
    async with run_group_context_server(log_file) as url, social_websocket(url) as websocket:
        assert await exchange_agent_turn(websocket, log_file, "remember 指令代号", 2301, SOCIAL_GROUP, USER_ID) == "已记住。"
        before = len(log_file.read_text())
        ignored = [
            onebot_message_event("d2-unlisted-group", 2302, SOCIAL_GROUP + 50),
            onebot_message_event("d2-bot-body", 2303, SOCIAL_GROUP, BOT_ID),
            onebot_message_event("d2-private-body", 2304, None),
            onebot_message_event("/agentish d2-command-body", 2305, SOCIAL_GROUP),
        ]
        for event in ignored:
            await websocket.send(json.dumps(event))
        ignored_log = await wait_for_social_events(log_file, before, *(item["message_id"] for item in ignored))
        assert not group_context_records(ignored_log)

        malformed = onebot_message_event("d2-malformed-body", 2306, SOCIAL_GROUP)
        malformed["time"] = "d2-malformed-timestamp"
        before = len(log_file.read_text())
        await websocket.send(json.dumps(malformed))
        ordinary = onebot_message_event("remember d2-ordinary-body", 2307, SOCIAL_GROUP)
        ordinary_log = await receive_social_event_log(websocket, log_file, ordinary)
        [stored] = group_context_records(ordinary_log)
        assert (stored["event"], stored["messages"]) == ("created", "1")
        log = log_file.read_text()[before:]
        assert "agent_model " not in log
        assert "agent_history " not in log
        assert "d2-malformed" not in log
        assert "d2-ordinary-body" not in log
        await assert_no_social_api(websocket)

        before = len(log_file.read_text())
        assert await exchange_agent_turn(websocket, log_file, "recall", 2308, SOCIAL_GROUP, USER_ID) == "指令代号"
        help_event = onebot_message_event("/help", 2309, SOCIAL_GROUP)
        assert "/agent --reset" in await exchange_onebot(websocket, help_event)
        log = await wait_for_social_events(log_file, before, 2308, 2309)
        assert log.count("agent_model ") == 1
        assert "history_turns=1" in log
        assert not group_context_records(log)


async def test_group_context_idle_ttl_expires_last_message_without_new_traffic(tmp_path):
    log_file = tmp_path / "context.log"
    settings = {"SOCIAL_CONTEXT_ENABLED": "true", "SOCIAL_CONTEXT_MESSAGE_TTL": "0.3"}
    async with run_group_context_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        offset = len(log_file.read_text())
        event = onebot_message_event("d2-idle-body", 2401, SOCIAL_GROUP)
        log = await receive_social_event_log(websocket, log_file, event)
        created = next(item for item in group_context_records(log) if item["event"] == "created")
        async with asyncio.timeout(3):
            while True:
                log = log_file.read_text()[offset:]
                expired = [item for item in group_context_records(log) if item["event"] == "expired"]
                if expired:
                    break
                await asyncio.sleep(0.01)
        [record] = expired
        assert (record["messages"], record["chars"], record["expired"], record["cache_groups"]) == (
            "0", "0", "1", "0",
        )
        assert record["chat_ref"] == created["chat_ref"]
        assert int(record["revision"]) > int(created["revision"])

        reply = social_reply_event("d2-after-expiry-body", 2402, SOCIAL_GROUP, 2401)
        after_expiry = await receive_social_event_log(websocket, log_file, reply)
        restarted = next(item for item in group_context_records(after_expiry) if item["event"] == "created")
        assert (restarted["messages"], restarted["reference"]) == ("1", "unresolved")
        await assert_no_social_api(websocket)


async def test_group_context_shutdown_clears_remaining_groups(tmp_path):
    log_file = tmp_path / "context.log"
    async with run_group_context_server(log_file) as url, social_websocket(url) as websocket:
        event = onebot_message_event("d2-shutdown-body", 2501, SOCIAL_GROUP)
        log = await receive_social_event_log(websocket, log_file, event)
        [created] = group_context_records(log)
        assert (created["event"], created["messages"]) == ("created", "1")

    log = log_file.read_text()
    [cleared] = [item for item in group_context_records(log) if item["event"] == "cleared"]
    assert (cleared["cache_groups"], cleared["messages"], cleared["chars"]) == ("0", "0", "0")
    assert cleared["chat_ref"] == created["chat_ref"]
    assert "d2-shutdown-body" not in log


@asynccontextmanager
async def run_wakeup_server(log_file, *, settings=None, social_mode="enabled"):
    options = {
        "SOCIAL_CONTEXT_ENABLED": "true",
        "SOCIAL_WAKEUP_ENABLED": "true",
        "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": f"{SOCIAL_GROUP},{SECOND_SOCIAL_GROUP}",
    }
    options.update(settings or {})
    async with run_group_context_server(log_file, social_mode=social_mode, settings=options) as url:
        yield url


def wakeup_event(
    task, message_id, *, group=SOCIAL_GROUP, user=USER_ID, bot=BOT_ID, mention=None, reply_to=None,
):
    event = onebot_message_event(task, message_id, group, user, bot_id=bot)
    if reply_to is not None:
        event["message"].insert(0, {"type": "reply", "data": {"id": str(reply_to)}})
    if mention is not None:
        segment = {"type": "at", "data": {"qq": str(mention)}}
        if reply_to is None:
            event["message"].insert(0, segment)
        else:
            # Put the explicit @ after the task so it cannot be the quote's automatic @.
            event["message"].append(segment)
    return event


async def wakeup_turn(websocket, log_file, event, *, message_id):
    offset = len(log_file.read_text())
    await websocket.send(json.dumps(event, ensure_ascii=False))
    request, reply = await receive_onebot_reply(websocket, event)
    await acknowledge_onebot(websocket, request, message_id=message_id)
    log = await wait_for_social_events(log_file, offset, event["message_id"])
    return reply, log


def wakeup_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines()
        if line.startswith("social_wakeup ")
    ]


def registered_bot_messages(log):
    return [line for line in log.splitlines() if line.startswith("bot_message event=registered ")]


async def wait_for_test_log(log_file, needle, *, offset=0):
    async with asyncio.timeout(3):
        while needle not in log_file.read_text()[offset:]:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(("social_mode", "settings"), [
    ("disabled", {}),
    ("enabled", {"SOCIAL_CONTEXT_ENABLED": "false"}),
    ("enabled", {"SOCIAL_WAKEUP_ENABLED": "false"}),
    ("enabled", {"SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": ""}),
    ("enabled", {"SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SECOND_SOCIAL_GROUP)}),
    ("enabled", {"SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": "d3-invalid-private-config"}),
    ("enabled", {"SOCIAL_WAKEUP_MENTION": "false"}),
    ("enabled", {"_fixture_agent_enabled": "false"}),
])
async def test_wakeup_requires_both_local_storage_and_explicit_transfer_permission(tmp_path, social_mode, settings):
    log_file = tmp_path / "wakeup.log"
    async with run_wakeup_server(
        log_file, social_mode=social_mode, settings=settings,
    ) as url, social_websocket(url) as websocket:
        event = wakeup_event("d3-denied-private-body", 3001, mention=BOT_ID)
        log = await receive_social_event_log(websocket, log_file, event)
        await assert_no_social_api(websocket)
        assert "agent_model " not in log
        assert not registered_bot_messages(log)
        assert event["raw_message"] not in log
        assert "d3-invalid-private-config" not in log_file.read_text()


async def test_wakeup_requires_structured_bot_mention(tmp_path):
    log_file = tmp_path / "wakeup.log"
    settings = {"SOCIAL_DEDUP_MAX_ENTRIES": "1"}
    async with run_wakeup_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        media = wakeup_event("", 3107, mention=BOT_ID)
        media["message"].append({"type": "image", "data": {"file": "d3-media-only-private"}})
        ignored = [
            wakeup_event("普通消息 d3-private-ordinary", 3101),
            wakeup_event("测试助手 d3-private-nickname", 3102),
            wakeup_event(f"[CQ:at,qq={BOT_ID}] d3-private-fake-tag", 3103),
            wakeup_event("d3-private-other-member", 3104, mention=USER_ID + 100),
            wakeup_event("d3-private-at-all", 3105, mention="all"),
            wakeup_event("  ", 3106, mention=BOT_ID),
            media,
            wakeup_event("d3-private-self", 3108, user=BOT_ID, mention=BOT_ID),
            wakeup_event("d3-private-chat", 3109, group=None, mention=BOT_ID),
            wakeup_event("d3-unknown-group", 3110, group=SOCIAL_GROUP + 50, mention=BOT_ID),
        ]
        for event in ignored:
            log = await receive_social_event_log(websocket, log_file, event)
            assert "agent_model " not in log
        await assert_no_social_api(websocket)
        assert "d3-private-" not in log_file.read_text()
        assert "d3-media-only-private" not in log_file.read_text()

        event = wakeup_event("d3-basic", 3111, mention=BOT_ID)
        reply, log = await wakeup_turn(websocket, log_file, event, message_id=83111)
        assert reply == "自然请求完成。"
        [record] = wakeup_records(log)
        assert record["source"] == "mention" and record["reason"] == "dispatched"
        assert record["chat_ref"] == social_records(log)[0]["chat_ref"]
        assert int(record["revision"]) > 0
        assert log.count("agent_model ") == 1
        assert len(registered_bot_messages(log)) == 1
        assert "status=committed" in log
        assert "d3-basic" not in log

        duplicate_log = await receive_social_event_log(websocket, log_file, event)
        assert [row["status"] for row in social_records(duplicate_log)] == ["duplicate"]
        assert "agent_model " not in duplicate_log
        assert not registered_bot_messages(duplicate_log)
        await assert_no_social_api(websocket)

        # A new event evicts the trigger from D1 but not from the live D2 window.
        filler = wakeup_event("d3-window-filler", 3112)
        await receive_social_event_log(websocket, log_file, filler)
        replay_log = await receive_social_event_log(websocket, log_file, event)
        assert [row["status"] for row in social_records(replay_log)] == ["accepted"]
        assert [row["event"] for row in group_context_records(replay_log)] == ["duplicate"]
        assert "agent_model " not in replay_log
        assert not registered_bot_messages(replay_log)
        await assert_no_social_api(websocket)


@pytest.mark.parametrize(("perception_limit", "task_limit"), [(12, 12), (2000, 2000), (3000, 2000)])
async def test_wakeup_dispatches_complete_tasks_only(tmp_path, perception_limit, task_limit):
    log_file = tmp_path / "wakeup.log"
    settings = {"SOCIAL_MAX_MESSAGE_CHARS": str(perception_limit)}
    async with run_wakeup_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        long_task = wakeup_event("长" * task_limit, 3121, mention=BOT_ID)
        long_task["message"].append({"type": "text", "data": {"text": "续"}})
        log = await receive_social_event_log(websocket, log_file, long_task)
        assert [row["reason"] for row in wakeup_records(log)] == ["task_too_long"]
        assert "agent_model " not in log
        assert not registered_bot_messages(log)
        await assert_no_social_api(websocket)

        exact_task = wakeup_event("长" * task_limit, 3122, mention=BOT_ID)
        reply, log = await wakeup_turn(websocket, log_file, exact_task, message_id=83122)
        assert reply == "自然请求完成。"
        assert [row["reason"] for row in wakeup_records(log)] == ["dispatched"]


async def test_wakeup_context_redacts_member_ids_keeps_history_local_and_runs_tools(tmp_path):
    log_file = tmp_path / "wakeup.log"
    owner, other = 6677889900311, 6677889900312
    async with run_wakeup_server(log_file) as url, social_websocket(url) as websocket:
        assert await exchange_agent_turn(websocket, log_file, "remember d3-own-memory", 3201, SOCIAL_GROUP, owner) == "已记住。"
        assert await exchange_agent_turn(websocket, log_file, "remember d3-other-memory", 3202, SOCIAL_GROUP, other) == "已记住。"
        assert await exchange_agent_turn(websocket, log_file, "remember d3-private-memory", 3203, None, owner) == "已记住。"
        first = wakeup_event("d3-public-context-a", 3204, user=owner)
        second = wakeup_event("d3-public-context-b", 3205, user=other)
        second["message"].append({"type": "image", "data": {"file": "d3-media-location"}})
        cross_group = wakeup_event("d3-other-group", 3206, group=SECOND_SOCIAL_GROUP, user=owner)
        for event in (first, second, cross_group):
            log = await receive_social_event_log(websocket, log_file, event)
            assert "agent_model " not in log
        await assert_no_social_api(websocket)

        trigger = wakeup_event("d3-context-tool", 3207, user=owner, mention=BOT_ID, reply_to=3204)
        reply, log = await wakeup_turn(websocket, log_file, trigger, message_id=83207)
        assert reply == "1368"
        [record] = wakeup_records(log)
        assert record["source"] == "mention" and record["context_messages"] == "2"
        assert int(record["context_chars"]) == len("d3-public-context-a" + "d3-public-context-b")
        assert int(record["context_bytes"]) > int(record["context_chars"])
        assert log.count("agent_model ") == 2
        assert "tool=add status=ok" in log
        assert len(registered_bot_messages(log)) == 1
        assert all(secret not in log for secret in (
            "d3-context-tool", "d3-public-context", "d3-private-reasoning", str(owner), str(other), str(SOCIAL_GROUP),
        ))

        result = await exchange_agent_turn(websocket, log_file, "d3-check-history", 3208, SOCIAL_GROUP, owner)
        assert result == "会话核对通过。"


async def test_wakeup_trusted_replies_require_bot_mention_and_are_scoped(tmp_path):
    log_file = tmp_path / "wakeup.log"
    async with run_wakeup_server(log_file) as url, social_websocket(url) as websocket:
        manual = wakeup_event("/agent remember d3-manual-source", 3301, mention=BOT_ID)
        reply, log = await wakeup_turn(websocket, log_file, manual, message_id=83301)
        assert reply == "已记住。"
        assert not wakeup_records(log) and len(registered_bot_messages(log)) == 1
        assert not social_records(log)

        fixed = wakeup_event("/help", 3302, mention=BOT_ID)
        reply, log = await wakeup_turn(websocket, log_file, fixed, message_id=83302)
        assert "/agent --reset" in reply
        assert not wakeup_records(log) and not registered_bot_messages(log)

        automatic_mention = wakeup_event("d3-quote-with-automatic-mention", 3311, reply_to=83301)
        automatic_mention["message"].insert(1, {"type": "at", "data": {"qq": str(BOT_ID)}})
        for event in (
            wakeup_event("d3-trusted-quote-without-mention", 3303, reply_to=83301),
            automatic_mention,
            wakeup_event("", 3304, mention=BOT_ID, reply_to=83301),
        ):
            log = await receive_social_event_log(websocket, log_file, event)
            assert "agent_model " not in log
        await assert_no_social_api(websocket)

        for event in (
            wakeup_event("d3-quote-untrusted-user", 3305, mention=BOT_ID, reply_to=3301),
            wakeup_event("d3-quote-untrusted-fixed", 3306, mention=BOT_ID, reply_to=83302),
            wakeup_event(
                "d3-quote-untrusted-other-group", 3307, group=SECOND_SOCIAL_GROUP,
                mention=BOT_ID, reply_to=83301,
            ),
        ):
            reply, log = await wakeup_turn(websocket, log_file, event, message_id=event["message_id"] + 80_000)
            assert reply == "自然请求完成。"
            assert log.count("agent_model ") == 1

        async with social_websocket(url, BOT_ID + 17) as other_bot:
            event = wakeup_event(
                "d3-quote-untrusted-other-bot", 3308, bot=BOT_ID + 17, mention=BOT_ID + 17, reply_to=83301,
            )
            reply, log = await wakeup_turn(other_bot, log_file, event, message_id=83308)
            assert reply == "自然请求完成。"
            assert log.count("agent_model ") == 1
            await assert_no_social_api(other_bot)
        await assert_no_social_api(websocket)

        event = wakeup_event("d3-quote-agent", 3309, mention=BOT_ID, reply_to=83301)
        reply, log = await wakeup_turn(websocket, log_file, event, message_id=83309)
        assert reply == "自然请求完成。"
        [record] = wakeup_records(log)
        assert record["source"] == "mention"
        assert log.count("agent_model ") == len(registered_bot_messages(log)) == 1

        both = wakeup_event("d3-quote-natural", 3310, mention=BOT_ID, reply_to=83309)
        reply, log = await wakeup_turn(websocket, log_file, both, message_id=83310)
        assert reply == "自然请求完成。"
        [record] = wakeup_records(log)
        assert record["source"] == "mention"
        assert log.count("agent_model ") == len(registered_bot_messages(log)) == 1
        await assert_no_social_api(websocket)


async def test_wakeup_mention_omits_expired_reply_without_remote_lookup(tmp_path):
    log_file = tmp_path / "wakeup.log"
    settings = {"SOCIAL_BOT_MESSAGE_TTL": "0.2", "SOCIAL_CONTEXT_MESSAGE_TTL": "0.5"}
    async with run_wakeup_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        original = agent_task_event("remember d3-expired-registry", 3401, SOCIAL_GROUP)
        reply, log = await wakeup_turn(websocket, log_file, original, message_id=83401)
        assert reply == "已记住。"
        assert len(registered_bot_messages(log)) == 1
        await wait_for_test_log(log_file, "bot_message event=expired")

        event = wakeup_event("d3-reference-after-ttl", 3402, mention=BOT_ID, reply_to=83401)
        reply, log = await wakeup_turn(websocket, log_file, event, message_id=83402)
        assert reply == "自然请求完成。"
        assert log.count("agent_model ") == len(registered_bot_messages(log)) == 1
        await assert_no_social_api(websocket)


async def release_wakeup_test_turn(websocket, log_file, pending, *, release_id):
    offset = len(log_file.read_text())
    release = wakeup_event("/agent release", release_id, group=None, user=USER_ID + 8)
    await websocket.send(json.dumps(release))
    replies = {}
    for _ in range(2):
        request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=3))
        assert request["action"] == "send_msg"
        params = request["params"]
        kind = params["message_type"]
        event = release if kind == "private" else pending
        assert params["user_id"] == event["user_id"]
        assert params.get("group_id") == event.get("group_id")
        replies[kind] = "".join(segment["data"]["text"] for segment in params["message"])
        await acknowledge_onebot(websocket, request, message_id=event["message_id"] + 100_000)
    assert replies["private"] == "独立会话完成"
    log = await wait_for_social_events(log_file, offset, pending["message_id"], release_id)
    return replies["group"], log


async def test_wakeup_and_manual_share_group_slot_and_keep_snapshot_while_waiting(tmp_path):
    log_file = tmp_path / "wakeup.log"
    async with run_wakeup_server(log_file) as url, social_websocket(url) as websocket:
        manual = agent_task_event("hold", 3501, SOCIAL_GROUP)
        offset = len(log_file.read_text())
        await websocket.send(json.dumps(manual))
        await wait_for_test_log(log_file, "mock_turn_waiting", offset=offset)
        natural_busy = wakeup_event("d3-busy-natural", 3502, user=USER_ID + 1, mention=BOT_ID)
        reply, log = await wakeup_turn(websocket, log_file, natural_busy, message_id=83502)
        assert "正忙" in reply
        assert "agent_model " not in log and "reason=busy" in log
        assert "status=committed" not in log and not registered_bot_messages(log)
        reply, log = await release_wakeup_test_turn(websocket, log_file, manual, release_id=3503)
        assert reply == "第一轮完成"
        assert len(registered_bot_messages(log)) == 1

        natural = wakeup_event("d3-hold", 3504, mention=BOT_ID)
        offset = len(log_file.read_text())
        await websocket.send(json.dumps(natural))
        await wait_for_test_log(log_file, "mock_turn_waiting", offset=offset)

        ordinary = wakeup_event("d3-arrived-during-inference", 3505, user=USER_ID + 2)
        ordinary_log = await receive_social_event_log(websocket, log_file, ordinary)
        [appended] = group_context_records(ordinary_log)
        assert appended["event"] == "appended"
        assert "agent_model " not in ordinary_log
        await assert_no_social_api(websocket)

        manual_busy = agent_task_event("hold", 3506, SOCIAL_GROUP, user_id=USER_ID + 3)
        reply, log = await wakeup_turn(websocket, log_file, manual_busy, message_id=83506)
        assert "正忙" in reply
        assert "agent_model " not in log and "reason=busy" in log
        assert "status=committed" not in log and not registered_bot_messages(log)
        reply, log = await release_wakeup_test_turn(websocket, log_file, natural, release_id=3507)
        assert reply == "自然请求完成。"
        assert "tool=add status=ok" in log
        assert len(registered_bot_messages(log)) == 1
        assert "d3-arrived-during-inference" not in log_file.read_text()


@pytest.mark.parametrize(("status", "retcode", "message_id", "delivery"), [
    ("failed", 1404, 83601, "failed"),
    ("async", 1, 83601, "unconfirmed"),
    ("ok", 1, 83601, "unconfirmed"),
    ("ok", 0, "83601", "unconfirmed"),
    ("ok", 0, None, "unconfirmed"),
])
async def test_wakeup_unverified_delivery_neither_registers_nor_commits(
    tmp_path, status, retcode, message_id, delivery,
):
    log_file = tmp_path / "wakeup.log"
    async with run_wakeup_server(log_file) as url, social_websocket(url) as websocket:
        trigger = wakeup_event("d3-ack-failure", 3601, mention=BOT_ID)
        offset = len(log_file.read_text())
        await websocket.send(json.dumps(trigger))
        request, reply = await receive_onebot_reply(websocket, trigger)
        assert reply == "自然请求完成。"
        await websocket.send(json.dumps({
            "status": status, "retcode": retcode, "data": {"message_id": message_id},
            "echo": request["echo"], "message": "d3-private-api-error",
        }))
        log = await wait_for_social_events(log_file, offset, trigger["message_id"])
        assert re.search(rf"agent_delivery .+ status={delivery}", log)
        assert "agent_history " in log and "status=committed" not in log
        assert not registered_bot_messages(log) and "d3-private-api-error" not in log

        fresh = wakeup_event("d3-check-empty-history", 3602, mention=BOT_ID, reply_to=83601)
        reply, log = await wakeup_turn(websocket, log_file, fresh, message_id=83603)
        assert reply == "自然请求完成。"
        assert log.count("agent_model ") == 1
        assert len(registered_bot_messages(log)) == 1
        await assert_no_social_api(websocket)


@pytest.mark.parametrize(("task", "message"), [
    ("d3-model-error", "模型调用失败"),
    ("d3-timeout", "超时"),
    ("d3-cancel", None),
])
async def test_wakeup_model_failures_release_the_group_without_committing(tmp_path, task, message):
    log_file = tmp_path / "wakeup.log"
    async with run_wakeup_server(log_file) as url, social_websocket(url) as websocket:
        trigger = wakeup_event(task, 3701, mention=BOT_ID)
        if message is None:
            offset = len(log_file.read_text())
            await websocket.send(json.dumps(trigger))
            await wait_for_test_log(log_file, "reason=cancelled", offset=offset)
            log = log_file.read_text()[offset:]
            await assert_no_social_api(websocket)
        else:
            reply, log = await wakeup_turn(websocket, log_file, trigger, message_id=83701)
            assert message in reply
        assert not registered_bot_messages(log) and "status=committed" not in log
        assert "d3-private-provider-error" not in log

        fresh = wakeup_event("d3-check-empty-history", 3702, mention=BOT_ID)
        reply, log = await wakeup_turn(websocket, log_file, fresh, message_id=83702)
        assert reply == "自然请求完成。"
        assert len(registered_bot_messages(log)) == 1


@asynccontextmanager
async def run_buffer_server(log_file, *, settings=None):
    options = {
        "SOCIAL_BUFFER_ENABLED": "true",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "0.65",
        "SOCIAL_BUFFER_EMPTY_MENTION_SECONDS": "0.9",
        "SOCIAL_BUFFER_MAX_WAIT_SECONDS": "1.8",
    }
    options.update(settings or {})
    async with run_wakeup_server(log_file, settings=options) as url:
        yield url


def pending_turn_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines()
        if line.startswith("pending_turn ")
    ]


async def receive_buffer_reply(websocket, log_file, anchor, offset, *, status="ok"):
    request, reply = await receive_onebot_reply(websocket, anchor)
    await acknowledge_onebot(websocket, request, status=status, message_id=anchor["message_id"] + 80_000)
    [dispatch] = [
        item for item in pending_turn_records(log_file.read_text()[offset:])
        if item["status"] == "dispatched"
    ]
    await wait_for_test_log(log_file, f"agent_request turn_id={dispatch['turn_id']}", offset=offset)
    return reply, log_file.read_text()[offset:]


async def test_buffer_combines_one_owner_task_and_commits_once(tmp_path):
    log_file = tmp_path / "buffer.log"
    owner = 6677889900411
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_MAX_MESSAGES": "2",
    }) as url, social_websocket(url) as websocket:
        anchor = wakeup_event("d4-alpha", 4001, user=owner, mention=BOT_ID)
        anchor["message"].append({"type": "image", "data": {"file": "d4-raw-media"}})
        start = len(log_file.read_text())
        opening = await receive_social_event_log(websocket, log_file, anchor)
        [created] = pending_turn_records(opening)
        assert created["status"] == "created"
        assert "agent_model " not in opening

        replay = await receive_social_event_log(websocket, log_file, anchor)
        assert [item["status"] for item in social_records(replay)] == ["duplicate"]
        assert not pending_turn_records(replay)
        assert "agent_model " not in replay

        await receive_social_event_log(websocket, log_file, wakeup_event("d4-beta", 4002, user=owner))
        reply, log = await receive_buffer_reply(websocket, log_file, anchor, start)
        assert reply == "42"
        records = pending_turn_records(log)
        assert {item["pending_turn_id"] for item in records} == {created["pending_turn_id"]}
        assert sum(item["status"] == "frozen" for item in records) == 1
        assert [item["messages"] for item in records if item["status"] == "dispatched"] == ["2"]
        assert log.count("agent_model ") == 2
        assert "tool=add status=ok" in log and log.count("status=committed") == 1
        assert len(registered_bot_messages(log)) == 1
        assert all(marker not in log for marker in (
            "d4-alpha", "d4-beta", "d4-private-reasoning", "d4-raw-media", str(owner), str(SOCIAL_GROUP),
        ))

        trailing = await receive_social_event_log(
            websocket, log_file, wakeup_event("d4-after-reply-ordinary", 4003, user=owner),
        )
        assert not pending_turn_records(trailing) and "agent_model " not in trailing
        await assert_no_social_api(websocket)
        assert await exchange_agent_turn(
            websocket, log_file, "d4-check-history", 4004, SOCIAL_GROUP, owner,
        ) == "批次会话核对通过。"


async def test_buffer_empty_mention_waits_for_follow_up_and_expires_silently(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_MAX_MESSAGES": "1",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "0.2",
        "SOCIAL_BUFFER_EMPTY_MENTION_SECONDS": "0.4",
    }) as url, social_websocket(url) as websocket:
        expired = wakeup_event("", 4101, mention=BOT_ID)
        offset = len(log_file.read_text())
        log = await receive_social_event_log(websocket, log_file, expired)
        assert [item["status"] for item in pending_turn_records(log)] == ["created"]
        await wait_for_test_log(log_file, "pending_turn status=discarded", offset=offset)
        trailing = await receive_social_event_log(
            websocket, log_file, wakeup_event("d4-too-late-for-empty-mention", 4102),
        )
        assert not pending_turn_records(trailing)
        assert "agent_model " not in log_file.read_text()[offset:]
        await assert_no_social_api(websocket)

        start = len(log_file.read_text())
        anchor = wakeup_event("", 4103, mention=BOT_ID)
        log = await receive_social_event_log(websocket, log_file, anchor)
        assert [item["status"] for item in pending_turn_records(log)] == ["created"]
        assert "agent_model " not in log
        await receive_social_event_log(websocket, log_file, wakeup_event("d4-empty-follow-up", 4104))
        reply, log = await receive_buffer_reply(websocket, log_file, anchor, start)
        assert reply == "批次请求完成。"
        assert log.count("agent_model ") == 1 and log.count("status=committed") == 1
        assert [item["messages"] for item in pending_turn_records(log) if item["status"] == "dispatched"] == ["1"]
        await assert_no_social_api(websocket)


async def test_buffer_other_senders_and_ineligible_messages_cannot_claim_or_extend_task(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_MAX_MESSAGES": "2",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "1.0",
    }) as url, social_websocket(url) as websocket:
        start = len(log_file.read_text())
        anchor = wakeup_event("d4-room-owner", 4201, mention=BOT_ID)
        await receive_social_event_log(websocket, log_file, anchor)
        for event in (
            wakeup_event("d4-room-ordinary", 4202, user=USER_ID + 1),
            wakeup_event("d4-room-competitor", 4203, user=USER_ID + 1, mention=BOT_ID),
            wakeup_event("d4-room-other-mention", 4204, mention=USER_ID + 1),
            wakeup_event("d4-room-at-all", 4205, mention="all"),
            wakeup_event("d4-room-unknown-quote", 4206, reply_to=99991),
        ):
            log = await receive_social_event_log(websocket, log_file, event)
            assert "agent_model " not in log
            assert not any(item["status"] == "appended" for item in pending_turn_records(log))
        assert any(
            item["status"] == "rejected" for item in pending_turn_records(log_file.read_text()[start:])
        )
        await receive_social_event_log(websocket, log_file, wakeup_event("d4-room-finish", 4207))
        reply, log = await receive_buffer_reply(websocket, log_file, anchor, start)
        assert reply == "批次请求完成。"
        assert [item["messages"] for item in pending_turn_records(log) if item["status"] == "dispatched"] == ["2"]
        assert log.count("agent_model ") == 1 and len(registered_bot_messages(log)) == 1
        assert "d4-room-" not in log
        await assert_no_social_api(websocket)


@pytest.mark.parametrize("action", ["command", "reset"])
async def test_buffer_explicit_owner_command_cancels_only_waiting_batch(tmp_path, action):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "0.55",
    }) as url, social_websocket(url) as websocket:
        start = len(log_file.read_text())
        anchor = wakeup_event("d4-cancelled-body", 4301, mention=BOT_ID)
        log = await receive_social_event_log(websocket, log_file, anchor)
        [waiting] = pending_turn_records(log)
        assert waiting["status"] == "created"

        # A command from another user must not cancel the owner's pending task.
        other = onebot_message_event("/agent --reset", 4302, SOCIAL_GROUP, USER_ID + 1)
        await exchange_onebot(websocket, other)
        assert not any(item["status"] == "cancelled" for item in pending_turn_records(log_file.read_text()[start:]))
        # An unmentioned task, unlike a valid explicit command, also leaves it intact.
        naked = onebot_message_event("/agent d4-unmentioned-cancel", 4303, SOCIAL_GROUP)
        log = await receive_social_event_log(websocket, log_file, naked)
        assert not pending_turn_records(log)

        own = (
            agent_task_event("remember d4-explicit-route", 4304, SOCIAL_GROUP)
            if action == "command"
            else onebot_message_event("/agent --reset", 4304, SOCIAL_GROUP)
        )
        result = await exchange_onebot(websocket, own)
        assert ("已记住" if action == "command" else "清空") in result
        await wait_for_social_events(log_file, start, 4304)
        log = log_file.read_text()[start:]
        [cancelled] = [item for item in pending_turn_records(log) if item["status"] == "cancelled"]
        assert cancelled["pending_turn_id"] == waiting["pending_turn_id"]
        assert log.count("agent_model ") == int(action == "command")
        assert not any(item["status"] == "dispatched" for item in pending_turn_records(log))
        assert "d4-cancelled-body" not in log
        await assert_no_social_api(websocket)


@pytest.mark.parametrize("overflow_kind", ["batch_capacity", "perception_limit"])
async def test_buffer_overflow_rejects_whole_new_message_and_runs_existing_batch_once(tmp_path, overflow_kind):
    log_file = tmp_path / "buffer.log"
    settings = {"SOCIAL_BUFFER_MAX_CHARS": "10"} if overflow_kind == "batch_capacity" else {}
    overflow_text = "d4-exceeds-capacity"
    if overflow_kind == "perception_limit":
        overflow_text += "x" * SOCIAL_TEXT_LIMIT
    reason = "character_overflow" if overflow_kind == "batch_capacity" else "text_truncated"
    async with run_buffer_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        oversized_opening = wakeup_event("opening-" + overflow_text, 4400, mention=BOT_ID)
        log = await receive_social_event_log(websocket, log_file, oversized_opening)
        [rejected] = pending_turn_records(log)
        assert (rejected["status"], rejected["reason"]) == ("rejected", reason)
        assert "agent_model " not in log
        start = len(log_file.read_text())
        anchor = wakeup_event("d4-fit", 4401, mention=BOT_ID)
        await receive_social_event_log(websocket, log_file, anchor)
        await receive_social_event_log(websocket, log_file, wakeup_event(overflow_text + "!", 4402))
        reply, log = await receive_buffer_reply(websocket, log_file, anchor, start)
        assert reply == "批次请求完成。"
        records = pending_turn_records(log)
        assert any(item["status"] == "rejected" and item["reason"] == reason for item in records)
        assert [item["messages"] for item in records if item["status"] == "dispatched"] == ["1"]
        assert log.count("agent_model ") == 1 and "d4-exceeds-capacity" not in log
        await assert_no_social_api(websocket)


async def test_buffer_wait_does_not_take_agent_slot_and_shared_busy_reply_never_retries(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "0.7",
    }) as url, social_websocket(url) as websocket:
        start = len(log_file.read_text())
        anchor = wakeup_event("d4-delayed-busy", 4501, mention=BOT_ID)
        waiting = await receive_social_event_log(websocket, log_file, anchor)
        assert [item["status"] for item in pending_turn_records(waiting)] == ["created"]
        assert "agent_model " not in waiting

        # This would receive a busy response if waiting occupied the group's Agent slot.
        manual = agent_task_event("hold", 4502, SOCIAL_GROUP, user_id=USER_ID + 3)
        manual_offset = len(log_file.read_text())
        await websocket.send(json.dumps(manual))
        await wait_for_test_log(log_file, "mock_turn_waiting", offset=manual_offset)
        delayed_reply, log = await receive_buffer_reply(websocket, log_file, anchor, start)
        assert "正忙" in delayed_reply and "agent_model " not in log
        assert "reason=busy" in log and not registered_bot_messages(log)
        assert "status=committed" not in log

        reply, released = await release_wakeup_test_turn(websocket, log_file, manual, release_id=4503)
        assert reply == "第一轮完成"
        assert released.count("agent_model ") == 2
        await assert_no_social_api(websocket)


async def test_buffer_running_batch_keeps_shared_slot_and_plain_messages_only_enter_d2(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_MAX_MESSAGES": "1",
    }) as url, social_websocket(url) as websocket:
        start = len(log_file.read_text())
        anchor = wakeup_event("d4-hold", 4551, mention=BOT_ID)
        await receive_social_event_log(websocket, log_file, anchor)
        await wait_for_test_log(log_file, "mock_buffer_waiting", offset=start)
        ordinary = await receive_social_event_log(
            websocket, log_file, wakeup_event("d4-during-batched-inference", 4552),
        )
        assert [item["event"] for item in group_context_records(ordinary)] == ["appended"]
        assert not pending_turn_records(ordinary)
        assert "agent_model " not in ordinary
        manual = agent_task_event("hold", 4553, SOCIAL_GROUP, user_id=USER_ID + 1)
        reply, busy = await wakeup_turn(websocket, log_file, manual, message_id=84553)
        assert "正忙" in reply and "agent_model " not in busy
        # The queued batch is dispatched outside the original event handler, so
        # its postprocessor marker has already run when its API reply arrives.
        release = wakeup_event("/agent release", 4554, group=None, user=USER_ID + 8)
        await websocket.send(json.dumps(release))
        received = {}
        for _ in range(2):
            request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=3))
            assert request["action"] == "send_msg"
            params = request["params"]
            kind = params["message_type"]
            assert params["user_id"] == (USER_ID if kind == "group" else USER_ID + 8)
            received[kind] = "".join(segment["data"]["text"] for segment in params["message"])
            await acknowledge_onebot(websocket, request, message_id=84550 + len(received))
        assert received == {"group": "批次请求完成。", "private": "独立会话完成"}
        [dispatch] = [
            item for item in pending_turn_records(log_file.read_text()[start:])
            if item["status"] == "dispatched"
        ]
        await wait_for_test_log(log_file, f"agent_request turn_id={dispatch['turn_id']}", offset=start)
        await assert_no_social_api(websocket)


async def test_buffer_rechecks_trusted_references_before_model_call(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BOT_MESSAGE_TTL": "0.6",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "1.1",
        "SOCIAL_BUFFER_MAX_WAIT_SECONDS": "2.2",
    }) as url, social_websocket(url) as websocket:
        seed = agent_task_event("remember d4-reference-origin", 4601, SOCIAL_GROUP)
        reply, log = await wakeup_turn(websocket, log_file, seed, message_id=84601)
        assert reply == "已记住。" and len(registered_bot_messages(log)) == 1

        start = len(log_file.read_text())
        anchored = wakeup_event("d4-expiring-reference-task", 4602, mention=BOT_ID, reply_to=84601)
        log = await receive_social_event_log(websocket, log_file, anchored)
        assert [item["status"] for item in pending_turn_records(log)] == ["created"]
        await wait_for_test_log(log_file, "pending_turn status=discarded", offset=start)
        log = log_file.read_text()[start:]
        assert "bot_message event=expired" in log
        assert "reason=reference_invalid" in log and "agent_model " not in log
        assert not registered_bot_messages(log) and "d4-expiring-reference-task" not in log
        await assert_no_social_api(websocket)


async def test_buffer_trusted_reference_can_continue_only_an_owners_open_task(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_MAX_MESSAGES": "2",
    }) as url, social_websocket(url) as websocket:
        seed = agent_task_event("remember d4-reference-origin", 4651, SOCIAL_GROUP, user_id=USER_ID + 1)
        reply, log = await wakeup_turn(websocket, log_file, seed, message_id=84651)
        assert reply == "已记住。" and len(registered_bot_messages(log)) == 1

        quote_alone = wakeup_event("d4-quote-without-anchor", 4652, reply_to=84651)
        log = await receive_social_event_log(websocket, log_file, quote_alone)
        assert not pending_turn_records(log) and "agent_model " not in log

        start = len(log_file.read_text())
        anchor = wakeup_event("d4-quote-owner", 4653, mention=BOT_ID)
        await receive_social_event_log(websocket, log_file, anchor)
        quote_part = wakeup_event("d4-quote-part", 4654, reply_to=84651)
        await receive_social_event_log(websocket, log_file, quote_part)
        reply, log = await receive_buffer_reply(websocket, log_file, anchor, start)
        assert reply == "批次请求完成。"
        assert [item["messages"] for item in pending_turn_records(log) if item["status"] == "dispatched"] == ["2"]
        assert log.count("agent_model ") == 1 and log.count("status=committed") == 1
        assert "d4-quote" not in log
        await assert_no_social_api(websocket)


@pytest.mark.parametrize(("task", "status", "expected_reply"), [
    ("d4-error", "ok", "模型调用失败"),
    ("d4-timeout", "ok", "超时"),
    ("d4-cancel", "ok", None),
    ("d4-fit", "failed", "批次请求完成"),
], ids=["model", "timeout", "cancel", "receipt"])
async def test_buffer_failure_leaves_no_history_or_registered_reply(tmp_path, task, status, expected_reply):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_BUFFER_MAX_MESSAGES": "1",
    }) as url, social_websocket(url) as websocket:
        start = len(log_file.read_text())
        anchor = wakeup_event(task, 4701, mention=BOT_ID)
        await receive_social_event_log(websocket, log_file, anchor)
        if expected_reply is None:
            await wait_for_test_log(log_file, "reason=cancelled", offset=start)
            log = log_file.read_text()[start:]
            await assert_no_social_api(websocket)
        else:
            reply, log = await receive_buffer_reply(websocket, log_file, anchor, start, status=status)
            assert expected_reply in reply
        assert "status=committed" not in log and not registered_bot_messages(log)
        assert "d4-private-model-error" not in log
        fresh_offset = len(log_file.read_text())
        fresh = wakeup_event("d4-after-failure", 4702, mention=BOT_ID)
        await receive_social_event_log(websocket, log_file, fresh)
        reply, log = await receive_buffer_reply(websocket, log_file, fresh, fresh_offset)
        assert reply == "批次请求完成。"
        assert "status=committed" in log and len(registered_bot_messages(log)) == 1
        await assert_no_social_api(websocket)


async def test_buffer_respects_transfer_permission_and_clears_waiting_task_at_shutdown(tmp_path):
    log_file = tmp_path / "buffer.log"
    async with run_buffer_server(log_file, settings={
        "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "1.4",
    }) as url, social_websocket(url) as websocket:
        startup = log_file.read_text()
        assert "social_buffer_startup status=enabled" in startup
        for event in (
            wakeup_event("d4-unauthorized-transfer", 4801, group=SECOND_SOCIAL_GROUP, mention=BOT_ID),
            wakeup_event("d4-unlisted-group", 4802, group=SOCIAL_GROUP + 20, mention=BOT_ID),
            wakeup_event("d4-private-chat", 4803, group=None, mention=BOT_ID),
            wakeup_event("d4-plain-without-a-task", 4804),
            wakeup_event("[CQ:at,qq=10001] d4-forged-without-a-task", 4805),
        ):
            log = await receive_social_event_log(websocket, log_file, event)
            assert not pending_turn_records(log) and "agent_model " not in log
        pending = wakeup_event("d4-waiting-when-shutdown", 4806, mention=BOT_ID)
        log = await receive_social_event_log(websocket, log_file, pending)
        assert [item["status"] for item in pending_turn_records(log)] == ["created"]

    log = log_file.read_text()
    assert [item["status"] for item in pending_turn_records(log)] in (
        ["created", "cancelled"],
        ["created", "discarded"],
    )
    assert "agent_model " not in log and not registered_bot_messages(log)
    assert "d4-" not in log


SOCIAL_GATE_TEST_TEXT = "谁能帮我核对这份本地测试资料？"
SOCIAL_GATE_TEST_SETTINGS = {
    "SOCIAL_GATE_ENABLED": "true",
    "SOCIAL_GATE_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
}


@asynccontextmanager
async def run_social_gate_server(log_file, *, settings=None, social_mode="enabled"):
    options = {"SOCIAL_CONTEXT_ENABLED": "true", **SOCIAL_GATE_TEST_SETTINGS}
    options.update(settings or {})
    async with run_group_context_server(log_file, social_mode=social_mode, settings=options) as url:
        yield url


def social_gate_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines()
        if line.startswith("social_gate ")
    ]


@pytest.mark.parametrize(("social_mode", "settings", "status", "stored"), [
    ("enabled", {}, "disabled", True),
    ("enabled", {"SOCIAL_GATE_ENABLED": "true"}, "empty_allowlist", True),
    ("enabled", {"SOCIAL_GATE_GROUP_ALLOWLIST": "gate-private-invalid-value"}, "configuration_error", True),
    ("enabled", {"SOCIAL_GATE_COOLDOWN_SECONDS": "nan"}, "configuration_error", True),
    ("enabled", {"SOCIAL_CONTEXT_ENABLED": "false"}, None, False),
    ("disabled", {}, None, False),
], ids=["default", "empty-list", "invalid-list", "invalid-number", "context-off", "perception-off"])
async def test_social_gate_starts_only_with_valid_opt_in(tmp_path, social_mode, settings, status, stored):
    log_file = tmp_path / "gate.log"
    options = {"SOCIAL_CONTEXT_ENABLED": "true"}
    if status not in {"disabled", "empty_allowlist"}:
        options.update(SOCIAL_GATE_TEST_SETTINGS)
    options.update(settings)
    async with run_group_context_server(log_file, social_mode=social_mode, settings=options) as url:
        async with social_websocket(url) as websocket:
            startup = log_file.read_text()
            assert "social_gate_startup status=enabled" not in startup
            if status is not None:
                assert f"social_gate_startup status={status}" in startup
            log = await receive_social_event_log(websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5101))
            assert bool(group_context_records(log)) is stored
            assert not social_gate_records(log)
            assert "gate-private-invalid-value" not in startup
            assert "agent_model " not in log and "agent_tool " not in log
            await assert_no_social_api(websocket)


async def test_social_gate_uses_both_local_lists_without_agent_or_transfer_permission(tmp_path):
    log_file = tmp_path / "gate.log"
    unperceived_group = SOCIAL_GROUP + 40
    settings = {
        "SOCIAL_GATE_GROUP_ALLOWLIST": f"{SOCIAL_GROUP},{unperceived_group}",
        "SOCIAL_WAKEUP_ENABLED": "true",
        "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SECOND_SOCIAL_GROUP),
        "_fixture_agent_enabled": "false",
    }
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        assert "social_gate_startup status=enabled" in log_file.read_text()
        only_transfer = await receive_social_event_log(
            websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5111, group=SECOND_SOCIAL_GROUP),
        )
        assert len(group_context_records(only_transfer)) == 1
        assert not any(item["status"] == "accepted" for item in social_gate_records(only_transfer))
        only_gate = await receive_social_event_log(
            websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5112, group=unperceived_group),
        )
        assert not group_context_records(only_gate) and not social_gate_records(only_gate)

        both_local = await receive_social_event_log(websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5113))
        [context] = group_context_records(both_local)
        [accepted] = social_gate_records(both_local)
        assert (accepted["status"], accepted["reason"], accepted["rule"]) == ("accepted", "accepted", "open_help")
        assert (accepted["chat_ref"], accepted["revision"]) == (context["chat_ref"], context["revision"])
        assert "agent_model " not in both_local and "agent_tool " not in both_local
        await assert_no_social_api(websocket)


async def test_social_gate_acceptance_logs_metadata_without_replies_tools_or_user_history(tmp_path):
    log_file = tmp_path / "gate.log"
    sender = 6677889900541
    async with run_social_gate_server(log_file) as url, social_websocket(url) as websocket:
        assert await exchange_agent_turn(
            websocket, log_file, "remember d51-own-memory", 5121, SOCIAL_GROUP, sender,
        ) == "已记住。"
        log = await receive_social_event_log(
            websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5122, user=sender),
        )
        [accepted] = social_gate_records(log)
        assert (accepted["status"], accepted["group_used"], accepted["global_used"], accepted["tracked_groups"]) == (
            "accepted", "1", "1", "1",
        )
        assert re.fullmatch(r"[0-9a-f]{16}", accepted["chat_ref"])
        assert not any(marker in log for marker in (
            "agent_model ", "agent_tool ", "agent_history ", "agent_slot ", "agent_delivery ",
            SOCIAL_GATE_TEST_TEXT, str(sender), str(SOCIAL_GROUP), "d51-own-memory", "test-key",
        ))
        await assert_no_social_api(websocket)

        offset = len(log_file.read_text())
        assert await exchange_agent_turn(websocket, log_file, "recall", 5123, SOCIAL_GROUP, sender) == "d51-own-memory"
        after = log_file.read_text()[offset:]
        assert "history_turns=1" in after and not social_gate_records(after)


async def test_social_gate_ignores_plain_chat_targeted_messages_and_command_paths(tmp_path):
    log_file = tmp_path / "gate.log"
    async with run_wakeup_server(log_file, settings=SOCIAL_GATE_TEST_SETTINGS) as url:
        async with social_websocket(url) as websocket:
            media = wakeup_event("", 5131)
            media["message"] = [{"type": "image", "data": {"file": "gate-private-media"}}]
            for event in (
                media,
                wakeup_event("今天聊得挺开心。", 5132),
                wakeup_event("好了吗？", 5133),
                wakeup_event("小王，" + SOCIAL_GATE_TEST_TEXT, 5134),
                wakeup_event(SOCIAL_GATE_TEST_TEXT, 5135, mention=USER_ID + 1),
                wakeup_event(SOCIAL_GATE_TEST_TEXT, 5136, mention="all"),
                wakeup_event(SOCIAL_GATE_TEST_TEXT, 5137, reply_to=99901),
                wakeup_event(SOCIAL_GATE_TEST_TEXT, 5138, user=BOT_ID),
                wakeup_event(SOCIAL_GATE_TEST_TEXT, 5139, group=None),
                wakeup_event("/agent " + SOCIAL_GATE_TEST_TEXT, 5140),
            ):
                log = await receive_social_event_log(websocket, log_file, event)
                assert not any(item["status"] == "accepted" for item in social_gate_records(log))
                assert "agent_model " not in log and "agent_tool " not in log
            await assert_no_social_api(websocket)

            fixed = onebot_message_event("/echo " + SOCIAL_GATE_TEST_TEXT, 5141, SOCIAL_GROUP)
            fixed_reply, fixed_log = await wakeup_turn(websocket, log_file, fixed, message_id=85141)
            assert fixed_reply == SOCIAL_GATE_TEST_TEXT
            assert not social_gate_records(fixed_log) and "agent_model " not in fixed_log
            natural = wakeup_event("d3-check-empty-history", 5142, mention=BOT_ID)
            natural_reply, natural_log = await wakeup_turn(websocket, log_file, natural, message_id=85142)
            assert natural_reply == "自然请求完成。"
            assert not social_gate_records(natural_log) and natural_log.count("agent_model ") == 1
            await assert_no_social_api(websocket)


async def test_social_gate_deduplicates_after_d1_and_d2_evict_and_samples_cooldown_logs(tmp_path):
    log_file = tmp_path / "gate.log"
    settings = {"SOCIAL_DEDUP_MAX_ENTRIES": "1", "SOCIAL_CONTEXT_MAX_MESSAGES": "1"}
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        first = wakeup_event(SOCIAL_GATE_TEST_TEXT, 5151)
        initial = await receive_social_event_log(websocket, log_file, first)
        assert [item["reason"] for item in social_gate_records(initial)] == ["accepted"]
        raw_duplicate = await receive_social_event_log(websocket, log_file, first)
        assert [item["status"] for item in social_records(raw_duplicate)] == ["duplicate"]
        assert not social_gate_records(raw_duplicate)

        filler = await receive_social_event_log(websocket, log_file, wakeup_event("闲聊测试。", 5152))
        assert [item["messages"] for item in group_context_records(filler)] == ["1"]
        replay = await receive_social_event_log(websocket, log_file, first)
        assert [item["status"] for item in social_records(replay)] == ["accepted"]
        assert [item["event"] for item in group_context_records(replay)] == ["appended"]
        [duplicate] = social_gate_records(replay)
        assert (duplicate["reason"], duplicate["group_used"], duplicate["global_used"]) == ("duplicate", "1", "1")

        for message_id in (5153, 5154, 5155):
            log = await receive_social_event_log(websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, message_id))
            if message_id == 5153:
                [cooldown] = social_gate_records(log)
                assert (cooldown["reason"], cooldown["group_used"], cooldown["global_used"]) == ("cooldown", "1", "1")
                assert 0 < float(cooldown["cooldown_remaining"]) <= 30
            else:
                assert not social_gate_records(log)
        await assert_no_social_api(websocket)


async def test_social_gate_gives_d4_pending_turn_priority_for_owner_and_other_sender(tmp_path):
    log_file = tmp_path / "gate.log"
    settings = {
        **SOCIAL_GATE_TEST_SETTINGS, "SOCIAL_BUFFER_MAX_MESSAGES": "2",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "3", "SOCIAL_BUFFER_MAX_WAIT_SECONDS": "4",
    }
    async with run_buffer_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        offset = len(log_file.read_text())
        anchor = wakeup_event("d51-pending-anchor", 5161, mention=BOT_ID)
        log = await receive_social_event_log(websocket, log_file, anchor)
        assert [item["status"] for item in pending_turn_records(log)] == ["created"]
        assert not social_gate_records(log)

        other = wakeup_event("谁能帮我核对其他内容？", 5162, user=USER_ID + 1)
        log = await receive_social_event_log(websocket, log_file, other)
        assert [item["event"] for item in group_context_records(log)] == ["appended"]
        [rejected] = social_gate_records(log)
        assert (rejected["status"], rejected["reason"], rejected["group_used"]) == ("rejected", "pending_task", "0")

        await receive_social_event_log(websocket, log_file, wakeup_event("谁能帮我核对批次内容？", 5163))
        reply, log = await receive_buffer_reply(websocket, log_file, anchor, offset)
        assert reply == "批次请求完成。"
        assert [item["messages"] for item in pending_turn_records(log) if item["status"] == "dispatched"] == ["2"]
        assert log.count("agent_model ") == 1
        assert [item["reason"] for item in social_gate_records(log)] == ["pending_task"]
        after_reply = await receive_social_event_log(websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5164))
        assert [item["reason"] for item in social_gate_records(after_reply)] == ["accepted"]
        assert not pending_turn_records(after_reply) and "agent_model " not in after_reply
        await assert_no_social_api(websocket)


async def test_social_gate_rejects_candidates_while_explicit_agent_request_has_group_slot(tmp_path):
    log_file = tmp_path / "gate.log"
    async with run_social_gate_server(log_file) as url, social_websocket(url) as websocket:
        active = agent_task_event("hold", 5171, SOCIAL_GROUP)
        offset = len(log_file.read_text())
        await websocket.send(json.dumps(active))
        await wait_for_test_log(log_file, "mock_turn_waiting", offset=offset)

        during = await receive_social_event_log(
            websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5172, user=USER_ID + 1),
        )
        assert [item["event"] for item in group_context_records(during)] == ["created"]
        [busy] = social_gate_records(during)
        assert (busy["status"], busy["reason"], busy["global_used"]) == ("rejected", "agent_busy", "0")
        assert "agent_model " not in during and "agent_tool " not in during
        await assert_no_social_api(websocket)

        result, released = await release_wakeup_test_turn(websocket, log_file, active, release_id=5173)
        assert result == "第一轮完成" and "agent_slot " in released
        after = await receive_social_event_log(websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5174))
        assert [item["reason"] for item in social_gate_records(after)] == ["accepted"]
        await assert_no_social_api(websocket)


SHADOW_TEST_SETTINGS = {
    "SOCIAL_DECISION_MODE": "shadow",
    "SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
}


def social_decision_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines() if line.startswith("social_decision ")
    ]


@pytest.mark.parametrize(("settings", "startup"), [
    ({}, "disabled"),
    ({"SOCIAL_DECISION_MODE": "unknown"}, "configuration_error"),
    ({
        "SOCIAL_DECISION_MODE": "shadow", "SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST": "",
        "SOCIAL_WAKEUP_ENABLED": "true", "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
    }, "empty_transfer_allowlist"),
    (SHADOW_TEST_SETTINGS | {"SOCIAL_GATE_ENABLED": "false"}, "gate_inactive"),
    (SHADOW_TEST_SETTINGS | {"_fixture_agent_enabled": "false"}, "model_inactive"),
])
async def test_shadow_requires_its_own_opt_in_and_valid_dependencies(tmp_path, settings, startup):
    log_file = tmp_path / "shadow.log"
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as websocket:
        assert f"social_decision_startup status={startup}" in log_file.read_text()
        log = await receive_social_event_log(websocket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5201))
        assert not social_decision_records(log) and "mock_shadow_request" not in log
        await assert_no_social_api(websocket)


@pytest.mark.parametrize(("text", "status", "action"), [
    (SOCIAL_GATE_TEST_TEXT, "decided", "respond"),
    ("谁能帮我核对已经回答过的问题？", "decided", "silent"),
    ("谁能帮我核对非法输出？", "invalid_output", "none"),
])
async def test_shadow_decision_isolated_from_qq_tools_and_history(tmp_path, text, status, action):
    log_file = tmp_path / "shadow.log"
    sender = 6677889900541
    async with run_social_gate_server(log_file, settings=SHADOW_TEST_SETTINGS) as url, social_websocket(url) as ws:
        assert "wakeup_startup status=disabled" in log_file.read_text()
        assert await exchange_agent_turn(ws, log_file, "remember d52-own-memory", 5211, SOCIAL_GROUP, sender) == "已记住。"
        ordinary = await receive_social_event_log(ws, log_file, wakeup_event("今天去散步", 5212))
        assert not social_decision_records(ordinary) and "mock_shadow_request" not in ordinary
        event = wakeup_event(text, 5213, user=sender)
        offset = len(log_file.read_text())
        await receive_social_event_log(ws, log_file, event)
        await wait_for_test_log(log_file, f"social_decision status={status}", offset=offset)
        log = log_file.read_text()[offset:]
        [decision] = social_decision_records(log)
        [candidate] = social_gate_records(log)
        assert (decision["status"], decision["action"], decision["model_calls"]) == (status, action, "1")
        assert (decision["chat_ref"], decision["revision"]) == (candidate["chat_ref"], candidate["revision"])
        assert decision["context_messages"] == "2"
        assert all(marker not in log for marker in (
            text, str(sender), str(SOCIAL_GROUP), "d52-own-memory", "d52-private-reasoning", "test-key",
            "agent_model ", "agent_slot ", "agent_history ", "agent_tool ", "agent_delivery ", "bot_message ",
        ))
        repeated = await receive_social_event_log(ws, log_file, event)
        assert not social_decision_records(repeated) and "mock_shadow_request" not in repeated
        await assert_no_social_api(ws)
        offset = len(log_file.read_text())
        assert await exchange_agent_turn(ws, log_file, "recall", 5214, SOCIAL_GROUP, sender) == "d52-own-memory"
        assert "history_turns=1" in log_file.read_text()[offset:]


async def test_shadow_denies_group_with_only_local_authorization(tmp_path):
    log_file = tmp_path / "shadow.log"
    settings = SHADOW_TEST_SETTINGS | {"SOCIAL_GATE_GROUP_ALLOWLIST": f"{SOCIAL_GROUP},{SECOND_SOCIAL_GROUP}"}
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        log = await receive_social_event_log(ws, log_file, wakeup_event(
            SOCIAL_GATE_TEST_TEXT, 5221, group=SECOND_SOCIAL_GROUP,
        ))
        assert [row["status"] for row in social_gate_records(log)] == ["accepted"]
        [row] = social_decision_records(log)
        assert (row["status"], row["model_calls"]) == ("unauthorized", "0")
        await assert_no_social_api(ws)


@pytest.mark.parametrize("explicit", ["fixed", "agent", "mention"])
async def test_shadow_is_superseded_by_explicit_group_activity(tmp_path, explicit):
    log_file = tmp_path / "shadow.log"
    async with run_social_gate_server(log_file, settings=SHADOW_TEST_SETTINGS) as url, social_websocket(url) as ws:
        offset = len(log_file.read_text())
        await receive_social_event_log(ws, log_file, wakeup_event("谁能帮我核对挂起请求？", 5231))
        await wait_for_test_log(log_file, "mock_shadow_request", offset=offset)
        if explicit == "fixed":
            assert await exchange_onebot(ws, wakeup_event("/hello", 5232))
        elif explicit == "agent":
            assert await exchange_agent_turn(ws, log_file, "remember d52-explicit-priority", 5232, SOCIAL_GROUP, USER_ID) == "已记住。"
        else:
            await receive_social_event_log(ws, log_file, wakeup_event("明确 @", 5232, mention=BOT_ID))
        await wait_for_test_log(log_file, "social_decision status=superseded", offset=offset)
        [row] = social_decision_records(log_file.read_text()[offset:])
        assert (row["status"], row["model_calls"], row["valid"]) == ("superseded", "1", "False")
        await assert_no_social_api(ws)


async def test_shadow_shutdown_cancels_inflight_request_and_closes_client(tmp_path):
    log_file = tmp_path / "shadow.log"
    async with run_social_gate_server(log_file, settings=SHADOW_TEST_SETTINGS) as url, social_websocket(url) as ws:
        await receive_social_event_log(ws, log_file, wakeup_event("谁能帮我核对挂起请求？", 5241))
        await wait_for_test_log(log_file, "mock_shadow_request")
    log = log_file.read_text()
    assert "mock_shadow_closed" in log
    [row] = social_decision_records(log)
    assert (row["status"], row["model_calls"]) == ("cancelled", "1")


async def test_shadow_does_not_consume_any_of_three_agent_slots(tmp_path):
    log_file = tmp_path / "shadow.log"
    async with run_social_gate_server(log_file, settings=SHADOW_TEST_SETTINGS) as url, social_websocket(url) as ws:
        await receive_social_event_log(ws, log_file, wakeup_event("谁能帮我核对挂起请求？", 5251))
        await wait_for_test_log(log_file, "mock_shadow_request")
        for index, group in enumerate((SECOND_SOCIAL_GROUP, 22003, 22004), start=1):
            await ws.send(json.dumps(agent_task_event("hold", 5251 + index, group)))
        async with asyncio.timeout(3):
            while log_file.read_text().count("mock_turn_waiting") < 3:
                await asyncio.sleep(0.01)
        assert not social_decision_records(log_file.read_text())
        assert "正忙" in await exchange_onebot(ws, agent_task_event("hold", 5255, 22005))


ACTIVE_TEST_SETTINGS = SHADOW_TEST_SETTINGS | {
    "SOCIAL_DECISION_MODE": "active",
    "SOCIAL_ACTIVE_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
    "SOCIAL_ACTIVE_SETTLE_SECONDS": "0",
}
ACTIVE_TEST_REPLY = "谁能帮我补充检查这一步？先核对灯的电源指示。"


def social_action_records(log):
    return [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in log.splitlines() if line.startswith("social_action ")
    ]


async def receive_active_onebot_reply(websocket, group=SOCIAL_GROUP):
    request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=3))
    assert request["action"] == "send_group_msg"
    assert request["params"]["group_id"] == group
    assert "user_id" not in request["params"]
    assert request["params"]["message"] == [{"type": "text", "data": {"text": ACTIVE_TEST_REPLY}}]
    return request


@pytest.mark.parametrize(("changes", "startup"), [
    ({"SOCIAL_ACTIVE_GROUP_ALLOWLIST": ""}, "empty_active_allowlist"),
    ({"SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST": ""}, "empty_transfer_allowlist"),
    ({"SOCIAL_ACTIVE_SETTLE_SECONDS": "invalid-private-setting"}, "configuration_error"),
])
async def test_active_requires_separate_permission_and_valid_settings(tmp_path, changes, startup):
    log_file = tmp_path / "active.log"
    settings = ACTIVE_TEST_SETTINGS | {
        "SOCIAL_WAKEUP_ENABLED": "true", "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
    } | changes
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        initial = log_file.read_text()
        assert f"social_decision_startup status={startup}" in initial
        assert "invalid-private-setting" not in initial
        log = await receive_social_event_log(ws, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5301))
        assert [row["reason"] for row in social_gate_records(log)] == ["accepted"]
        assert not social_decision_records(log) and not social_action_records(log)
        await assert_no_social_api(ws)


async def test_active_group_with_only_decision_authorization_never_calls_model(tmp_path):
    log_file = tmp_path / "active.log"
    both_groups = f"{SOCIAL_GROUP},{SECOND_SOCIAL_GROUP}"
    settings = ACTIVE_TEST_SETTINGS | {
        "SOCIAL_GATE_GROUP_ALLOWLIST": both_groups, "SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST": both_groups,
    }
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        log = await receive_social_event_log(ws, log_file, wakeup_event(
            SOCIAL_GATE_TEST_TEXT, 5311, group=SECOND_SOCIAL_GROUP,
        ))
        assert [row["reason"] for row in social_gate_records(log)] == ["accepted"]
        [decision] = social_decision_records(log)
        [action] = social_action_records(log)
        assert (decision["status"], decision["model_calls"], action["status"], action["reply_calls"]) == (
            "unauthorized", "0", "unauthorized", "0",
        )
        await assert_no_social_api(ws)


@pytest.mark.parametrize(("trigger", "action_status", "reply_calls"), [
    ("已经回答过", "silent", "0"),
    ("生成放弃", "silent", "1"),
    ("生成带工具", "invalid_output", "1"),
    ("生成非法JSON", "invalid_output", "1"),
    ("生成额外字段", "invalid_output", "1"),
    ("生成CQ", "invalid_output", "1"),
])
async def test_active_only_sends_valid_nonempty_reply(tmp_path, trigger, action_status, reply_calls):
    log_file = tmp_path / "active.log"
    async with run_social_gate_server(log_file, settings=ACTIVE_TEST_SETTINGS) as url, social_websocket(url) as ws:
        text = f"谁能帮我核对{trigger}的案例？"
        offset = len(log_file.read_text())
        await receive_social_event_log(ws, log_file, wakeup_event(text, 5321))
        await wait_for_test_log(log_file, f"social_action status={action_status}", offset=offset)
        await assert_no_social_api(ws)
        log = log_file.read_text()[offset:]
        [decision] = social_decision_records(log)
        [action] = social_action_records(log)
        assert decision["model_calls"] == "1" and action["reply_calls"] == reply_calls
        assert action["attempted"] == "False" and action["global_used"] == "0"
        assert log.count("mock_active_reply_request") == int(reply_calls)
        assert text not in log and "d53-private-reasoning" not in log and "fixture-private-media" not in log


async def test_active_acknowledged_text_isolated_from_agent_history_references_and_self_events(tmp_path):
    log_file = tmp_path / "active.log"
    sender = 6677889900611
    settings = ACTIVE_TEST_SETTINGS | {
        "SOCIAL_WAKEUP_ENABLED": "true", "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
    }
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        assert await exchange_agent_turn(ws, log_file, "remember d53-own-memory", 5331, SOCIAL_GROUP, sender) == "已记住。"
        event = wakeup_event(SOCIAL_GATE_TEST_TEXT, 5332, user=sender)
        offset = len(log_file.read_text())
        await receive_social_event_log(ws, log_file, event)
        request = await receive_active_onebot_reply(ws)
        assert not social_action_records(log_file.read_text()[offset:])
        await acknowledge_onebot(ws, request, message_id=85332)
        await wait_for_test_log(log_file, "social_action status=delivery_ok", offset=offset)
        log = log_file.read_text()[offset:]
        [decision] = social_decision_records(log)
        [action] = social_action_records(log)
        assert action["revision"] == decision["revision"]
        assert action["decision_id"] == decision["decision_id"]
        assert action["chat_ref"] == decision["chat_ref"] and re.fullmatch(r"[a-f0-9]{16}", action["chat_ref"])
        assert re.fullmatch(r"[a-f0-9]{32}", action["social_action_id"])
        assert (action["attempted"], action["group_used"], action["global_used"], action["reply_calls"]) == (
            "True", "1", "1", "1",
        )
        assert (action["reply_chars"], action["prompt_tokens"], action["completion_tokens"]) == (
            str(len(ACTIVE_TEST_REPLY)), "31", "23",
        )
        assert all(marker not in log for marker in (
            SOCIAL_GATE_TEST_TEXT, ACTIVE_TEST_REPLY, str(sender), str(SOCIAL_GROUP), "d53-own-memory", "test-key",
            "d53-private-reasoning", "agent_model ", "agent_tool ", "agent_history ", "bot_message ",
        ))

        for ordinary in (event, wakeup_event(ACTIVE_TEST_REPLY, 85332, user=BOT_ID), wakeup_event(
            "单独引用", 5333, user=sender, reply_to=85332,
        )):
            skipped = await receive_social_event_log(ws, log_file, ordinary)
            assert not social_decision_records(skipped) and not social_action_records(skipped)
        await assert_no_social_api(ws)

        offset = len(log_file.read_text())
        assert await exchange_agent_turn(ws, log_file, "recall", 5334, SOCIAL_GROUP, sender) == "d53-own-memory"
        assert "history_turns=1" in log_file.read_text()[offset:]
        quote = wakeup_event("d3-quote-untrusted-active", 5335, user=sender + 1, reply_to=85332, mention=BOT_ID)
        reply, _ = await wakeup_turn(ws, log_file, quote, message_id=85335)
        assert reply == "自然请求完成。"


async def test_active_same_message_id_and_group_isolated_across_bot_accounts(tmp_path):
    log_file = tmp_path / "active.log"
    async with run_social_gate_server(log_file, settings=ACTIVE_TEST_SETTINGS) as url:
        other_bot = BOT_ID + 100
        async with social_websocket(url) as first, social_websocket(url, other_bot) as second:
            for bot, own_socket, other_socket in ((BOT_ID, first, second), (other_bot, second, first)):
                offset = len(log_file.read_text())
                await receive_social_event_log(own_socket, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5391, bot=bot))
                request = await receive_active_onebot_reply(own_socket)
                await acknowledge_onebot(own_socket, request, message_id=85391)
                await wait_for_test_log(log_file, "social_action status=delivery_ok", offset=offset)
                await assert_no_social_api(other_socket)
    actions = social_action_records(log_file.read_text())
    assert [(row["group_used"], row["global_used"]) for row in actions] == [("1", "1"), ("1", "2")]
    assert len({row["chat_ref"] for row in actions}) == 2


@pytest.mark.parametrize(("status", "message_id", "outcome"), [
    ("failed", None, "delivery_failed"), ("ok", None, "delivery_uncertain"),
])
async def test_active_send_failures_keep_attempt_budget_without_retry(tmp_path, status, message_id, outcome):
    log_file = tmp_path / "active.log"
    settings = ACTIVE_TEST_SETTINGS | {"SOCIAL_GATE_COOLDOWN_SECONDS": "0.01"}
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        offset = len(log_file.read_text())
        await receive_social_event_log(ws, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5341))
        request = await receive_active_onebot_reply(ws)
        await acknowledge_onebot(ws, request, status=status, message_id=message_id)
        await wait_for_test_log(log_file, f"social_action status={outcome}", offset=offset)
        await assert_no_social_api(ws)
        [attempt] = social_action_records(log_file.read_text()[offset:])
        assert attempt["attempted"] == "True" and attempt["global_used"] == "1"

        offset = len(log_file.read_text())
        await receive_social_event_log(ws, log_file, wakeup_event("谁能帮我再核对电源开关？", 5342))
        await wait_for_test_log(log_file, "social_action status=cooldown", offset=offset)
        [blocked] = social_action_records(log_file.read_text()[offset:])
        assert (blocked["attempted"], blocked["reply_calls"], blocked["global_used"]) == ("False", "0", "1")
        await assert_no_social_api(ws)


async def test_active_observes_new_background_before_deciding(tmp_path):
    log_file = tmp_path / "active.log"
    settings = ACTIVE_TEST_SETTINGS | {"SOCIAL_ACTIVE_SETTLE_SECONDS": "0.5"}
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        first = await receive_social_event_log(ws, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5351))
        assert "mock_shadow_request" not in first and "mock_active_reply_request" not in first
        await receive_social_event_log(ws, log_file, wakeup_event("现成的答案 d53-settle-answer", 5352, user=USER_ID + 1))
        await wait_for_test_log(log_file, "social_action status=silent")
        log = log_file.read_text()
        [decision] = social_decision_records(log)
        [action] = social_action_records(log)
        assert (decision["action"], decision["reason"], decision["context_messages"], action["reply_calls"]) == (
            "silent", "already_answered", "2", "0",
        )
        await assert_no_social_api(ws)


@pytest.mark.parametrize("interruption", ["explicit", "stale", "buffered"])
async def test_active_cancels_unsent_candidate_on_group_activity(tmp_path, interruption):
    log_file = tmp_path / "active.log"
    options = {
        "explicit": {"SOCIAL_ACTIVE_SETTLE_SECONDS": "1.5"},
        "stale": {},
        "buffered": {
            "SOCIAL_WAKEUP_ENABLED": "true", "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": str(SOCIAL_GROUP),
            "SOCIAL_BUFFER_ENABLED": "true", "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "1.2",
        },
    }
    settings = ACTIVE_TEST_SETTINGS | options[interruption]
    async with run_social_gate_server(log_file, settings=settings) as url, social_websocket(url) as ws:
        event = wakeup_event("谁能帮我核对生成挂起的请求？", 5361)
        await receive_social_event_log(ws, log_file, event)
        if interruption != "explicit":
            await wait_for_test_log(log_file, "mock_active_reply_request")
        if interruption == "explicit":
            assert await exchange_agent_turn(ws, log_file, "remember d53-priority", 5362, SOCIAL_GROUP, USER_ID) == "已记住。"
        elif interruption == "stale":
            await receive_social_event_log(ws, log_file, wakeup_event("群成员补充了答案", 5362, user=USER_ID + 1))
        else:
            anchor = wakeup_event("d4-after-failure", 5362, mention=BOT_ID)
            offset = len(log_file.read_text())
            await receive_social_event_log(ws, log_file, anchor)
            await wait_for_test_log(log_file, "social_action status=blocked_by_explicit_task")
            reply, _ = await receive_buffer_reply(ws, log_file, anchor, offset)
            assert reply == "批次请求完成。"
        status = "stale_context" if interruption == "stale" else "blocked_by_explicit_task"
        await wait_for_test_log(log_file, f"social_action status={status}")
        [action] = social_action_records(log_file.read_text())
        assert (action["attempted"], action["global_used"]) == ("False", "0")
        assert action["reply_calls"] == ("0" if interruption == "explicit" else "1")
        await assert_no_social_api(ws)


async def test_active_delivery_already_sent_cannot_be_retracted_by_explicit_task(tmp_path):
    log_file = tmp_path / "active.log"
    async with run_social_gate_server(log_file, settings=ACTIVE_TEST_SETTINGS) as url, social_websocket(url) as ws:
        await receive_social_event_log(ws, log_file, wakeup_event(SOCIAL_GATE_TEST_TEXT, 5371))
        active_request = await receive_active_onebot_reply(ws)
        explicit = agent_task_event("remember d53-delivery-boundary", 5372, SOCIAL_GROUP)
        await ws.send(json.dumps(explicit))
        explicit_request, reply = await receive_onebot_reply(ws, explicit)
        assert reply == "已记住。"
        await acknowledge_onebot(ws, explicit_request, message_id=85372)
        await acknowledge_onebot(ws, active_request, message_id=85371)
        await wait_for_test_log(log_file, "social_action status=delivery_ok")
        [action] = social_action_records(log_file.read_text())
        assert action["attempted"] == "True" and action["global_used"] == "1"
        await assert_no_social_api(ws)


async def test_active_generation_uses_no_agent_slot_and_shutdown_closes_both_clients(tmp_path):
    log_file = tmp_path / "active.log"
    async with run_social_gate_server(log_file, settings=ACTIVE_TEST_SETTINGS) as url, social_websocket(url) as ws:
        await receive_social_event_log(ws, log_file, wakeup_event("谁能帮我核对生成挂起的请求？", 5381))
        await wait_for_test_log(log_file, "mock_active_reply_request")
        for index, group in enumerate((SECOND_SOCIAL_GROUP, 22003, 22004), start=1):
            await ws.send(json.dumps(agent_task_event("hold", 5381 + index, group)))
        async with asyncio.timeout(3):
            while log_file.read_text().count("mock_turn_waiting") < 3:
                await asyncio.sleep(0.01)
        assert not social_action_records(log_file.read_text())
        assert "正忙" in await exchange_onebot(ws, agent_task_event("hold", 5385, 22005))
    log = log_file.read_text()
    assert "mock_shadow_closed" in log and "mock_active_reply_closed" in log
    [action] = social_action_records(log)
    assert (action["status"], action["reply_calls"], action["attempted"]) == ("cancelled_before_send", "1", "False")


@pytest.mark.parametrize("wire_format", ["segments", "string"])
async def test_qq_at_diagnostics_trace_native_routing_without_logging_payload(tmp_path, wire_format):
    log_file = tmp_path / "at-diagnostic.log"
    sender = 6677889900537
    async with run_group_context_server(log_file, settings={
        "SOCIAL_CONTEXT_ENABLED": "true", "_fixture_at_diagnostics": "1",
    }) as url, social_websocket(url) as ws:
        event = wakeup_event("/hello", 5281, user=sender, mention=BOT_ID)
        if wire_format == "string":
            event["message"] = f"[CQ:at,qq={BOT_ID}] /hello"
        event["raw_message"] = "private-at-diagnostic-marker"
        offset = len(log_file.read_text())
        assert "你好" in await exchange_onebot(ws, event)
        log = await wait_for_social_events(log_file, offset, 5281)
        rows = [
            dict(field.split("=", 1) for field in line.split()[1:])
            for line in log.splitlines() if line.startswith("qq_at_diagnostic ")
        ]
        inbound, routed, matcher = rows
        assert re.fullmatch(r"[0-9a-f]{16}", inbound["ref"])
        assert inbound["ref"] == routed["ref"] == matcher["ref"]
        assert inbound["stage"] == "inbound" and inbound["wire"] == wire_format
        assert inbound["original"] == inbound["routed"] == "at:self:str,text"
        assert inbound["to_me"] == "False"
        assert routed["stage"] == "routed" and routed["wire"] == wire_format
        assert routed["original"] == "at:self:str,text" and routed["routed"] == "text"
        assert routed["to_me"] == routed["structured_self_at"] == "True"
        assert matcher["stage"] == "matcher" and matcher["route"] == "hello"
        assert not any(value in log for value in (str(sender), str(SOCIAL_GROUP), event["raw_message"], "/hello"))

        outside = wakeup_event("/hello", 5282, group=SOCIAL_GROUP + 100, user=sender, mention=BOT_ID)
        offset = len(log_file.read_text())
        assert "你好" in await exchange_onebot(ws, outside)
        assert "qq_at_diagnostic" not in await wait_for_social_events(log_file, offset, 5282)


async def test_qq_at_diagnostics_distinguish_nickname_to_me_and_real_mention(tmp_path):
    log_file = tmp_path / "at-diagnostic.log"
    async with run_group_context_server(log_file, settings={
        "SOCIAL_CONTEXT_ENABLED": "true", "_fixture_at_diagnostics": "1",
    }) as url, social_websocket(url) as ws:
        event = wakeup_event("测试助手 /agent private-body-marker", 5283)
        log = await receive_social_event_log(ws, log_file, event)
        assert "stage=routed wire=segments original=text routed=text to_me=True structured_self_at=False" in log
        assert "stage=matcher route=agent" in log
        assert "agent_model " not in log and "private-body-marker" not in log
        await assert_no_social_api(ws)


async def test_llbot_split_text_wakes_only_the_account_named_by_structured_mention(tmp_path):
    log_file = tmp_path / "llbot-mention.log"
    async with run_wakeup_server(log_file, settings={"_fixture_at_diagnostics": "1"}) as url:
        async with social_websocket(url) as ws:
            event = wakeup_event("请算 2 加 3", 5284, mention=USER_ID + 1)
            event["message"].insert(1, {"type": "text", "data": {"text": " "}})
            log = await receive_social_event_log(ws, log_file, event)
            assert "stage=inbound wire=segments original=at:other:str,text,text" in log
            assert [row["reason"] for row in wakeup_records(log)] == ["no_trigger"]
            assert "agent_model " not in log
            await assert_no_social_api(ws)

            event["message_id"] = 5285
            event["message"][0]["data"]["qq"] = str(BOT_ID)
            reply, log = await wakeup_turn(ws, log_file, event, message_id=85285)
            assert "stage=inbound wire=segments original=at:self:str,text,text" in log
            assert [row["reason"] for row in wakeup_records(log)] == ["dispatched"]
            assert "status=committed" in log and reply == "自然请求完成。"
