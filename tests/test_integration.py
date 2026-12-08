import asyncio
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
RPS_INSTRUCTIONS = (
    "✊ 石头剪刀布\n\n"
    "选一种手势和我比一局。石头胜剪刀，剪刀胜布，布胜石头，相同则平局。\n"
    "出拳方式：/猜拳 石头、/猜拳 剪刀、/猜拳 布"
)
pytestmark = pytest.mark.asyncio(loop_scope="module")

# 在单独的进程初始化 NoneBot，隔离运行配置及框架的全局 Driver 和 Matcher。
SERVER_SCRIPT = """
import os
import sys

import nonebot
import uvicorn
from nonebot.log import logger
from nonebot.adapters.onebot.v11 import Adapter

mock_agent = len(sys.argv) > 2
os.environ["AGENT_ENABLED"] = "true" if mock_agent else "false"
if mock_agent:
    os.environ.update(AGENT_API_KEY="test-key", AGENT_BASE_URL="http://127.0.0.1:1/v1", AGENT_MODEL="mock")
nonebot.init(
    driver="~fastapi", command_start={"/"}, command_sep={"."},
    onebot_access_token=None, log_level="INFO" if mock_agent else "WARNING",
)
project_root = sys.argv[1]
os.chdir(project_root)
sys.path.insert(0, project_root)
nonebot.get_driver().register_adapter(Adapter)
nonebot.load_from_toml("pyproject.toml")
if mock_agent:
    import asyncio
    from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall

    class MockLLM:
        def __init__(self, config):
            self.resume = asyncio.Event()

        async def chat(self, messages, tools):
            import json
            task = messages[1]["content"]
            if task == "hold":
                logger.info("mock_turn_waiting")
                await self.resume.wait()
                return LLMResponse("第一轮完成", (), "stop", None)
            if task == "release":
                self.resume.set()
                return LLMResponse("独立会话完成", (), "stop", None)
            if task not in ("private-marker", "multi", "reject-send"):
                raise AssertionError("Unexpected task reached model")
            receipts = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            usage = TokenUsage(10, 5, 15)
            if not receipts:
                return LLMResponse(None, (ToolCall("a", "add", '{"a":123,"b":456}'),), "tool_calls", usage, "hidden-reasoning")
            total = receipts[-1]["result"]["sum"]
            if task == "multi" and len(receipts) == 1:
                return LLMResponse(None, (ToolCall("b", "add", json.dumps({"a": total, "b": 789})),), "tool_calls", usage)
            return LLMResponse(f"{total} [CQ:at,qq=123]", (), "stop", usage)

        async def aclose(self):
            pass

    sys.modules["plugins.agent"].OpenAICompatibleClient = MockLLM
    logger.add(sys.argv[2], level="INFO", format="{message}", diagnose=False)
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


def onebot_message_event(command, message_id, group_id, user_id=USER_ID):
    event = build_message_event(command, message_id, user_id)
    if group_id is not None:
        event.update(message_type="group", sub_type="normal", group_id=group_id)
    return event


async def exchange_onebot(websocket, event):
    await websocket.send(json.dumps(event, ensure_ascii=False))
    request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=3))
    assert request["action"] == "send_msg"
    params = request["params"]
    assert params["message_type"] == event["message_type"]
    assert params["user_id"] == event["user_id"]
    assert params.get("group_id") == event.get("group_id")
    segments = params["message"]
    assert segments and all(segment["type"] == "text" for segment in segments)

    await websocket.send(json.dumps({
        "status": "ok", "retcode": 0,
        "data": {"message_id": event["message_id"] + 100},
        "echo": request["echo"],
    }))
    return "".join(segment["data"]["text"] for segment in segments)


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
    reply = await exchange_onebot(agent_socket, onebot_message_event(f"/agent {task}", 1, group))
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
    mixed = onebot_message_event("/agent private-marker", 7, group)
    mixed["message"].append({"type": "face", "data": {"id": "14"}})
    assert "用法：/agent" in await exchange_onebot(agent_socket, mixed)
    assert "2000" in await exchange_onebot(agent_socket, onebot_message_event("/agent " + "长" * 2001, 8, group))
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
    hold = onebot_message_event("/agent hold", 1, group)
    await agent_socket.send(json.dumps(hold))
    async with asyncio.timeout(2):
        while "mock_turn_waiting" not in log_file.read_text():
            await asyncio.sleep(0.01)

    busy = onebot_message_event("/agent release", 2, group, user_id=USER_ID + 1)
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
