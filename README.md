# xiaore-chatbot

个人 QQ 聊天机器人。当前工作区实现了五条基础指令、Stage A 的五条娱乐指令和 Stage B 的单局猜拳，项目版本为 `0.0.1`。用户确认 Stage A 的五条娱乐指令在真实 QQ 上体验正常。猜拳已通过本地 OneBot V11 私聊和群聊自动化测试，真实 QQ 收发待人工验收。

## 技术架构

```text
真实 QQ ⇄ LLBot ───────────┐
                          ├─ 反向 WebSocket ⇄ OneBot V11 Adapter
OneBot 11 模拟客户端 ──────┘                          ⇅
                                           NoneBot2 Matcher / Handler
                                                      ⇅
                                            基础、娱乐及猜拳插件
```

NoneBot2 使用 FastAPI 驱动和 Uvicorn 监听。模拟客户端发送私聊事件，收到 `send_msg` 请求后显示回复，并返回带相同 `echo` 的 API 回执。

## 安装和启动

需要 Python 3.12 或以上、uv 和 nb-cli。项目开发环境为 Arch Linux、Python 3.12.16 和 nb-cli 1.7.4。`/luck` 通过 Python 的 `zoneinfo` 读取系统提供的 `Asia/Shanghai` 时区数据。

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
uv run --locked nb run
```

按示例配置启动后，反向 WebSocket 地址为 `ws://127.0.0.1:8090/onebot/v11/ws`。已有服务运行时，可按测试计划启动使用临时环回端口的独立实例。模拟客户端连接未启用 Access Token 的测试实例。LLBot 审核用 Auth Token、OneBot Access Token 和 QQ 登录资料均应保存在本地。[本地人工验收](docs/TEST_PLAN.md#stage-a-本地人工验收)

## 基础指令

| 指令 | 用途 |
| --- | --- |
| `/hello` | 返回固定问候 |
| `/help` | 显示当前支持的十一条指令 |
| `/time` | 显示服务器本机时间，格式为 `当前时间：YYYY-MM-DD HH:MM:SS` |
| `/echo 内容` | 复读纯文本。缺少内容时显示用法 |
| `/status` | 显示运行状态、本机时间和启动以来的整秒数 |

## 娱乐指令

娱乐指令和猜拳均可在私聊和群聊使用。

| 指令 | 用途 |
| --- | --- |
| `/luck` | 查看今日人品、称号、评价和宜忌。同一用户在上海时区同一天的结果一致。 |
| `/dice`、`/dice 2d6` | 默认掷一颗六面骰。参数可指定 1～10 颗、每颗 2～100 面，回复各颗点数和总和。 |
| `/coin` | 等概率抛出正面或反面。 |
| `/choose 火锅 烧烤 外卖` | 从 2～20 个不同选项中随机选择，每项最多 50 个字符。支持空白和竖线两种分隔方式，使用竖线时选项可以含空格。 |
| `/moyu` | 随机返回一条本地趣味语录。 |
| `/猜拳`、`/猜拳 石头` | 单局石头剪刀布。直接发送 `/猜拳` 查看规则，也可以指定 `石头`、`剪刀` 或 `布`，回复会显示双方手势和结果。 |

## 模拟客户端

在另一个终端发送单条命令。省略命令时默认发送 `/hello`。

```sh
uv run --locked python tests/mock_onebot.py
uv run --locked python tests/mock_onebot.py "/hello"
uv run --locked python tests/mock_onebot.py "/help"
uv run --locked python tests/mock_onebot.py "/time"
uv run --locked python tests/mock_onebot.py "/echo 你好世界"
uv run --locked python tests/mock_onebot.py "/status"
```

交互模式在一条连接中连续发送消息。输入 `/exit`、发送 EOF（Ctrl+D）或按 Ctrl+C 可退出。

```sh
uv run --locked python tests/mock_onebot.py --interactive
```

`--timeout` 默认 10 秒，用于连接、等待回复和关闭握手。单次命令等待回复超时时，以非零退出码结束。交互模式超时时显示“机器人未回复，可能没有匹配到指令”，然后在原连接上等待下一次输入。迟到的回复仍会收到 API 回执。连接异常和 OneBot API 调用失败各有独立提示。

可用较短的超时验收交互模式。输入 `nihao`，等到无回复提示后再输入 `/hello`，确认同一会话返回问候，最后输入 `/exit`。

```sh
uv run --locked python tests/mock_onebot.py --interactive --timeout 1
```

## 自动化测试

```sh
uv run --locked pytest -v
```

pytest 覆盖基础指令、模拟客户端、游戏 Stage A 和 Stage B 的业务规则及协议收发，以及 Agent Stage A 的模型客户端和 ReAct 核心。机器人集成测试自行启动和清理 NoneBot2 服务，使用系统分配的临时环回端口。Agent 专项测试使用模型替身和内存传输。

## Agent Stage A 配置与验收

当前开发独立的 ReAct Agent，游戏 Stage C～F 暂停。Agent Stage A 提供可注入客户端、工具注册与执行、预算限制和结构化结果。可在 Python 中用内置加法工具验证闭环。模型配置来自环境变量或项目根目录的 `.env`，`AGENT_ENABLED` 默认关闭，机器人启动无需模型配置。[配置模板](.env.example) · [Agent 需求](docs/PRD_AGENT.md) · [Agent 技术设计](docs/DESIGN_AGENT.md)

先运行离线专项测试。

```sh
uv run --locked pytest -v tests/test_agent_*.py
```

### 接入 MiniMax-M3.1-Flash

使用 MiniMax 国内开放平台时，在项目根目录的 `.env` 中填写以下配置。如果正使用其他模型，请一起替换密钥、地址和模型名。国际平台签发的密钥对应 `https://api.minimax.io/v1`。[国内平台文档](https://platform.minimax.cn/docs/api-reference/text-openai-api) · [国际平台文档](https://platform.minimax.io/docs/api-reference/text-openai-api)

```dotenv
AGENT_ENABLED=true
AGENT_API_KEY=替换为你的MiniMax密钥
AGENT_BASE_URL=https://api.minimax.cn/v1
AGENT_MODEL=MiniMax-M3.1-Flash
```

运行下方命令可联调真实模型。它会发送一条固定的加法请求，打印运行状态、终止原因、调用次数及最终回复，并记录工具执行状态。工具调用及返回的 `reasoning_content` 会随工具结果传入下一轮请求，最终回复取自 `content`。也可以用相同命令验证其他支持 Function Calling 的模型。[真实模型验收记录](docs/TEST_PLAN.md#minimax-m31-flash-真实模型验收)

```sh
uv run --locked python - <<'PY'
import asyncio
import logging

from chatbot.agent.config import AgentConfig
from chatbot.agent.llm_client import OpenAICompatibleClient
from chatbot.agent.react import ReActEngine
from chatbot.agent.tool_registry import ToolRegistry
from chatbot.agent.tools import register_add_tool


async def main():
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("chatbot.agent.react").setLevel(logging.INFO)
    config = AgentConfig.from_env()
    if not config.enabled:
        raise SystemExit("请先启用 AGENT_ENABLED 并配置模型服务")
    registry = ToolRegistry()
    register_add_tool(registry)
    client = OpenAICompatibleClient(config)
    try:
        result = await ReActEngine(client, registry).run(
            [{
                "role": "user",
                "content": "先且只调用一次 add 工具，传入 a=123 和 b=456。"
                "等收到工具结果后，最终回复只输出工具结果中的 sum 整数，不加标点或格式。",
            }],
            allowed_tools={"add"},
        )
    finally:
        await client.aclose()
    print(
        f"status={result.status}, reason={result.reason}, "
        f"model_calls={result.model_calls}, tool_calls={result.tool_calls}"
    )
    if result.reply is not None:
        print(result.reply)


asyncio.run(main())
PY
```

若模型完成一次加法调用后给出正确的最终回复，应看到 `agent_tool` 对应的 `status=ok`，运行状态为 `completed`，`model_calls=2`、`tool_calls=1`，最终回复为 `579`。

## 真实 QQ 联调状态

- 用户已确认 LLBot Auth Token 人工审核通过，真实 QQ 登录成功。
- 据已有服务端联调记录，LLBot 已连上 NoneBot2 的反向 WebSocket，真实 QQ 私聊事件已到达，`/hello` 和 `/time` 完成了 Matcher、Handler 与 `send_msg` API 调用。
- 手机 QQ 是否实际显示这两条回复仍待用户确认。`/help`、`/echo` 和 `/status` 已纳入本地自动化测试，真实 QQ 私聊验收待记录。
- 用户反馈 `/luck`、`/dice`、`/coin`、`/choose`、`/moyu` 在真实 QQ 上的功能体验正常。
- `/猜拳` 的真实 QQ 私聊和群聊待人工验收。[猜拳验收步骤](docs/TEST_PLAN.md#stage-b-本地人工验收)

## 当前限制

模拟客户端只处理测试私聊的 `send_msg`，每轮输入使用独立的 `user_id` 来区分当前回复和迟到回复。猜拳以一条指令结算一局。固定身份、游戏会话、猜数字、成语接龙以及全版本集成验收属于 Stage C～F 的后续工作。

详细记录见 [版本需求](docs/PRD_v0.0.2.md)、[设计](docs/DESIGN.md)、[开发进度](docs/PROGRESS.md)和[测试计划](docs/TEST_PLAN.md)。
