# xiaore-chatbot

个人 QQ 聊天机器人，支持基础指令、娱乐指令、单局猜拳和 `/agent`。已发布的 v0.0.3 完成 Agent Stage C，真实 QQ 人工验收由用户实际操作确认 20/20 项通过。v0.0.4 的 D1 群消息感知、D2 群聊上下文和 D3 自然唤醒均默认关闭，真实 QQ 验收均待用户执行。[v0.0.3 版本说明](docs/RELEASE_v0.0.3.md) · [D1 验收](docs/TEST_PLAN.md#agent-stage-d1-真实-qq-人工验收) · [D2 验收](docs/TEST_PLAN.md#agent-stage-d2-真实-qq-人工验收) · [D3 验收](docs/TEST_PLAN.md#agent-stage-d3-真实-qq-人工验收)

## 技术架构

```text
真实 QQ ⇄ LLBot ───────────┐
                          ├─ 反向 WebSocket ⇄ OneBot V11 Adapter
OneBot 11 模拟客户端 ──────┘                          ⇅
                                           NoneBot2 Matcher / Handler
                                                      ⇅
                                            基础、娱乐、猜拳及 Agent 插件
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

从项目根目录启动，保持 `LOG_LEVEL=INFO`。

```sh
LOG_LEVEL=INFO uv run --locked nb run
```

按示例配置启动后，反向 WebSocket 地址为 `ws://127.0.0.1:8090/onebot/v11/ws`。已有服务运行时，可按测试计划启动使用临时环回端口的独立实例。模拟客户端连接未启用 Access Token 的测试实例。LLBot 审核用 Auth Token、OneBot Access Token 和 QQ 登录资料均应保存在本地。[本地人工验收](docs/TEST_PLAN.md#stage-a-本地人工验收)

## 基础指令

| 指令 | 用途 |
| --- | --- |
| `/hello` | 返回固定问候 |
| `/help` | 显示当前支持的十二条指令 |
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

pytest 覆盖基础指令、模拟客户端、游戏 Stage A 和 Stage B 的业务规则及协议收发，以及 Agent 的模型客户端、ReAct 核心、请求服务、短期会话和 QQ 插件。机器人集成测试自行启动和清理 NoneBot2 服务，使用系统分配的临时环回端口。Agent 专项测试使用模型替身、内存传输和可控时钟。

## Agent QQ 使用

按下方 MiniMax 示例配置本地 `.env`，将 `AGENT_ENABLED` 设为 `true`，然后在项目根目录执行上面的启动命令。Agent 默认关闭，固定指令可直接使用。[安装和启动](#安装和启动)

在与机器人的私聊或群聊发送 `/agent 掷 2 颗六面骰，列出点数和总和`，再发送 `/agent 刚才的总和是多少？`，即可在同一会话中追问。空发 `/agent` 会显示用法。任务支持最多 2000 个字符的纯文本，普通群聊消息和固定指令继续由原有规则处理。

短期历史仅保留当前会话中已正常完成、且桥接端确认投递的 `/agent` 正文与最终回复。私聊按对方账号隔离，群聊按群和发起人隔离，机器人账号之间也各自独立。精确发送 `/agent --reset` 可清空发起人当前会话的历史。清空无需调用模型，当前会话忙碌时会提示稍后再试。

每个机器人账号下的每个私聊、每个群同一时间接收一个 Agent 请求，进程内最多同时处理三个。请求名额保留到回复投递结束，超限立即提示忙碌。历史保存在进程内存中，重启后清空。

| 配置 | 默认值 | 含义 |
| --- | ---: | --- |
| `AGENT_SESSION_MAX_TURNS` | 8 | 每会话保留的完整用户与助手轮次上限 |
| `AGENT_SESSION_MAX_CHARS` | 12000 | 每会话历史中用户与助手正文的字符数上限 |
| `AGENT_SESSION_IDLE_TIMEOUT` | 1800 | 会话空闲过期时间，单位为秒 |
| `AGENT_SESSION_MAX_SESSIONS` | 256 | 本进程缓存会话数上限 |

可在本地 `.env` 设置这些值，进程环境中的同名会话设置优先。轮数、字符数和会话数需要正整数，过期时间需要有限正数。历史超过轮数或字符限制时按完整轮次移除旧消息，缓存到达上限时优先淘汰空闲最久的会话。[Stage C 设计](docs/DESIGN_AGENT.md#agent-stage-c-会话管理)

收到「Agent 当前未启用或配置不可用」时，查看启动日志中的 `agent_startup`。QQ 进程启动时，如果项目 `.env` 定义了 `AGENT_ENABLED`，就从文件成套读取启用开关、密钥、地址、模型及模型请求参数。用进程环境部署时，在项目 `.env` 中省略 `AGENT_ENABLED`。真实凭据环境使用 `LOG_LEVEL=INFO`，因为 NoneBot 的 DEBUG 启动日志会输出完整配置。

用户已在真实 QQ 核对 Stage C 的私聊与群聊连续对话、跨请求工具调用、历史隔离、清空及并发保护。[Stage C 人工验收记录](docs/TEST_PLAN.md#agent-stage-c-真实-qq-人工验收)

## 群消息感知

Stage D1 默认关闭。只在已获明确授权并告知成员的测试群启用。在本地 `.env` 设置 `SOCIAL_ENABLED=true`，将允许的群号填入 `SOCIAL_GROUP_ALLOWLIST`，多个群号用英文逗号分隔，然后重启机器人。空白名单时不会感知任何群。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_ENABLED` | `false` |
| `SOCIAL_GROUP_ALLOWLIST` | 空 |
| `SOCIAL_MAX_MESSAGE_CHARS` | 2000 |
| `SOCIAL_DEDUP_TTL` | 300 秒 |
| `SOCIAL_DEDUP_MAX_ENTRIES` | 4096 |

D1 负责 OneBot 片段标准化和事件去重。运行时用 `LOG_LEVEL=INFO` 查看 `social_startup` 和 `social_message` 元数据。测试群不要发送敏感内容。[配置与日志](docs/DESIGN_AGENT.md#agent-stage-d1-消息感知) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d1-真实-qq-人工验收)

## 群聊上下文

Stage D2 在 D1 已启用且群白名单允许时生效。在同一获授权的测试配置中设置 `SOCIAL_CONTEXT_ENABLED=true` 并重启。D2 按机器人和群维护近期消息窗口，同群成员共用窗口，每条消息保留发送者和引用 ID。D2 在内存中短期保留群聊上下文。`/agent` 继续使用原有用户会话。向模型提供近期群聊内容只发生在通过下节传输授权的自然唤醒请求中。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_CONTEXT_ENABLED` | `false` |
| `SOCIAL_CONTEXT_MAX_MESSAGES` | 每群 30 条 |
| `SOCIAL_CONTEXT_MAX_CHARS` | 每群 12000 个正文字符 |
| `SOCIAL_CONTEXT_MESSAGE_TTL` | 600 秒 |
| `SOCIAL_CONTEXT_MAX_GROUPS` | 64 群 |

验收查看 `group_context_startup` 和 `group_context` 日志中的计数、修订号及引用状态。清理或重启后旧消息不会保留。[D2 配置与日志](docs/DESIGN_AGENT.md#agent-stage-d2-群聊上下文) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d2-真实-qq-人工验收)

## 群聊自然唤醒

D3 默认关闭。仅在明确获准向 MiniMax 传输近期群聊文本、且已告知测试群成员处理范围的群启用。D1 的 `SOCIAL_GROUP_ALLOWLIST` 只授权本地感知，D3 另外要求群在 `SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST`，两份名单使用英文逗号分隔的群号。在测试配置中启用 Agent、D1、D2 和 `SOCIAL_WAKEUP_ENABLED=true`，填写两份白名单后，用 `LOG_LEVEL=INFO uv run --locked nb run` 启动。

带实际文本任务的结构化 @ 机器人会唤醒 Agent。也可以直接引用机器人已确认送达的 Agent 回复并继续提问。两种信号同时出现时只处理一次。只有 @、只有引用或只有媒体的消息保持静默。群聊及私聊的 `/agent` 继续使用各自的原有上下文。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_WAKEUP_ENABLED` | `false` |
| `SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST` | 空 |
| `SOCIAL_WAKEUP_MENTION` | `true` |
| `SOCIAL_WAKEUP_REPLY` | `true` |
| `SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES` | 20 条 |
| `SOCIAL_WAKEUP_MAX_CONTEXT_CHARS` | 8000 个群聊正文字符 |
| `SOCIAL_BOT_MESSAGE_TTL` | 600 秒 |
| `SOCIAL_BOT_MESSAGE_MAX_ENTRIES` | 4096 条 |

自然唤醒仅发送有界的群聊文本、当前任务和适用的发起人独立历史。结构化成员和消息标识会替换成局部别名。成员直接写入正文的账号、个人信息或秘密仍可能发给模型，请使用无敏感内容的测试消息。验收查看 `social_wakeup`、`agent_social_input`、`bot_message`、`agent_delivery` 和 `agent_slot` 的状态与计数。[D3 配置与日志](docs/DESIGN_AGENT.md#agent-stage-d3-自然唤醒) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d3-真实-qq-人工验收)

## Agent Stage A 配置与验收

游戏 Stage C～F 暂停。已通过技术验收的 Agent Stage A 提供可注入客户端、工具注册与执行、预算限制和结构化结果。可在 Python 中用内置加法工具验证闭环。模型配置来自环境变量或项目根目录的 `.env`，`AGENT_ENABLED` 默认关闭，机器人启动无需模型配置。[配置模板](.env.example) · [Agent 需求](docs/PRD_AGENT.md) · [Agent 技术设计](docs/DESIGN_AGENT.md)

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
    config = AgentConfig.from_env(prefer_file_model=True)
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

v0.0.3 的真实 QQ 验收由用户实际操作确认 **20/20 项通过**。连续对话 3/3、跨请求工具调用 4/4、会话隔离 3/3、会话清空 3/3、稳定性 7/7。[v0.0.3 真实 QQ 验收记录](docs/TEST_PLAN.md#agent-stage-c-真实-qq-人工验收)

v0.0.2 的真实 QQ 验收由用户实际操作确认 **21/21 项通过**。指令路由 4/4、Agent 核心能力 3/3、业务工具 4/4、并发与隔离 3/3、原有功能补充验收 7/7。同群并发保护、群聊与私聊隔离及终端日志均已核验。[v0.0.2 真实 QQ 验收记录](docs/TEST_PLAN.md#agent-stage-b-真实-qq-人工验收)

## 当前限制

模拟命令行客户端只处理测试私聊的 `send_msg`，每轮输入使用独立的 `user_id` 来区分当前回复和迟到回复。Agent 连续对话的自动化验收由 OneBot 集成测试复用同一身份。猜拳以一条指令结算一局。模拟客户端固定身份、游戏会话、猜数字、成语接龙及游戏集成验收属于暂停的游戏 Stage C～F 规划。

详细记录见 [版本需求](docs/PRD_v0.0.2.md)、[设计](docs/DESIGN.md)、[开发进度](docs/PROGRESS.md)和[测试计划](docs/TEST_PLAN.md)。
