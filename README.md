# xiaore-chatbot

个人 QQ 聊天机器人，支持基础指令、娱乐指令、单局猜拳和 `/agent`。v0.0.5 交付普通群聊本地观察、Shadow 分类、独立授权的主动回复与有限接话，以及可选的活跃度、按群自适应时序和软预算。社交模式默认关闭（`off`）。 [v0.0.5 版本说明](docs/RELEASE_v0.0.5.md) · [开发进度](docs/PROGRESS.md)

P5.3 交付 Context Delta、Freshness Evaluator、Context Change Journal 及默认关闭的只读 Freshness Shadow。生产沿用严格 `revision_changed` 复核。主动 KEEP 和有限 RECHECK 延期。 [自适应配置](#自适应参与策略预览) · [时效设计](docs/DESIGN_P5.3.md)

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

完整架构图包含 Agent 队列、P1～P4 群聊链路、发送回执和离线策略预览。 [项目架构图](docs/ARCHITECTURE.md)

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

## QQ 出站熔断

在启动服务的进程环境中设置 `CHATBOT_QQ_OUTBOUND_STOP_FILE` 为标记文件的绝对路径。父目录应事先创建，由运维控制写权限，并允许机器人进程读取。应急时创建标记文件并保留，适配器会在发送时检查，观察到标记后锁定 QQ 消息出站。基础指令、Agent 和主动群聊共用开关。确认可以恢复后，清除标记并重启机器人。

需要独立切断传输时，通过部署侧停止 LLBot，或关闭 OneBot 到 LLBot 的传输并禁止重连。应用层开关以发送检查为边界，已交给传输层的请求仍可能到达 QQ。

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

私聊直接发纯文字就可以和 AI 对话。例如，先发送「掷 2 颗六面骰，列出点数和总和」，收到回复后再发「刚才的总和是多少？」。普通文本和 `/agent 任务` 共用当前私聊的短期历史。固定指令走各自的功能，未知斜杠指令、图片等非纯文本消息保持静默。

明确询问当前时间时，Agent 读取服务器时间。对于常见的单句实时天气、新闻或行情查询，Agent 会说明当前缺少实时数据来源。你也可以贴出已有资料让它解释。要求回顾聊天时，Agent 只能依据当前会话和该入口获准提供的群消息。

在群里用 QQ 的 @ 选择器选中机器人，再输入 `/agent 任务`，后续每次要调用 Agent 也需 @。空发 `/agent` 会显示用法，无需 @。任务支持最多 2000 个字符的纯文本。

短期历史保留当前会话中已正常完成且经桥接端确认投递的任务正文与最终回复。私聊按对方账号隔离，群聊按群和发起人隔离，机器人账号之间也各自独立。精确发送 `/agent --reset` 可清空发起人当前会话的历史，群里也无需 @。清空无需调用模型，当前会话忙碌时会提示稍后再试。

每个机器人账号下的每个私聊、每个群同一时间处理一个 Agent 请求，进程内最多同时处理三个。请求名额保留到回复投递结束。历史保存在进程内存中，重启后清空。

`AGENT_GROUP_QUEUE_ENABLED=true` 可让真实 @ 的群任务在名额不足时排队，默认关闭。同群按任务入队顺序处理，不同群可并行。队列每群最多等待 4 条，全局最多等待 24 条，最多等待 30 秒。实际等待达到 1 秒时会尝试发一次排队提示。队列满或等候超时会提示未接单或未开始。排队提示不写入会话历史。排队中的正文只留在当前进程，重启后清除。自然 @ 按 D4 规则完成攒批后以整项任务入队。回复沿用 OneBot 确认回执和现有发送机制，回执不确定时无自动重发。用 `agent_queue` 与同一轮的 `agent_request`、`agent_delivery` 日志核对结果。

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

获准传给模型的群背景包含匿名发送者、结构化提及和可解析的引用。群里真正 @ 其他成员的消息可以成为近期背景，唤醒和接话仍按各自的授权及触发条件判断。按昵称辨认发言人时，证据不足的归属会保留为未知。

| 设置 | 默认值 |
| --- | ---: |
| `SOCIAL_CONTEXT_ENABLED` | `false` |
| `SOCIAL_CONTEXT_MAX_MESSAGES` | 每群 30 条 |
| `SOCIAL_CONTEXT_MAX_CHARS` | 每群 12000 个正文字符 |
| `SOCIAL_CONTEXT_MESSAGE_TTL` | 600 秒 |
| `SOCIAL_CONTEXT_MAX_GROUPS` | 64 群 |

验收查看 `group_context_startup` 和 `group_context` 日志中的计数、修订号及引用状态。清理或重启后旧消息不会保留。[D2 配置与日志](docs/DESIGN_AGENT.md#agent-stage-d2-群聊上下文) · [真实 QQ 验收步骤](docs/TEST_PLAN.md#agent-stage-d2-真实-qq-人工验收)

在获授权的测试群排查暗号或上下文遗漏时，以 `CHATBOT_QQ_AT_DIAGNOSTICS=1` 启动。同一进程中的 `qq_at_diagnostic` 以匿名 `ref` 串起入站及缓存结果。自然 @ 的 `context_selected` 会按顺序记录入选历史的 `history_refs`，再用 `turn_id` 对照模型调用。诊断日志省略正文、群号和成员账号。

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
| `SOCIAL_DECISION_MAX_INFLIGHT` | 影子或主动流程全局在途 1 个 |
| `SOCIAL_DECISION_CANDIDATE_TTL` | 10 秒 |

向白名单测试群发送合成的开放求助，查看 `social_gate` 和 `social_decision` 中的准入、快照修订、调用次数及状态。影子模式只记录 `respond` 或 `silent` 分类，QQ 保持静默。传输内容中的结构化成员标识使用局部别名，成员在消息正文中填写的个人信息仍可能随授权文本传输。[D5.2 设计](docs/DESIGN_AGENT.md#agent-stage-d52-影子社交决策) · [真实验收步骤](docs/TEST_PLAN.md#agent-stage-d52-真实验收)

## 主动社交

D5.3 使用 `SOCIAL_DECISION_MODE=active`。只在成员已知情的授权测试群配置。启用 D1、D2、D5.1 和有效的 MiniMax 模型配置，将测试群同时加入 `SOCIAL_GROUP_ALLOWLIST`、`SOCIAL_GATE_GROUP_ALLOWLIST`、`SOCIAL_DECISION_TRANSFER_GROUP_ALLOWLIST` 与 `SOCIAL_ACTIVE_GROUP_ALLOWLIST`。主动发言许可须包含向 MiniMax 传输群聊文本以生成回复的目的。D3 的明确任务传输许可独立。任一名单为空或未授权该群时，该群无法启动主动流程。用 `LOG_LEVEL=INFO uv run --locked nb run` 启动测试实例。

| 设置 | 默认值 |
| --- | --- |
| `SOCIAL_ACTIVE_GROUP_ALLOWLIST` | 空，多个群号用英文逗号分隔 |
| `SOCIAL_ACTIVE_SETTLE_SECONDS` | 1.5 秒观察窗口 |
| `SOCIAL_ACTIVE_COOLDOWN_SECONDS` | 同群默认 300 秒，`0` 关闭普通主动发言间隔 |
| `SOCIAL_ACTIVE_MAX_PER_GROUP_HOUR` | 每群滚动一小时 2 次发送尝试 |
| `SOCIAL_ACTIVE_MAX_GLOBAL_HOUR` | 全局滚动一小时 12 次发送尝试 |
| `SOCIAL_ACTIVE_MAX_REPLY_CHARS` | 300 个回复字符 |
| `SOCIAL_ACTIVE_REPLY_TIMEOUT_SECONDS` | 8 秒 |
| `SOCIAL_ACTIVE_MAX_AGE_SECONDS` | 候选创建到发送尝试最多 20 秒 |

观察结束后读取最新同群快照，分类和回复生成共用该快照。只为仍未得到回答的开放求助生成简短普通文本，输出最多 1024 tokens。分类仍受默认 10 秒候选有效期约束。快照建立后新群消息、权限失效或同群明确任务都可作废主动流程。发言额度在发送前登记，发送失败或回执不明确时仍计入额度。

群里的明确 Agent 任务仍以 QQ 结构化 @ 发起。主动社交只发送一段普通群文本，无工具、个人会话或可信引用副作用。回显自身消息不会开启候选。验收用 `decision_id` 和 `social_action_id` 关联 `social_decision` 与 `social_action` 的修订及投递状态，用手机核对实际收到的文本。[D5.3 设计](docs/DESIGN_AGENT.md#agent-stage-d53-主动社交) · [D5.3 真实验收](docs/TEST_PLAN.md#agent-stage-d53-真实验收)

## 普通群聊本地观察

v0.0.5 的 P1 提供默认关闭的普通群聊批次观察。测试群需同时取得本地感知和普通社交本地观察许可，并告知成员。在测试配置中启用 `SOCIAL_ENABLED`、`SOCIAL_CONTEXT_ENABLED` 和 `SOCIAL_OBSERVATION_ENABLED`，把该群同时加入 `SOCIAL_GROUP_ALLOWLIST` 与 `SOCIAL_OBSERVATION_GROUP_ALLOWLIST`。群号用英文逗号分隔，任一名单为空时该群不参与观察。

同群的普通纯文本可由一位或多位成员发送。批次在静默、硬截止或达到容量时结束。消息仍在有效 D2 窗口且达到最少条数时，可形成一个结构化本地候选。仅开启 P1 时只写脱敏元数据。命令、@、引用、媒体以及符合现有开放求助规则的消息均不计入普通批次。明确任务和旧开放求助优先。模型分类、回复生成及发言分别由独立许可控制。

| 设置 | 默认值 |
| --- | --- |
| `SOCIAL_OBSERVATION_ENABLED` | `false` |
| `SOCIAL_OBSERVATION_GROUP_ALLOWLIST` | 空 |
| `SOCIAL_OBSERVATION_ADDRESS_ALIASES` | 空，允许纯文本点名的机器人别名，用英文逗号分隔 |
| `SOCIAL_OBSERVATION_QUIET_SECONDS` | 最后一条有效消息后 1.5 秒 |
| `SOCIAL_OBSERVATION_MAX_WAIT_SECONDS` | 从批次开始最多 5 秒 |
| `SOCIAL_OBSERVATION_MIN_MESSAGES` / `SOCIAL_OBSERVATION_MAX_MESSAGES` | 3 / 12 条 |
| `SOCIAL_OBSERVATION_COOLDOWN_SECONDS` | 每群 15 秒 |
| `SOCIAL_OBSERVATION_MAX_PER_GROUP_HOUR` / `SOCIAL_OBSERVATION_MAX_GLOBAL_HOUR` | 滚动一小时每群 10 个 / 全局 60 个候选 |
| `SOCIAL_OBSERVATION_MAX_PENDING_GROUPS` | 64 群，每群最多一个批次 |
| `SOCIAL_OBSERVATION_STATE_TTL` | 600 秒 |
| `SOCIAL_OBSERVATION_MAX_TRACKED_GROUPS` | 64 群，观察状态和候选记账分别受限 |

用 `LOG_LEVEL=INFO uv run --locked nb run` 启动独立测试实例，查看 `social_observation_startup` 和 `social_observation`。日志用于核对阶段、批次条数、参与人数、等待时间及本地候选配额。实际运行时避免启用 DEBUG，NoneBot 的启动配置日志可能输出凭据。[P1 设计](docs/DESIGN_AGENT.md#v005-p1-普通群聊本地观察) · [人工验收步骤](docs/TEST_PLAN.md#v005-p1-本地观察与人工验收)

## 普通群聊 Shadow 分类

P2 默认关闭。在成员知情且许可向模型传输普通群聊文本的测试群，可以启用 P1 普通观察和 P2 分类。测试群须同时位于 D1 本地感知、P1 本地观察、D5.2 社交传输和 P2 普通社交传输四个名单，D2 和有效模型配置也须启用。设置 `SOCIAL_DECISION_MODE=shadow` 后，合格普通候选最多分类一次，参与和沉默建议只写日志，群内保持静默。全局模式为 `off` 时，普通候选停留在本地观察。`active` 仅在满足下节 P3 条件时处理普通候选。

| 新增配置 | 默认值 |
| --- | --- |
| `SOCIAL_CONVERSATION_DECISION_ENABLED` | `false` |
| `SOCIAL_CONVERSATION_DECISION_TRANSFER_GROUP_ALLOWLIST` | 空，多个群号用英文逗号分隔 |
| `SOCIAL_CONVERSATION_DECISION_MAX_PER_GROUP_HOUR` | 滚动一小时每群 10 次分类尝试 |
| `SOCIAL_CONVERSATION_DECISION_MAX_GLOBAL_HOUR` | 滚动一小时全局 60 次分类尝试 |

普通分类与开放求助共用 Shadow 的全局在途上限。两者使用各自的分类协议。普通批次触发消息完整保留，超过 12 条、4000 字符或 16 KiB 快照上限时拒绝分类。查看 `social_conversation`，用候选和决策 ID 对照 `social_observation`。用真实凭据时以 `LOG_LEVEL=INFO` 启动独立测试实例。[P2 设计](docs/DESIGN_AGENT.md#v005-p2-普通社交-shadow-分类) · [真实验收与离线评分](docs/TEST_PLAN.md#v005-p2-普通社交-shadow-验收)

## 普通群聊主动回复

P3 默认关闭。只在成员已知情，并分别取得普通群聊分类、回复生成数据传输和主动发言许可的测试群开启。全局模式须为 `active`，启用 D1、D2、D5.1、P1、P2 和有效模型配置。群须同时通过 D1 本地感知、D5.1 本地候选、D5.2 社交传输、D5.3 主动发言、P1 本地观察及 P2 普通分类传输名单，再通过以下两份 P3 名单。

| 新增配置 | 默认值 |
| --- | --- |
| `SOCIAL_CONVERSATION_ACTIVE_ENABLED` | `false` |
| `SOCIAL_CONVERSATION_REPLY_TRANSFER_GROUP_ALLOWLIST` | 空，普通回复生成的模型传输许可 |
| `SOCIAL_CONVERSATION_ACTIVE_GROUP_ALLOWLIST` | 空，普通社交主动发言许可 |

配置在启动时读取，切换模式或修改名单后须重启测试实例。若项目 `.env` 定义了 `SOCIAL_ENABLED`，整套社交配置由该文件提供。仅定义 `SOCIAL_CONVERSATION_ACTIVE_ENABLED` 时，普通 Active 开关和两份 P3 名单由该文件成套提供。

缺少 P3 任一条件时，`active` 中的普通候选只进行本地观察。`shadow` 的普通分类保持只写日志。授权齐全时，每个普通候选最多分类一次、生成一次及尝试发送一次。回复使用自然口语，通常一至两句话。生成阶段可以放弃发言。分类与生成复用原快照，同群上下文修订变化会作废尚未发送的回复。普通和开放求助共用默认全局 1 个在途名额、同群 300 秒冷却及滚动一小时每群 2 次、全局 12 次发送尝试。只发送一个普通文本片段，收到桥接端完整成功回执才记录成功。

需要纯文本点名时，在 `.env` 设置 `SOCIAL_OBSERVATION_ADDRESS_ALIASES=小热`，重启后可在授权群发送 `小热`、`- 小热`、`小热，你怎么看？` 或 `我要小热回答我`。认出的点名消息一条即可立即生成普通社交候选，可跳过普通聊天批次的观察冷却。点名继续走模型判断、观察和分类配额、发言冷却及发送配额。单纯聊到这个名字仍按普通群聊处理。群里的 `/agent` 和工具任务继续使用 QQ 的真实 @。

在 `INFO` 日志中，用 `candidate_id`、`decision_id` 和加盐 `chat_ref` 对照 `social_observation`、`social_conversation` 和 `social_conversation_action`。真实 QQ 验收以测试手机实际显示为准。[P3 设计](docs/DESIGN_AGENT.md#v005-p3-普通群聊主动回复) · [人工验收与回复质量评分](docs/TEST_PLAN.md#v005-p3-普通群聊主动回复验收)

## 普通群聊自然接话

P4 默认关闭。在完成 P1～P3 的真实验收后，只为成员知情并获准的测试群开启。在普通 `active` 模式下收到 P3 回复的完整 OneBot 成功回执，机器人可开启一个短接话窗口。原回复的目标发言人可直接续话，其他成员可用 QQ 的实际引用回复机器人最近一句。机器人先判断是否真的在接话，再决定是否发送普通文本。明确 Agent 任务仍需真实结构化 @，原有固定指令照常使用。

以下配置以 `SOCIAL_CONVERSATION_CONTINUATION_` 开头，默认值见模板。四份 P4 名单须分别获准，既有 P1、P2、P3 的所有许可也仍须满足。切换模式或修改名单后重启测试实例。 [.env.example](.env.example)

| 后缀 | 默认值及用途 |
| --- | --- |
| `ENABLED` | `false` |
| `GROUP_ALLOWLIST` | 空，本地续文识别 |
| `DECISION_TRANSFER_GROUP_ALLOWLIST` | 空，接话分类传输 |
| `REPLY_TRANSFER_GROUP_ALLOWLIST` | 空，接话生成传输 |
| `ACTIVE_GROUP_ALLOWLIST` | 空，接话文本发言 |
| `WINDOW_SECONDS` / `MAX_AGE_SECONDS` | 15 秒接话窗口，首次确认投递起 60 秒硬截止 |
| `MAX_TURNS` / `MAX_EVALUATIONS` | 最多 3 次成功接话和 3 个本地准入的续文候选 |
| `COOLDOWN_SECONDS` / `MAX_GROUPS` | 接话间隔 3 秒，最多 64 个群窗口 |

普通主动发言仍使用 300 秒默认冷却。接话和其他主动社交共用每群每小时 2 次、全局 12 次的默认发送尝试额度，所以首次主动发言后通常最多再接一句，剩余额度为零时也可能保持静默。无新的入站消息不会触发接话。 [P4 设计](docs/DESIGN_AGENT.md#v005-p4-普通群聊自然接话) · [P4 人工验收](docs/TEST_PLAN.md#v005-p4-普通群聊自然接话验收)

## 社交参与诊断

P5.1 记录开放求助、普通候选及自然接话在 `off`、`shadow`、`active` 模式下的处理过程。对照候选、分类、生成、发送复核和完整回执，定位机器人保持沉默的阶段。业务授权、预算、模型提示词和时效规则沿用 P1～P4。

用 `LOG_LEVEL=INFO uv run --locked nb run` 启动获准的测试实例。日志中的 `social_participation` 行提供脱敏的结构化事件。分析时显式传入本地日志文件，终端输出 JSON。可以提供多个同一运行轮换出的文件，也可以传入多个独立运行。分析器按运行会话区分标识，全程离线。

开放求助、普通群聊和自然接话的分类请求使用供应商默认思考强度与输出 token 设置。分类校验要求正常结束和符合协议的完整 JSON，可见响应上限为 1 KiB。供应商明确返回截断时，分类返回事件记录 `output_truncated`，该轮按 `invalid_output` 结束。

```sh
uv run --locked python -m chatbot.social_analysis /path/to/social.log \
  --path general_conversation --since 2026-12-08T09:00:00+08:00 --until 2026-12-08T10:00:00+08:00
```

时间范围为左闭右开，跨界的聚合批次会标记并排除。报告标记重复、截断、缺失阶段及无法关联的事件。零分母显示为不可计算，少量样本的分位数仅作为描述。Shadow 的 `respond` 是分类结果，OneBot 的成功回执是桥接器确认，手机显示和社交质量分别由人工核对。 [指标与边界](docs/DESIGN_AGENT.md#v005-p51-社交参与观测) · [人工验收](docs/TEST_PLAN.md#v005-p51-社交参与观测验收)

## 自适应参与策略预览

P5.2-A 可以在本地用合成时间序列比较固定策略与自适应观察策略。对照两侧使用相同的管理员硬限制。预览只计算批次参数、档位目标和约束后的额度，输出标记为 `runtime_effective=false`。模拟使用本地虚拟时钟，无生产连接或实际投递。

```sh
uv run --locked --offline --no-cache python -m chatbot.social_policy_simulation --profile conservative
uv run --locked --offline --no-cache python -m chatbot.social_policy_simulation --profile balanced --preset headroom
```

`defaults` 使用模板默认的时间和额度，`headroom` 使用模拟内显式放宽的合成硬限制。支持 `conservative`、`balanced`、`social` 三个档位。比较候选、等待和间隔、冷却和配额拒绝、模型调用模拟上界以及状态峰值。真实分类质量、回复自然度和 QQ 手机显示另行验收。

`SOCIAL_PARTICIPATION_PREVIEW_ENABLED` 默认 `false`，`SOCIAL_PARTICIPATION_PROFILE` 默认 `conservative`。这两个键供显式调用 `ParticipationConfig.from_settings()` 的离线预览使用。模拟命令使用显式 CLI 参数和合成预设。 [策略设计](docs/DESIGN_AGENT.md#v005-p52-自适应参与策略) · [验收计划](docs/TEST_PLAN.md#v005-p52-自适应参与策略验收)

若需在已获本地群感知授权的实例查看活跃度，启用 D1 和 D2 后设置 `SOCIAL_ACTIVITY_ENABLED=true`，重启实例。默认关闭。通过 `LOG_LEVEL=INFO` 查看 `social_activity`，其中包含最近 60 秒和 300 秒的消息数、近 300 秒的发言人数、最近发言间隔和计量档位。

若还要用活跃度调整普通观察时序，设置 `SOCIAL_PARTICIPATION_TIMING_ENABLED=true`，并在 `SOCIAL_PARTICIPATION_TIMING_GROUP_PROFILES` 以 `群号:档位,群号:档位` 指定已获观察许可的群。档位支持 `conservative`、`balanced`、`social`。普通批次创建时采用该群的时序，固定到批次结束。配置缺失或活跃度不足时使用固定时序。通过 `social_timing` 核对批次采用的时序和候选 ID。 [运行契约](docs/DESIGN_AGENT.md#p52-b-stage-b-普通观察时序接入)

软预算使用独立默认关闭的 `SOCIAL_PARTICIPATION_BUDGET_ENABLED`，沿用同一份逐群档位清单。有效活跃度下，在现有授权和硬限制内对普通参与及接话应用每小时分类、发送和发言间隔的档位目标。通过 `social_soft_budget` 核对检查前已用量、阶段与软拒绝原因。 [软预算与账本](docs/DESIGN_AGENT.md#p52-b-stage-c-社交软预算)

运行启动日志会区分三个开关、有效群和依赖状态。批次与预算的实际模式及回退原因见 `social_timing` 和 `social_soft_budget`。将同一会话的完整日志交给 `python -m chatbot.social_analysis`，报告的 `adaptive_policy` 会把辅助行关联到原参与事件，并列出实际阶段拒绝。默认硬限可压平三个档位。回退时继续执行原固定约束，可能比软额度允许更多参与机会。 [运行契约](docs/DESIGN_AGENT.md#p52-b-stage-d-运行契约)

## Agent Stage A 配置与验收

游戏 Stage C～F 暂停。已通过技术验收的 Agent Stage A 提供可注入客户端、工具注册与执行、预算限制和结构化结果。可在 Python 中用内置加法工具验证闭环。模型配置来自环境变量或项目根目录的 `.env`，`AGENT_ENABLED` 默认关闭，机器人启动无需模型配置。[配置模板](.env.example) · [Agent 需求](docs/PRD_AGENT.md) · [Agent 技术设计](docs/DESIGN_AGENT.md)

先运行离线专项测试。

```sh
uv run --locked pytest -v tests/test_agent_*.py
```

### 用 agent-eval 评估 Agent

[`agent-eval`](https://gitlab.deving.cn/Priestess/agent-eval) 可通过常驻 JSONL 接口运行 chatbot。它每道题启动一个独立进程。评估入口复用 chatbot 的模型客户端和 ReAct 引擎，题内历史随模型请求传入，工具动作由评估器在模拟环境执行。结果衡量给定历史下的作答和动作选择。QQ 路由、生产工具注册表和会话缓存另由项目自身的测试覆盖。

评估入口提示模型从相关历史补足已确认的条件，只追问会影响结果的必要信息，并在提交前核对硬约束、结果是否齐全和工具参数的单位。模型提交的动作原样交给模拟环境判分，便于从逐步记录定位参数或执行错误。

从 `agent-eval` 的仓库根目录运行下面的命令。示例假设两个仓库为相邻目录，且 chatbot 已按本页说明安装到 `.venv`。`workflow` 自带题目和规则评分，可先预览一题。其他题库和裁判模型由 `agent-eval` 按所选子基准配置。

```sh
../chatbot/.venv/bin/python -m agent_eval run --suites workflow --limit 1 --dry-run \
  --agent-cmd '../chatbot/.venv/bin/python -m chatbot.agent.eval_bridge'
```

实跑时，把 `AGENT_ENABLED=true`、`AGENT_API_KEY`、`AGENT_BASE_URL` 和 `AGENT_MODEL` 配到独立的评估环境，去掉 `--dry-run` 并指定新的 `--out` 目录。也可以在 `--agent-cmd` 的命令末尾加上 `--env-file /path/to/eval.env`。默认只读取进程环境。一道多步题可能发起多次模型请求，题目和模拟结果会发给所配置的模型供应商。评估过程独立于 QQ 服务。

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

v0.0.5 已获用户确认综合真实 QQ 验收全部通过。历史固定策略及 Stage E 有已归档的真实投递证据。现存综合日志能核对隔离运行和连接恢复，成功候选的动态发送额度、自适应接话、全阶段关联及候选级影子仍缺机器证据。48 次 MiniMax 分类档位对照未通过，生产继续省略 `reasoning_effort`。 [综合验收归档](docs/TEST_PLAN.md#v005-综合真实-qq-归档) · [模型实验](docs/TEST_PLAN.md#p52-a-分类推理档位对照)

v0.0.3 的真实 QQ 验收由用户实际操作确认 **20/20 项通过**。连续对话 3/3、跨请求工具调用 4/4、会话隔离 3/3、会话清空 3/3、稳定性 7/7。[v0.0.3 真实 QQ 验收记录](docs/TEST_PLAN.md#agent-stage-c-真实-qq-人工验收)

v0.0.2 的真实 QQ 验收由用户实际操作确认 **21/21 项通过**。指令路由 4/4、Agent 核心能力 3/3、业务工具 4/4、并发与隔离 3/3、原有功能补充验收 7/7。同群并发保护、群聊与私聊隔离及终端日志均已核验。[v0.0.2 真实 QQ 验收记录](docs/TEST_PLAN.md#agent-stage-b-真实-qq-人工验收)

## 当前限制

模拟命令行客户端只处理测试私聊的 `send_msg`，每轮输入使用独立的 `user_id` 来区分当前回复和迟到回复。Agent 连续对话的自动化验收由 OneBot 集成测试复用同一身份。猜拳以一条指令结算一局。模拟客户端固定身份、游戏会话、猜数字、成语接龙及游戏集成验收属于暂停的游戏 Stage C～F 规划。

详细记录见 [版本需求](docs/PRD_v0.0.2.md)、[设计](docs/DESIGN.md)、[开发进度](docs/PROGRESS.md)和[测试计划](docs/TEST_PLAN.md)。
