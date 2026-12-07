import argparse
import asyncio
import json
import math
import os
import stat
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from itertools import count

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException


URL = "ws://127.0.0.1:8090/onebot/v11/ws"
BOT_ID = 10001
USER_ID = 10002


class ReplyTimeout(TimeoutError):
    pass


class ProtocolError(ValueError):
    pass


class ApiCallError(ValueError):
    def __init__(self, message: str, retcode: int = 1400):
        super().__init__(message)
        self.retcode = retcode


def build_message_event(content: str, message_id: int, user_id: int = USER_ID) -> dict:
    return {
        "time": int(time.time()),
        "self_id": BOT_ID,
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "message_id": message_id,
        "user_id": user_id,
        "message": [{"type": "text", "data": {"text": content}}],
        "raw_message": content,
        "font": 0,
        "sender": {"user_id": user_id, "nickname": "TestUser"},
    }


def message_to_text(message: str | list[dict]) -> str:
    if isinstance(message, str):
        return message
    if not isinstance(message, list):
        raise TypeError("OneBot 消息应为字符串或消息段列表")
    return "".join(
        segment["data"]["text"] if segment["type"] == "text" else f"[{segment['type']}]"
        for segment in message
    )


class OneBotClient:
    def __init__(self, websocket: ClientConnection, timeout: float):
        self.websocket = websocket
        self.timeout = timeout
        # 同一连接上的收发消息共享编号，避免事件和 API 回执分配重复 ID。
        self.message_ids = count(1)
        self._last_user_id = USER_ID - 1
        self._pending_replies: dict[int, asyncio.Future[str]] = {}

    async def __aenter__(self) -> "OneBotClient":
        self.receiver = asyncio.create_task(self._receive_api_calls())
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        self.receiver.cancel()
        await asyncio.gather(self.receiver, return_exceptions=True)

    def _parse_send_msg(self, request: dict) -> tuple[int, str]:
        if request["action"] != "send_msg":
            raise ApiCallError(f"不支持 {request['action']!r}", retcode=1404)
        try:
            params = request["params"]
            user_id = params["user_id"]
            if params["message_type"] != "private" or type(user_id) is not int:
                raise ApiCallError("send_msg 需要有效的私聊目标")
            if not USER_ID <= user_id <= self._last_user_id:
                raise ApiCallError("send_msg 目标不是本连接已发出事件的模拟用户")
            return user_id, message_to_text(params["message"])
        except (KeyError, TypeError) as error:
            raise ApiCallError("send_msg 参数格式无效") from error

    async def _send_api_result(self, echo: object, retcode: int, data: dict | None) -> None:
        await self.websocket.send(json.dumps({
            "status": "ok" if retcode == 0 else "failed",
            "retcode": retcode,
            "data": data,
            "echo": echo,
        }, ensure_ascii=False))

    async def _receive_api_calls(self) -> None:
        while True:
            frame = await self.websocket.recv()
            try:
                request = json.loads(frame)
                echo = request["echo"]
                if not isinstance(request["action"], str):
                    raise TypeError("OneBot action 应为字符串")
            except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ProtocolError("收到格式无效的 OneBot API 请求") from error

            try:
                user_id, text = self._parse_send_msg(request)
            except ApiCallError as error:
                await self._send_api_result(echo, error.retcode, None)
                raise

            # 旧事件的迟到回复也需要回执，只有仍在等待的会话轮次才显示文本。
            await self._send_api_result(echo, 0, {"message_id": next(self.message_ids)})
            reply = self._pending_replies.get(user_id)
            if reply is not None and not reply.done():
                reply.set_result(text)

    async def exchange(self, content: str) -> str:
        # send_msg 没有原事件 ID，使用该轮独立的模拟用户 ID 匹配收件人。
        self._last_user_id += 1
        user_id = self._last_user_id
        event = build_message_event(content, next(self.message_ids), user_id)
        reply = asyncio.get_running_loop().create_future()
        self._pending_replies[user_id] = reply
        try:
            await self.websocket.send(json.dumps(event, ensure_ascii=False))
            done, _ = await asyncio.wait(
                (reply, self.receiver), timeout=self.timeout, return_when=asyncio.FIRST_COMPLETED,
            )
            if reply in done:
                return reply.result()
            if self.receiver in done:
                self.receiver.result()
            raise ReplyTimeout(f"等待机器人回复超时（{self.timeout:g} 秒）")
        finally:
            del self._pending_replies[user_id]


async def command_loop(
    client: OneBotClient,
    readline: Callable[[], Awaitable[bytes]],
    encoding: str,
) -> None:
    while True:
        print("你> ", end="", flush=True)
        line = await readline()
        if not line:
            print()
            return
        command = line.decode(encoding).rstrip("\r\n")
        if command.strip() == "/exit":
            return
        if command.strip():
            try:
                reply = await client.exchange(command)
            except ReplyTimeout:
                print("[模拟测试] 机器人未回复，可能没有匹配到指令\n")
            else:
                print(f"Bot> {reply}\n")


async def interact(client: OneBotClient) -> None:
    loop = asyncio.get_running_loop()
    encoding = sys.stdin.encoding or "utf-8"
    stdin_fd = sys.stdin.fileno()
    was_blocking = os.get_blocking(stdin_fd)
    with os.fdopen(os.dup(stdin_fd), "rb") as stdin:
        transport = None
        try:
            mode = os.fstat(stdin.fileno()).st_mode
            if stat.S_ISREG(mode) or (stat.S_ISCHR(mode) and not stdin.isatty()):
                # 常规文件和 /dev/null 无法注册为 Linux 事件循环的读事件。
                async def readline() -> bytes:
                    return await asyncio.to_thread(stdin.readline)
            else:
                reader = asyncio.StreamReader()
                transport, _ = await loop.connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), stdin,
                )
                readline = reader.readline

            commands = asyncio.create_task(command_loop(client, readline, encoding))
            try:
                done, _ = await asyncio.wait(
                    (commands, client.receiver), return_when=asyncio.FIRST_COMPLETED,
                )
                if client.receiver in done:
                    client.receiver.result()
                commands.result()
            finally:
                commands.cancel()
                await asyncio.gather(commands, return_exceptions=True)
        finally:
            if transport is not None:
                transport.close()
            # dup 与原终端共享文件状态，退出时恢复事件循环改动的阻塞标志。
            os.set_blocking(stdin_fd, was_blocking)


def positive_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("超时时间必须是大于零的有限秒数") from error
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("超时时间必须是大于零的有限秒数")
    return seconds


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过反向 WebSocket 模拟 OneBot 11 私聊")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("command", nargs="?", default="/hello", help="要发送的消息，默认 /hello")
    mode.add_argument("--interactive", action="store_true", help="进入交互模式，输入 /exit 退出")
    parser.add_argument("--url", default=URL, help=f"WebSocket 地址，默认 {URL}")
    parser.add_argument(
        "--timeout", type=positive_timeout, default=10.0,
        help="连接和回复超时秒数，默认 10",
    )
    return parser.parse_args(argv)


@asynccontextmanager
async def connect_client(url: str, timeout: float) -> AsyncIterator[OneBotClient]:
    async with connect(
        url,
        additional_headers={"X-Self-ID": str(BOT_ID), "X-Client-Role": "Universal"},
        open_timeout=timeout,
        close_timeout=timeout,
    ) as websocket:
        async with OneBotClient(websocket, timeout) as client:
            yield client


async def run_client(args: argparse.Namespace) -> None:
    async with connect_client(args.url, args.timeout) as client:
        print("[模拟测试] OneBot 客户端连接成功", flush=True)
        if args.interactive:
            print()
            await interact(client)
        else:
            print(f"[模拟用户] {args.command}")
            print(f"Bot> {await client.exchange(args.command)}")
    print("[模拟测试] 连接已关闭")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        asyncio.run(run_client(args))
    except KeyboardInterrupt:
        print("\n[模拟测试] 已中断，客户端退出")
    except (ReplyTimeout, ProtocolError) as error:
        print(f"[模拟测试] {error}", file=sys.stderr)
        return 1
    except ApiCallError as error:
        print(f"[模拟测试] OneBot API 调用失败（{error}）", file=sys.stderr)
        return 1
    except ConnectionClosed as error:
        print(f"[模拟测试] WebSocket 连接已关闭（{error}）", file=sys.stderr)
        return 1
    except TimeoutError:
        print("[模拟测试] 连接 WebSocket 超时", file=sys.stderr)
        return 1
    except (OSError, WebSocketException) as error:
        print(f"[模拟测试] WebSocket 连接失败（{error}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
