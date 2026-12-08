# Agent 技术设计

## Agent Stage A ReAct Core

Agent 代码位于 `src/chatbot/agent/`，可由普通 Python 进程调用。现有 QQ 指令沿用 `plugins/` 和 OneBot V11 消息路径。依据 `Bot_SOCIAL_AGENT_CONTEXT_HANDOFF.md` 中的 Krypton 架构交接，本阶段采用平台无关的 ReAct 循环、每次运行的工具绑定、独立的预算及调用回执。核心直接使用现有 OpenAI SDK 适配器。

| 模块 | 职责 |
| --- | --- |
| `config.py` | 从环境变量及现有 dotenv 文件读取 Agent 配置，校验启用条件。 |
| `llm_client.py` | 定义客户端接口和响应数据模型，适配异步 Chat Completions 调用。 |
| `errors.py` | 定义配置、连接、超时、认证或权限、限流、请求、服务端及响应结构错误。 |
| `tool_registry.py` | 注册、查找、声明和执行异步工具，校验参数与本次运行的授权。 |
| `tools.py` | 提供无副作用的整数加法工具 `add`。 |
| `budget.py` | 定义模型调用、工具尝试、总时长和单工具时长的默认限制。 |
| `react.py` | 驱动模型调用、工具结果回填和终止，返回结构化运行结果。 |

## 配置

`AgentConfig.from_env()` 默认读取当前目录的 `.env`，进程环境中的同名变量优先。调用方可传入环境字典、指定文件，或用 `env_file=None` 只读环境变量。读取配置时关闭 dotenv 变量插值，并去除配置值首尾空白。沿用项目已有的 `python-dotenv` 直接依赖。

QQ 插件启用 `prefer_file_model`。项目 `.env` 定义 `AGENT_ENABLED` 时，启用开关、密钥、地址、模型、模型超时和重试使用该文件中的配置及默认值，避免混用终端中其他供应商的变量。`AGENT_SESSION_*` 仍按进程环境优先读取。仅通过进程环境部署时省略文件中的 `AGENT_ENABLED`。

| 变量 | 默认值与含义 |
| --- | --- |
| `AGENT_ENABLED` | `false`，显式启用客户端。 |
| `AGENT_API_KEY` | 空。启用时提供 API Key，配置字符串表示省略该值。 |
| `AGENT_BASE_URL` | 空。启用时填写服务的 HTTP 或 HTTPS API 根地址，支持本地及 IPv6 地址。路径按供应商要求填写，例如 `http://127.0.0.1:8000/v1`。SDK 在路径后追加 `chat/completions`，根地址不带用户凭据、查询参数或片段。 |
| `AGENT_MODEL` | 空。启用时填写供应商支持的模型标识。 |
| `AGENT_LLM_TIMEOUT` | `30`，有限的正数秒数。 |
| `AGENT_LLM_MAX_RETRIES` | `0`，SDK 可执行的额外尝试次数，为非负整数。 |

生产配置继续保存在本地 `.env` 或进程环境。已有忽略规则允许提交 `.env.example`，同时排除实际 `.env`。模板提供 MiniMax 国内平台的地址和模型示例，Agent 默认关闭，凭据留空。异常文字使用字段名、错误类别、固定消息和可用的 HTTP 状态码。

## 模型客户端请求及响应

`LLMClient` 约定两个异步方法，`chat(messages, tools=None)` 和 `aclose()`。`OpenAICompatibleClient` 使用锁定的 OpenAI Python SDK `3.65.0` 调用 `AsyncOpenAI.chat.completions.create()`。模型名来自配置，消息字典支持 Chat Completions 的 `system`、`user`、`assistant` 和 `tool` 角色。请求发送消息及非空工具定义的副本。首版使用非流式响应，其他可选模型参数由接口默认处理。[Chat Completions API](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [OpenAI Python SDK](https://github.com/openai/openai-python)

| 类型 | 字段 |
| --- | --- |
| `ToolCall` | `id`、`name`、`arguments`，参数保留为供应商返回的字符串。 |
| `TokenUsage` | `prompt_tokens`、`completion_tokens`、`total_tokens`。 |
| `LLMResponse` | `content`、`tool_calls`、`finish_reason`、`usage` 及可选的 `reasoning_content`。工具调用以原顺序保存，文本与用量可为空。 |

`LLMResponse.to_assistant_message()` 为后续模型请求重建 assistant 消息。工具调用使用 `{"id": "...", "type": "function", "function": {"name": "...", "arguments": "..."}}`。响应含字符串 `reasoning_content` 时原样回传，缺失时省略。引擎追加 `{"role": "tool", "tool_call_id": "...", "content": "..."}` 将执行结果与调用对应。空 `choices` 或无效的工具调用结构转换为响应结构错误。[MiniMax OpenAI 兼容协议](https://platform.minimax.cn/docs/api-reference/text-openai-api)

## 客户端关闭和失败处理

一次构造复用一个 SDK 传输连接池。由包装器创建的 SDK 随包装器关闭。注入的 SDK 由调用方所有，包装器使用共享传输的配置副本，关闭包装器后由调用方关闭注入资源。

项目异常暴露固定诊断文字、错误类别与适用的 HTTP 状态码。401 和 403 映射为认证或权限错误，429 映射为限流，5xx 映射为服务端错误。连接失败、超时、其他 HTTP 请求错误与响应结构错误分别处理。任务取消沿 asyncio 调用链传播。

Agent 请求的认证头使用 `AGENT_API_KEY`。SDK 和 HTTP 传输层的流量日志仅在本次 Agent 请求上下文中被过滤，避免输出服务端响应头等原始数据。SDK 异常转换后只保留项目错误，调用方可按类别和状态码记录诊断。

超时配置同时传给 SDK 和 `asyncio.timeout()`。前者设置网络请求超时，后者为一次 `chat()` 的异步请求设定总时限，SDK 重试也计入总时限。重试次数交由 SDK 控制。

## 工具注册与执行契约

使用 `ToolRegistry.register(name, description, arguments_model, handler)` 注册工具。参数模型继承 `ToolArguments`，异步 handler 接收校验后的参数对象。Pydantic 从同一参数模型生成工具 schema 和验证参数。参数按严格类型检查，拒绝额外字段及非有限数值。Pydantic 已锁定为 `2.14.4`，此阶段将它列为直接依赖以明确 schema 生成和校验的运行依赖。

注册表校验工具名并拒绝重复注册。模型只收到本次绑定的工具 schema。执行时再次检查工具是否存在和是否获准，再解析 JSON 对象、校验参数并调用 handler。成功结果序列化为 `{"ok": true, "result": ...}`，失败返回 `{"ok": false, "error": {"code": ..., "message": ...}}`。错误码区分无效名称、未知工具、未授权、非法 JSON、参数不符、执行异常和执行超时。`register_add_tool(registry)` 注册 `add`，接收整数 `a`、`b`，返回 `{"sum": a + b}`。

## 执行循环与预算

调用方构造 `ReActEngine(llm, registry)`，用 `await engine.run(messages, allowed_tools={"add"}, budget=TurnBudget())` 启动一次运行。`allowed_tools` 默认为空。各次运行使用独立的消息历史、计数和单调时钟截止时间。客户端连接的关闭由调用方负责。

1. 检查截止时间和模型调用预算，向模型发送本次消息及工具声明。
2. 校验模型响应。模型给出有效的最终文本且无工具调用时结束。拒绝空回复、截断、重复调用 ID 及不受支持的响应结构。
3. 将含工具调用的 assistant 消息加入历史，按模型给出的顺序校验和执行每个调用。每次尝试先计数，包括拒绝、参数错误和执行失败。
4. 把实际结果作为 JSON 字符串写入对应 `tool_call_id` 的 `tool` 消息。模型上下文包含完整的 assistant 与 tool 回执后开始下一次调用。单工具超时可作为失败结果回填，并由模型在剩余预算内继续处理。
5. 预算耗尽、达到总截止时间或发生模型错误时返回结构化结果。若一批工具调用途中已达预算，后续调用停止执行，本次历史随运行结束释放。取消异常沿调用链传播。

| `TurnBudget` 字段 | 默认值 | 约束 |
| --- | ---: | --- |
| `max_model_calls` | 8 次 | 每次调用 `LLMClient.chat()` 消耗一次。 |
| `max_tool_calls` | 12 次 | 每次工具尝试消耗一次。 |
| `total_timeout` | 60 秒 | 模型与工具共享单调时钟截止时间。 |
| `tool_timeout` | 10 秒 | 单个工具最多等待此时间与总剩余时间中的较小值。 |

客户端的请求超时与运行截止时间同时生效。SDK 重试计入本次调用的时长，`AGENT_LLM_MAX_RETRIES` 默认设为零。期限由 asyncio 的异步取消机制实施。工具 handler 应及时让出事件循环并传播取消。

运行结果提供 `status`、`reason`、`reply`、`model_calls`、`tool_calls` 和 `elapsed_seconds`，区分完成、失败、超时和预算耗尽。模型的最终文本是本次生成结果，工具执行状态以程序生成的工具回执为准。日志记录运行状态、模型和工具计数、工具结果状态、耗时及终止原因，省略消息正文、工具参数及原始返回数据、模型隐藏推理和认证信息。

## 验证范围

模型客户端测试使用 `httpx2` 内存传输，核心测试注入 `LLMClient` 替身。SDK 接入测试通过内存传输验证模型工具调用、执行、回填及 `reasoning_content` 续传。真实 MiniMax-M3.1-Flash 的文本回复和工具调用证据另行记录。业务工具属于 Agent Stage B。[Stage A 验收](TEST_PLAN.md#agent-stage-a-react-core-验收)

## Agent Stage B QQ 接入

本节记录 v0.0.2 的 QQ 接入基线。Stage C 在此基础上延长并发保护到投递结束，并增加跨回合历史。[Stage C 会话管理](#agent-stage-c-会话管理)

`plugins/agent.py` 通过 OneBot V11 接收私聊和群聊事件。Matcher 只接受显式 `/agent` 命令，要求命令与任务之间有空白，并过滤机器人自己的事件。Handler 对空参数和非文本参数返回用法，限制任务最多 2000 个字符。请求由独立的 `turn_id` 和会话键标识，按原事件单次调用 `bot.send`，以文本段发送最多 1500 个字符的终态回复。

`AgentService` 在单事件循环内先检查容量再登记当前任务，两步之间无异步等待点。会话键为机器人账号及会话类型、私聊用户或群号。全局最多三个在途推理，同一会话最多一个，群聊限额由群内用户共享。超限立即回复忙碌。每轮创建新的 system 和 user 消息，ReAct Engine 在本轮独立维护历史、工具回执、计数和截止时间。配置及无状态工具注册表按进程复用。固定指令仍走原有 Matcher 和业务逻辑。

推理返回、抛错或取消都会释放并发名额。插件启动时按配置创建模型客户端，关闭时停止接收推理，取消并等待在途任务收尾，再关闭客户端。推理取消沿调用链传播，取消的请求只记日志。OneBot 投递由插件负责，单次尝试后的回执、失败或取消均记录状态。OneBot API 成功回执表示桥接端接受，手机 QQ 的显示结果由用户在真实 QQ 人工验收中核对。[验收记录](TEST_PLAN.md#agent-stage-b-真实-qq-人工验收)

| 工具 | 参数和结果 |
| --- | --- |
| `add` | 复用 Stage A 加法执行函数。QQ 绑定要求两个绝对值至多 10¹² 的严格整数，返回和。 |
| `get_current_time` | 空对象。与 `/time` 共用服务器本机时间和日期格式。 |
| `roll_dice` | 数量 1～10，面数 2～100，默认 1d6。与 `/dice` 共用逐颗抽样函数，返回点数列表与总和。 |
| `flip_coin` | 空对象。与 `/coin` 共用两面等概率抽样，返回实际抽样一侧。 |
| `random_choice` | 2～20 个不同的非空字符串，去除首尾空白后每项至多 50 个字符。与 `/choose` 共用均匀抽样函数，返回原选项中的一项。 |

工具由 `ToolRegistry` 执行，QQ 实例限制原始参数 4096 个字符、序列化回执 1024 个字符。工具接收各自的结构化参数，固定指令继续使用各自的文本解析与输出格式。ReAct 保留 Stage A 的错误回填行为，模型可以在剩余预算内继续推理。如果这一轮最后返回文本但存在工具失败回执，服务以固定工具失败提示答复。预算耗尽、模型调用失败、推理超时和并发超限各使用独立提示。实际成功证据为程序记录的工具回执。

沿用 Stage A 默认预算与模型连接配置。Agent 日志在 `INFO` 下通过 NoneBot 输出，使用随机 `turn_id` 串起会话类型、模型和工具次数、逐工具执行状态、可用的供应商 Token 用量、耗时、终止原因和投递状态。会话类型与 `turn_id` 已足以关联一轮，Agent 日志省略具体 QQ 群号和用户 ID。启动时替换 NoneBot 的默认事件日志正文为通用事件提示。模型输入由固定系统提示、本条 `/agent` 纯文本任务和本轮 ReAct 消息组成，包含工具回执及供应商要求续传的本轮推理字段。

## Agent Stage C 会话管理

### 数据与隔离

`session.py` 管理进程内的会话状态。会话键 `SessionKey` 包含 `platform`、`bot_id`、`chat_type`、`chat_id` 和 `user_id`。QQ 私聊以对方账号作为聊天标识和用户标识，群聊以群号作为聊天标识，并保留发起人的用户标识。平台、机器人、聊天类型、群号或用户任一维度不同，历史均独立。

`ConversationHistory` 以不可变快照向调用方提供成对的用户正文和最终助手回复。会话条目同时维护执行保护和空闲时间。会话空闲从请求释放时起算。会话管理器在处理访问或清空时依单调时钟清理空闲过期条目。到达容量上限时淘汰最早进入空闲状态的会话，全部会话均在执行时立即拒绝新会话。执行中的条目受到保护。进程重启后从空缓存开始。

| 配置 | 默认值 | 验证 |
| --- | ---: | --- |
| `AGENT_SESSION_MAX_TURNS` | 8 | 正整数 |
| `AGENT_SESSION_MAX_CHARS` | 12000 | 正整数 |
| `AGENT_SESSION_IDLE_TIMEOUT` | 1800 秒 | 有限正数 |
| `AGENT_SESSION_MAX_SESSIONS` | 256 | 正整数 |

环境变量优先于本地 `.env`。历史字符数按用户正文和实际发送的助手文本合计，系统提示和本次任务由上下文构建另行加入。裁剪始终保留符合两项上限的最新连续完整轮次。若最新一轮本身超过字符上限，裁剪结果为空。

### 上下文与投递

1. `AgentService` 先核对进程全局及聊天并发名额，以会话键获取受保护的历史快照。并发的聊天粒度与历史粒度分别计算。每个群仍共用一个请求名额，每个机器人账号下的每个私聊也各有一个名额。全局最多三个请求。
2. 为本轮新建模型消息列表，依次放入原系统提示、快照中按时间排列的用户和助手消息、当前用户任务。历史消息保留原角色，当前任务只写入一次。任务长度上限维持 2000 字符，最终投递文本上限维持 1500 字符。
3. 现有 ReAct Engine 执行当前回合，并继续在本次运行内部维护 `tool_calls`、`tool_call_id`、模型 `reasoning_content` 和工具回执。引擎的模型和工具预算沿用 Stage A，等待 QQ 回执的时间独立于推理时限。
4. 插件按原事件尝试发送一次，收到 OneBot 成功发送返回的整数 `message_id` 时向服务确认结果。只有正常完成、工具未报错且桥接端确认投递成功的回复才能写入历史。服务以完整的用户和助手消息对提交，需要时按轮裁剪。模型异常、超时、预算耗尽、请求取消、桥接端失败或未确认时跳过历史提交。
5. 在投递回执处理及历史提交结束后释放会话保护和并发名额。槽位检查、会话预留和同步提交在单事件循环中执行。等待期间到达的冲突请求立即获得忙碌提示。结束或取消都会释放资源。

投递成功表示桥接端接受消息，手机端是否显示由真实 QQ 验收核对。日志使用 `turn_id` 关联 `agent_session` 会话事件、`agent_history` 历史提交和裁剪状态、上下文计数及投递结果，包含历史轮数、字符数和缓存会话数量。日志中省略正文、推理内容及敏感信息。普通群消息不进入 Agent 上下文。

`/agent --reset` 只在去掉首尾空白后的纯文本参数精确匹配时清空历史。清空只作用于发起人的当前会话，空会话也可安全清理。目标会话从推理到投递期间均受保护，清空同一活跃会话会收到忙碌提示。清空动作在单事件循环中同步完成，不调用模型。

以上会话机制随 v0.0.3 封版。用户在真实 QQ 核对了连续对话、跨请求加法、会话隔离、清空、并发保护及终端日志。[真实 QQ 验收记录](TEST_PLAN.md#agent-stage-c-真实-qq-人工验收)

## Agent Stage D1 消息感知

`chatbot.perception.NormalizedMessage` 是不可变的瞬时消息值，独立于 NoneBot 和 OneBot。OneBot 转换器读取 `event.original_message`，因为适配器可能从当前消息中移除或合并片段。转换按原顺序拼接文本并按 Unicode 字符截断，保留正文的空格和换行。结构化 `at` 与 `reply` 片段提供提及目标和引用 ID。文本段内形似 CQ 码的字符仍是正文。

| 字段 | 数据契约 |
| --- | --- |
| `platform`、`bot_id` | 平台名和连接的机器人账号，QQ 平台名为 `qq` |
| `chat_type`、`chat_id`、`sender_id` | 私聊或群聊、会话 ID、发件人 ID。私聊的会话 ID 为对方账号 |
| `message_id`、`timestamp` | 原平台消息 ID 和 Unix 秒时间戳 |
| `text` | 截断后的纯文本。无文本时为空字符串 |
| `mentions` | 按首次出现顺序去重的账号字符串，群体提及标为 `all` |
| `reply_to` | 第一个有效的结构化引用 ID，缺失时为 `None` |
| `segment_types` | 原始片段类别，保留顺序及重复项。未识别类型标为 `unknown` |

感知 matcher 在固定指令之后执行，优先级为 `20`，`block=False`。它检查白名单、连接账号与事件账号一致性、发送者以及命令前缀。除 NoneBot 配置的前缀外，显式保留 `/` 指令空间，包含无法匹配的指令变体。D1 只处理入站白名单群事件。OneBot 适配器通常在分发前用 `get_msg` 查询引用。子类仅对白名单内通过过滤的普通引用消息直接交给 NoneBot，使用入站片段中的引用 ID。其他事件沿用原适配路径。

去重键由平台、机器人账号、聊天类型、聊天 ID 和消息 ID 组成。检查和登记在同一事件循环同步完成，有效期从首次接受起按单调时钟计时。到期时惰性删除，满容量时淘汰最早条目。D1 缓存只持有标识与到期时间，D2 启用后可接收通过去重的标准化消息。[Stage D 路线](PRD_AGENT.md#agent-stage-d-路线)

| 配置 | 默认 | 校验 |
| --- | ---: | --- |
| `SOCIAL_ENABLED` | `false` | 布尔值 |
| `SOCIAL_GROUP_ALLOWLIST` | 空 | 英文逗号分隔的正整数群号，空表拒绝全部群 |
| `SOCIAL_MAX_MESSAGE_CHARS` | 2000 | 1～20000 的整数 |
| `SOCIAL_DEDUP_TTL` | 300 | 大于 0 且不超过 86400 的有限秒数 |
| `SOCIAL_DEDUP_MAX_ENTRIES` | 4096 | 1～65536 的整数 |

本地 `.env` 显式声明 `SOCIAL_ENABLED` 时成套使用文件内设置。否则按进程环境优先读取。配置无效时只输出字段诊断，感知保持关闭。使用默认 `INFO` 日志时，感知记录进程内加盐的会话标识、安全片段类别、截断后文本字符数、提及机器人、是否含引用、去重状态及缓存数量。NoneBot 的分发日志与 OneBot 解析失败日志在输出前脱敏。NoneBot 在插件启动之前的 DEBUG 配置日志可输出凭据，真实 QQ 环境使用 `LOG_LEVEL=INFO`。

## Agent Stage D2 群聊上下文

`GroupContextManager` 在单一事件循环内同步管理多个群窗口。`GroupKey` 由平台、机器人账号和群 ID 组成。同群窗口保留原有 `NormalizedMessage` 中的发送者身份，按管理器接收顺序排列。平台时间戳作为消息字段保存，窗口排序和过期均使用本地接收语义。

D1 感知 handler 在现有过滤和去重通过后，将可接受的标准消息追加到 D2。管理器以群内窗口已有的消息 ID 防止二次写入。即使 D1 去重记录已到期或被逐出，仍在群窗口内的 ID 也不会再次写入。所有引用和快照操作都从当前群窗口读取，D2 不访问 Stage C 的用户会话缓存。

| 配置 | 默认值 | 校验 |
| --- | ---: | --- |
| `SOCIAL_CONTEXT_ENABLED` | `false` | 布尔值 |
| `SOCIAL_CONTEXT_MAX_MESSAGES` | 30 | 1～256 的整数 |
| `SOCIAL_CONTEXT_MAX_CHARS` | 12000 | 1～120000 的整数，限制单群消息正文总字符数 |
| `SOCIAL_CONTEXT_MESSAGE_TTL` | 600 秒 | 大于 0 且不超过 86400 的有限秒数 |
| `SOCIAL_CONTEXT_MAX_GROUPS` | 64 | 1～256 的整数 |

本地 `.env` 显式定义 `SOCIAL_ENABLED` 时，D1 和 D2 成套从该文件读取。如果文件只定义 `SOCIAL_CONTEXT_ENABLED`，D2 设置成套从文件读取，D1 设置仍可从进程环境读取。D2 开关、D1 启用、有效群白名单及消息通过 D1 过滤是写入的必要条件。无效的 D2 设置会关闭上下文存储。

正文超过单条容量、提及多于 64 项、片段类别多于 128 项或元数据字段超限的消息会被拒绝。单条正文最多 20000 字符，且须满足单群字符上限。机器人 ID 和单个提及最多 64 字符，平台名和单个片段类别最多 32 字符，数值 ID 和时间戳限于 64 位有符号整数范围。消息数及正文字符数超出窗口限制时，从最早接收的消息起整条淘汰。群数达到上限时，淘汰最久未读取或追加的群。消息按单调时钟从写入起计时，读写时清理到期记录。启动后运行一项轻量的空闲清理任务，检查间隔随 TTL 变化，范围为 0.1～30 秒。关闭时取消并等待该任务结束，然后清空缓存。

读取返回包含 `GroupKey`、消息 tuple 和修订编号的不可变快照。追加、裁剪、过期及清理同步更新管理器，旧快照仍保留原状态。引用关联以同一快照中 `reply_to` 与消息 ID 的一跳匹配为准。目标缺失时保留原引用 ID 和未解析状态。结构化读取保留发送者、消息边界、时间、引用状态及片段类别。有界文本构建以 JSON Lines 保留在字符预算内的最新完整消息组。群消息属于不可信数据，本阶段只在内存提供读取能力。

群上下文日志复用 D1 的进程内加盐 `chat_ref`，记录创建、写入、拒绝、过期、清理和淘汰状态，以及缓存群数、消息数、正文字符数、过期数量、修订编号和引用状态。运行中省略正文、格式化上下文、原始群号和成员 ID。真实 QQ 环境保持 `LOG_LEVEL=INFO`。NoneBot 启动阶段的 DEBUG 配置日志风险仍然存在。[D2 人工验收](TEST_PLAN.md#agent-stage-d2-真实-qq-人工验收)

## Agent Stage D3 自然唤醒

### 路由和授权

D3 沿用 D1 的 `priority=20`、`block=False` 感知 matcher。它读取经过标准化的 `original_message`，在 D1 去重、D2 追加成功后才允许执行 Agent。D3 的有效群是 D1 本地感知名单与独立外部传输名单的交集。自动推理还要求 D1 和 D2 激活、D3 启用且 Agent 服务可用。无效 D3 配置关闭该阶段。普通群事件沿用 D1 跳过 `get_msg` 的路径。

`WakeupPolicy` 从 `NormalizedMessage` 和可信回复登记产生包含唤醒来源、原因和可选引用的不可变决定。当前机器人账号出现于结构化 `mentions` 时，可按 `mention` 启动。否则，只有 `reply_to` 指向同平台、同机器人、同群的登记记录时才按 `reply_to_bot` 启动。两种信号同时出现时按 `mention` 运行一轮，在引用规则启用且引用可信时携带该引用。其他情况返回 `none`。纯文本中的昵称或 CQ 样式字符串、@ 全体、@ 其他成员、未知引用和自身消息均无唤醒信号。当前任务去除首尾空白后为空、只有媒体或超过 2000 字符时保持静默。

### 模型上下文与投递

通过策略的请求提取同群 D2 不可变快照，以 JSON 把群聊历史数据、单独的当前任务及适用的已确认引用编码为一条用户消息。历史按接收顺序保留最新完整记录，当前消息从历史中排除。发送者和提及使用局部成员别名，群聊消息 ID 和引用目标使用局部消息别名。群聊数据没有系统角色，已有系统提示、工具授权和 ReAct 协议保持原状。事件原文、原始群号和媒体数据不进入该载荷。成员主动写进正文的账号或个人信息仍可能随文本送给 MiniMax。

群聊历史按配置限制条数和总正文字符数，JSON 用户载荷额外限制为 32 KiB。现有系统提示、发起人通过相同 `SessionKey` 取得的独立会话历史和 JSON 用户载荷共同组成首轮模型消息。首轮 `messages` 数组按紧凑 UTF-8 JSON 计量，最多 64 KiB，超限时从最早的完整用户历史轮次裁剪。显式 `/agent` 沿用原有输入构造。Stage C 历史只提交当前任务文本及最终回复。

D3 与 `/agent` 共用全局三个和每群一个的并发名额。从用户历史读取到投递完成一直保持原有保护。拒绝并发时返回一次忙碌提示，未建立等待队列。其他普通群消息可继续感知与追加，已经构建的请求使用原快照。自然唤醒与符合 D3 授权的群聊 `/agent` 验证 OneBot WebSocket 的 `status=ok`、整数 `retcode=0` 和整数 `message_id`，并用同一请求的回执确认投递。正常完成时，在仍受保护的同一轮内先提交 Stage C 历史，再登记已确认的回复。固定指令、失败、超时、取消和未确认回执不进入登记。

`BotMessageRegistry` 用 `GroupKey` 和消息 ID 隔离记录，保存来源、单调接收时间以及最多 500 个字符的引用文本。成功群聊 `/agent` 回复来源为 `agent`，自然唤醒回复来源为 `wakeup`。FIFO 容量和 TTL 也约束冲突标记。同一作用域内，无法唯一识别的重复回执 ID 保持不可引用，直至记录过期或被逐出。登记复用 D2 周期清理任务，服务关闭后一起释放。

### 配置和日志

| 配置 | 默认值 | 校验 |
| --- | ---: | --- |
| `SOCIAL_WAKEUP_ENABLED` | `false` | 布尔值 |
| `SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST` | 空 | 英文逗号分隔的正整数群号，空表禁止外部传输 |
| `SOCIAL_WAKEUP_MENTION`、`SOCIAL_WAKEUP_REPLY` | `true` | 各自独立的布尔值 |
| `SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES` | 20 | 1～100 的整数 |
| `SOCIAL_WAKEUP_MAX_CONTEXT_CHARS` | 8000 | 1～20000 的整数 |
| `SOCIAL_BOT_MESSAGE_TTL` | 600 秒 | 大于 0 且不超过 86400 的有限秒数 |
| `SOCIAL_BOT_MESSAGE_MAX_ENTRIES` | 4096 | 1～65536 的整数 |

本地 `.env` 显式定义 `SOCIAL_ENABLED` 时，D1～D3 成套从该文件读取。若未定义 `SOCIAL_ENABLED` 但显式定义 `SOCIAL_WAKEUP_ENABLED`，则 D3 开关、授权名单、上下文字段和回复登记配置按文件中的整组设置读取，D1、D2 仍沿用各自的优先级。

`social_wakeup` 记录 `turn_id`、加盐 `chat_ref`、唤醒来源、拒绝原因与快照修订编号。已派发请求的 `agent_social_input` 记录发送的群聊历史条数、字符数和序列化量。模型、工具、历史提交、投递和并发释放日志沿用同一 `turn_id`。`bot_message` 记录登记、冲突、过期和清除状态，不记录引用文本。真实 QQ 验收使用 `LOG_LEVEL=INFO`，因为 NoneBot 在插件启动之前的 DEBUG 配置日志仍可能输出凭据。[D3 人工验收](TEST_PLAN.md#agent-stage-d3-真实-qq-人工验收)
