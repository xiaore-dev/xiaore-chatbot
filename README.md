# xiaore-chatbot

个人 QQ 聊天机器人，支持基础指令、娱乐指令、单局猜拳和 `/agent`。v0.0.4 完成 D1 至 D5.3 Social Policy，涵盖群消息感知、上下文、自然唤醒、攒批和社交决策。用户已批准发布，Git 发布由用户手动完成。社交模式默认关闭（`off`）。[v0.0.4 版本说明](docs/RELEASE_v0.0.4.md) · [开发进度](docs/PROGRESS.md) · [封版验收记录](docs/TEST_PLAN.md#v004-social-policy-封版审查)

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

私聊直接发送 `/agent 掷 2 颗六面骰，列出点数和总和`，再发送 `/agent 刚才的总和是多少？`，即可在同一会话中追问。在群里用 QQ 的 @ 选择器选中机器人，再输入 `/agent 任务`，后续每次要调用模型也需 @。群里只发带任务的 `/agent` 不会调用模型。空发 `/agent` 会显示用法，无需 @。任务支持最多 2000 个字符的纯文本，固定指令继续由原有规则处理。

短期历史保留当前会话中已正常完成且经桥接端确认投递的任务正文与最终回复。私聊按对方账号隔离，群聊按群和发起人隔离，机器人账号之间也各自独立。精确发送 `/agent --reset` 可清空发起人当前会话的历史，群里也无需 @。清空无需调用模型，当前会话忙碌时会提示稍后再试。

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

Stage D2 在 D1 已启用且群白名单允许时生效。在同一获授权的测试配置中设置 `SOCIAL_CONTEXT_ENABLED=true` 并重启。D2 按机器人和群维护近期消息窗口，同群成员共用窗口，每条消息保留发送者和引用 ID。D2 在内存中短期保留群聊上下文。`/agent` 继续使用原有用户会话。自然唤醒与社交模型流程使用各自的群聊文本传输授权。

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

在符合授权的群里，用 QQ 的 @ 选择器选中机器人并附上普通文本任务，即可唤醒 Agent。引用机器人已确认送达的 Agent 回复时，请输入问题，再用 QQ 选择器单独 @ 机器人。桥接器可能在引用片段后自动插入一个 @，该片段作为引用元数据处理。`SOCIAL_WAKEUP_REPLY=true` 允许可信引用随这次 @ 请求进入上下文。D4 关闭时，只有 @、单独引用或只有媒体的消息保持静默。显式 `/agent` 仍使用发起人的独立会话上下文。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_WAKEUP_ENABLED` | `false` |
| `SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST` | 空 |
| `SOCIAL_WAKEUP_MENTION` | `true`，允许 @ 加普通文本的自然唤醒 |
| `SOCIAL_WAKEUP_REPLY` | `true`，为 @ 唤醒补充可信引用上下文 |
| `SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES` | 20 条 |
| `SOCIAL_WAKEUP_MAX_CONTEXT_CHARS` | 8000 个群聊正文字符 |
| `SOCIAL_BOT_MESSAGE_TTL` | 600 秒 |
| `SOCIAL_BOT_MESSAGE_MAX_ENTRIES` | 4096 条 |

自然唤醒仅发送有界的群聊文本、当前任务和适用的发起人独立历史。结构化成员和消息标识会替换成局部别名。成员直接写入正文的账号、个人信息或秘密仍可能发给模型，请使用无敏感内容的测试消息。验收查看 `social_wakeup`、`agent_social_input`、`bot_message`、`agent_delivery` 和 `agent_slot` 的状态与计数。[D3 配置与日志](docs/DESIGN_AGENT.md#agent-stage-d3-自然唤醒) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d3-真实-qq-人工验收)

## 群聊多条消息攒批

D4 默认关闭，D3 原有 @ 文本即时唤醒继续生效。在已经完成 Agent、D1、D2、D3 和两份群白名单配置的测试实例中，设 `SOCIAL_BUFFER_ENABLED=true` 并用 `LOG_LEVEL=INFO uv run --locked nb run` 重启。使用已授权向 MiniMax 传输近期群聊文本且成员已经知情的群。

用 QQ 选择器 @ 机器人后，同一人可在短窗口内继续发多条文本，机器人合并为一次任务。仅发 @ 时，可在空 @ 窗口内补第一条正文。其他成员的普通消息只进入群聊背景。同一群同时收集一个任务，到期未收到正文的任务静默清理。普通消息只有在自己已开启且仍有效的窗口内才可追加。机器人回复后，需要新的明确 @ 才能发起下一轮自然唤醒。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_BUFFER_ENABLED` | `false` |
| `SOCIAL_BUFFER_DEBOUNCE_SECONDS` | 1.2 秒 |
| `SOCIAL_BUFFER_EMPTY_MENTION_SECONDS` | 2.5 秒 |
| `SOCIAL_BUFFER_MAX_WAIT_SECONDS` | 4.0 秒 |
| `SOCIAL_BUFFER_MAX_MESSAGES` | 8 条 |
| `SOCIAL_BUFFER_MAX_CHARS` | 4000 个任务字符，计入消息间换行 |
| `SOCIAL_BUFFER_MAX_PENDING_GROUPS` | 64 群 |

有效的 `@机器人 /agent 任务` 仍立即执行，`/agent --reset` 仍可直接清空自己的会话，两者均取消发起人自己的尚未开始执行的批次。验收可用 `pending_turn_id` 和实际派发后的 `turn_id` 对照 `pending_turn`、Agent 投递与历史日志。[D4 配置与生命周期](docs/DESIGN_AGENT.md#agent-stage-d4-消息攒批) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d4-真实-qq-人工验收)

## 本地社交候选门控

D5.1 默认关闭。测试群需同时授权本地感知和本地候选评估，并已告知成员。在同一测试 `.env` 中启用 D1、D2 和 `SOCIAL_GATE_ENABLED=true`，把该群同时加入 `SOCIAL_GROUP_ALLOWLIST` 与 `SOCIAL_GATE_GROUP_ALLOWLIST`。多群使用英文逗号分隔，任一名单为空即无法评估。用 `LOG_LEVEL=INFO uv run --locked nb run` 重启。D3 的传输名单独立，D5.1 可在 D3 关闭时运行。

门控只筛选具有明确开放求助句式的群消息，例如“有没有人知道图书馆周末几点开门”和“谁能帮我找一下测试说明”。已有指令、@、引用和正在等待或执行的群任务优先处理。默认只记录本地候选结果。启用社交模式后，准入候选可以进入独立模型分类流程。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_GATE_ENABLED` | `false` |
| `SOCIAL_GATE_GROUP_ALLOWLIST` | 空 |
| `SOCIAL_GATE_COOLDOWN_SECONDS` | 30 秒 |
| `SOCIAL_GATE_MAX_PER_GROUP_HOUR` | 滚动一小时每群 10 个 |
| `SOCIAL_GATE_MAX_GLOBAL_HOUR` | 滚动一小时全局 60 个 |
| `SOCIAL_GATE_MAX_TRACKED_GROUPS` | 64 群 |

查看 `social_gate_startup` 和 `social_gate` 的准入原因、规则、冷却、计数及修订编号。真实运行使用 `INFO`，NoneBot 插件加载前的 DEBUG 配置日志仍可能输出凭据。[D5.1 设计](docs/DESIGN_AGENT.md#agent-stage-d51-社交候选门控) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d51-真实-qq-人工验收)

## 影子社交决策

D5.2 默认关闭。取得测试群对本地感知、本地候选评估和向 MiniMax 传输社交分析文本的许可，并告知成员后，启用 Agent 模型配置、D1、D2 和 D5.1。在 `SOCIAL_GROUP_ALLOWLIST`、`SOCIAL_GATE_GROUP_ALLOWLIST` 及下表的传输名单中填入该群号，用 `LOG_LEVEL=INFO uv run --locked nb run` 重启。D3 和 D4 可保持关闭，D3 传输授权独立。未知社交模式安全关闭。

| 设置 | 默认值 |
| --- | --- |
| `SOCIAL_DECISION_MODE` | `off`，影子测试时设为 `shadow`，具备主动发言授权时使用 `active` |
| `SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST` | 空，多个群号用英文逗号分隔 |
| `SOCIAL_DECISION_TIMEOUT_SECONDS` | 8 秒 |
| `SOCIAL_DECISION_MAX_CONTEXT_MESSAGES` | 12 条背景消息 |
| `SOCIAL_DECISION_MAX_CONTEXT_CHARS` | 候选和背景共 4000 个正文字符 |
| `SOCIAL_DECISION_MAX_OUTPUT_TOKENS` | 256 |
| `SOCIAL_DECISION_MAX_INFLIGHT` | 影子或主动流程全局在途 1 个 |
| `SOCIAL_DECISION_CANDIDATE_TTL` | 10 秒 |

向白名单测试群发送合成的开放求助，查看 `social_gate` 和 `social_decision` 中的准入、快照修订、调用次数及状态。影子模式只记录 `respond` 或 `silent` 分类，QQ 保持静默。传输内容中的结构化成员标识使用局部别名，成员在消息正文中填写的个人信息仍可能随授权文本传输。[D5.2 设计](docs/DESIGN_AGENT.md#agent-stage-d52-影子社交决策) · [真实验收步骤](docs/TEST_PLAN.md#agent-stage-d52-真实验收)

## 主动社交

D5.3 使用 `SOCIAL_DECISION_MODE=active`。只在成员已知情的授权测试群配置。启用 D1、D2、D5.1 和有效的 MiniMax 模型配置，将测试群同时加入 `SOCIAL_GROUP_ALLOWLIST`、`SOCIAL_GATE_GROUP_ALLOWLIST`、`SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST` 与 `SOCIAL_ACTIVE_GROUP_ALLOWLIST`。主动发言许可须包含向 MiniMax 传输群聊文本以生成回复的目的。D3 的明确任务传输许可独立。任一名单为空或未授权该群时，该群无法启动主动流程。用 `LOG_LEVEL=INFO uv run --locked nb run` 启动测试实例。

| 设置 | 默认值 |
| --- | --- |
| `SOCIAL_ACTIVE_GROUP_ALLOWLIST` | 空，多个群号用英文逗号分隔 |
| `SOCIAL_ACTIVE_SETTLE_SECONDS` | 1.5 秒观察窗口 |
| `SOCIAL_ACTIVE_COOLDOWN_SECONDS` | 同群 300 秒 |
| `SOCIAL_ACTIVE_MAX_PER_GROUP_HOUR` | 每群滚动一小时 2 次发送尝试 |
| `SOCIAL_ACTIVE_MAX_GLOBAL_HOUR` | 全局滚动一小时 12 次发送尝试 |
| `SOCIAL_ACTIVE_MAX_REPLY_CHARS` | 300 个回复字符 |
| `SOCIAL_ACTIVE_REPLY_TIMEOUT_SECONDS` | 8 秒 |
| `SOCIAL_ACTIVE_MAX_AGE_SECONDS` | 候选创建到发送尝试最多 20 秒 |

观察结束后读取最新同群快照，分类和回复生成共用该快照。只为仍未得到回答的开放求助生成简短普通文本，输出最多 1024 tokens。分类仍受默认 10 秒候选有效期约束。快照建立后新群消息、权限失效或同群明确任务都可作废主动流程。发言额度在发送前登记，发送失败或回执不明确时仍计入额度。

群里的明确 Agent 任务仍以 QQ 结构化 @ 发起。主动社交只发送一段普通群文本，无工具、个人会话或可信引用副作用。回显自身消息不会开启候选。验收用 `decision_id` 和 `social_action_id` 关联 `social_decision` 与 `social_action` 的修订及投递状态，用手机核对实际收到的文本。[D5.3 设计](docs/DESIGN_AGENT.md#agent-stage-d53-主动社交) · [D5.3 真实验收](docs/TEST_PLAN.md#agent-stage-d53-真实验收)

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

v0.0.4 封版时，用户确认真实 QQ 群聊 @ 无响应问题已解决，基础功能、Agent、群聊感知及消息攒批体验正常。Shadow 和 Active 的逐项真实 QQ 验收，以及 MiniMax 社交分类和回复质量评估仍待验证。[v0.0.4 封版验收记录](docs/TEST_PLAN.md#v004-social-policy-封版审查)

v0.0.3 的真实 QQ 验收由用户实际操作确认 **20/20 项通过**。连续对话 3/3、跨请求工具调用 4/4、会话隔离 3/3、会话清空 3/3、稳定性 7/7。[v0.0.3 真实 QQ 验收记录](docs/TEST_PLAN.md#agent-stage-c-真实-qq-人工验收)

v0.0.2 的真实 QQ 验收由用户实际操作确认 **21/21 项通过**。指令路由 4/4、Agent 核心能力 3/3、业务工具 4/4、并发与隔离 3/3、原有功能补充验收 7/7。同群并发保护、群聊与私聊隔离及终端日志均已核验。[v0.0.2 真实 QQ 验收记录](docs/TEST_PLAN.md#agent-stage-b-真实-qq-人工验收)

## 当前限制

模拟命令行客户端只处理测试私聊的 `send_msg`，每轮输入使用独立的 `user_id` 来区分当前回复和迟到回复。Agent 连续对话的自动化验收由 OneBot 集成测试复用同一身份。猜拳以一条指令结算一局。模拟客户端固定身份、游戏会话、猜数字、成语接龙及游戏集成验收属于暂停的游戏 Stage C～F 规划。

详细记录见 [版本需求](docs/PRD_v0.0.2.md)、[设计](docs/DESIGN.md)、[开发进度](docs/PROGRESS.md)和[测试计划](docs/TEST_PLAN.md)。
