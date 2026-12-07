# Chatbot v0.0.1

个人 QQ 聊天机器人，提供五条基础私聊指令。使用 LLBot 接入真实 QQ，也可以使用本地模拟客户端独立验证 OneBot 11 消息链路。

## 技术架构

```text
真实 QQ ⇄ LLBot ───────────┐
                          ├─ 反向 WebSocket ⇄ OneBot V11 Adapter
OneBot 11 模拟客户端 ──────┘                          ⇅
                                           NoneBot2 Matcher / Handler
                                                      ⇅
                                              hello / basic 插件
```

NoneBot2 使用 FastAPI 驱动和 Uvicorn 监听。模拟客户端发送私聊事件，收到 `send_msg` 请求后显示回复，并返回带相同 `echo` 的 API 回执。

## 安装和启动

需要 Python 3.12 或以上、uv 和 nb-cli。本阶段在 Arch Linux、Python 3.12.16 和 nb-cli 1.7.4 上验证。

```sh
uv sync --locked
# 初次安装 nb-cli 时运行
uv tool install nb-cli==1.7.4
```

从项目根目录运行。已有 `.env` 可继续使用。首次配置时，创建 `.env` 并填入以下本地值。

```dotenv
DRIVER=~fastapi
HOST=127.0.0.1
PORT=8090
COMMAND_START=["/"]
COMMAND_SEP=["."]
LOG_LEVEL=INFO
```

```sh
uv run nb run
```

按示例配置启动后，反向 WebSocket 地址为 `ws://127.0.0.1:8090/onebot/v11/ws`。如果已有真实 QQ 服务在运行，可用 `env PORT=8091 uv run nb run` 启动独立测试实例，并让模拟客户端的 `--url` 指向对应端口。模拟客户端连接未启用 Access Token 的测试实例。LLBot 审核用 Auth Token、OneBot Access Token 和 QQ 登录资料均应保存在本地。

## 基础指令

| 指令 | 用途 |
| --- | --- |
| `/hello` | 返回固定问候 |
| `/help` | 显示当前支持的指令 |
| `/time` | 显示服务器本机时间，格式为 `当前时间：YYYY-MM-DD HH:MM:SS` |
| `/echo 内容` | 复读纯文本。缺少内容时显示用法 |
| `/status` | 显示运行状态、本机时间和启动以来的整秒数 |

## 模拟客户端

在另一个终端发送单条命令。省略命令时默认发送 `/hello`。

```sh
uv run python tests/mock_onebot.py
uv run python tests/mock_onebot.py "/hello"
uv run python tests/mock_onebot.py "/help"
uv run python tests/mock_onebot.py "/time"
uv run python tests/mock_onebot.py "/echo 你好世界"
uv run python tests/mock_onebot.py "/status"
```

交互模式在一条连接中连续发送消息。输入 `/exit`、发送 EOF（Ctrl+D）或按 Ctrl+C 可退出。

```sh
uv run python tests/mock_onebot.py --interactive
uv run python tests/mock_onebot.py --url ws://127.0.0.1:8091/onebot/v11/ws --timeout 5 "/hello"
```

`--timeout` 默认 10 秒，用于连接、等待回复和关闭握手。单次命令等待回复超时时，以非零退出码结束。交互模式超时时显示“机器人未回复，可能没有匹配到指令”，然后在原连接上等待下一次输入。迟到的回复仍会收到 API 回执。连接异常和 OneBot API 调用失败各有独立提示。

可用较短的超时验收交互模式。输入 `nihao`，等到无回复提示后再输入 `/hello`，确认同一会话返回问候，最后输入 `/exit`。

```sh
uv run python tests/mock_onebot.py --interactive --timeout 1
```

## 自动化测试

```sh
uv run --locked pytest -v
```

pytest 负责校验协议字段、错误处理和指令回复。集成测试自行启动和清理 NoneBot2 服务，由系统分配临时的环回端口，已有服务可继续运行。

## 真实 QQ 联调状态

- 用户已确认 LLBot Auth Token 人工审核通过，真实 QQ 登录成功。
- 据已有服务端联调记录，LLBot 已连上 NoneBot2 的反向 WebSocket，真实 QQ 私聊事件已到达，`/hello` 和 `/time` 完成了 Matcher、Handler 与 `send_msg` API 调用。
- 手机 QQ 是否实际显示这两条回复仍待用户确认。`/help`、`/echo` 和 `/status` 已纳入本地自动化测试，真实 QQ 私聊验收待记录。

## 当前限制

模拟客户端只处理测试私聊的 `send_msg`，每轮输入使用独立的 `user_id` 来区分当前回复和迟到回复。后续多轮对话版本需要支持固定用户身份。

详细记录见 [设计](docs/DESIGN.md)、[开发进度](docs/PROGRESS.md)和[测试计划](docs/TEST_PLAN.md)。
