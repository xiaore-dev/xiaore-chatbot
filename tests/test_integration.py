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

import pytest
import pytest_asyncio
from websockets.asyncio.server import serve

from mock_onebot import ReplyTimeout, connect_client


PROJECT_ROOT = Path(__file__).resolve().parents[1]
NO_REPLY_NOTICE = "机器人未回复，可能没有匹配到指令"
INPUT_PROMPT = "你> ".encode()
pytestmark = pytest.mark.asyncio(loop_scope="module")

# 在单独的进程初始化 NoneBot，隔离运行配置及框架的全局 Driver 和 Matcher。
SERVER_SCRIPT = """
import os
import sys

import nonebot
import uvicorn
from nonebot.adapters.onebot.v11 import Adapter

nonebot.init(
    driver="~fastapi", command_start={"/"}, command_sep={"."},
    onebot_access_token=None, log_level="WARNING",
)
project_root = sys.argv[1]
os.chdir(project_root)
sys.path.insert(0, project_root)
nonebot.get_driver().register_adapter(Adapter)
nonebot.load_from_toml("pyproject.toml")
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


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def server_url():
    with TemporaryDirectory(prefix="chatbot-nonebot-") as workdir:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", SERVER_SCRIPT, str(PROJECT_ROOT),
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
    assert len(command_lines) == 5
    entries = dict(line.split(" - ", 1) for line in command_lines)
    assert set(entries) == {"/hello", "/help", "/time", "/echo <内容>", "/status"}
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
