# 设计

## 启动与消息路径

`uv run --locked nb run` 读取 `pyproject.toml` 中的 Adapter 和插件目录配置。FastAPI 驱动接收 LLBot 或模拟客户端发起的 OneBot V11 反向 WebSocket 连接。Adapter 将消息事件交给 NoneBot2 分发，Matcher 调用对应的异步 Handler。回复沿同一连接通过 `send_msg` 发送，OneBot 客户端返回 API 回执。

LLBot Auth Token 已通过人工审核，真实 QQ 已登录。服务端联调记录覆盖反向 WebSocket 建连、真实 QQ 私聊事件接收和 `/hello`、`/time` 的处理与 `send_msg` API 调用。手机端的验收标准是实际看到回复，用户实际操作的原有功能补充验收已通过。[封版验收记录](TEST_PLAN.md#agent-stage-b-真实-qq-人工验收)

## 已实现的插件

- `plugins/hello.py` 继续注册 `/hello`。
- `plugins/basic.py` 提供 `/help`、`/time`、`/echo` 和 `/status`。帮助内容与实际指令列表同步维护。
- `/echo` 用 `CommandArg` 获取参数，沿用去除首尾空白的行为。回复使用 OneBot 文本段，确保 CQ 码样式的输入按原样显示。
- `/status` 在驱动启动时记录单调时钟，时长按整秒显示。本机日期时间由标准库 `datetime` 获取。

Stage A 的五个娱乐插件和 Stage B 的猜拳插件由 `plugins/` 自动加载。它们用原生 `on_command` 注册 Matcher，使用现有 `COMMAND_START`、优先级 `10`、`block=True` 和 `CommandArg`。Matcher 通过规则过滤发送者与机器人相同的事件，并要求命令与参数之间有空白，以免 `/猜拳王` 等未知命令触发回复。Handler 负责读取参数和发送回复，业务规则可直接测试。

| 插件 | 业务设计 |
| --- | --- |
| `luck.py` | 用 `ZoneInfo("Asia/Shanghai")` 获取当地日期，以日期和 OneBot 用户 ID 计算 SHA-256，再将结果映射到 0～100。称号、评价及宜忌均取决于确定性分值，群号及进程状态均不参与计算。 |
| `dice.py` | 将规格解析为数量和面数并检查 1～10 颗及 2～100 面的限制。逐颗生成均匀随机点数，保留各颗结果求和。 |
| `coin.py` | 每次以相同概率返回正面或反面，独立抽样。 |
| `choose.py` | 竖线优先分隔，其余输入按空白分隔。修剪并去除空值及重复值后校验长度和数量，抽样结果以 OneBot 文本段回复。 |
| `moyu.py` | 通过插件文件位置定位 `resources/moyu.json`。驱动启动时加载四个类别的 52 条语录，验证条数、字段、唯一性和内容后保存为不可变集合。资源错误会使启动失败并报告原因。 |
| `rps.py` | 清理参数首尾空白并校验单个手势。合法手势触发一次标准库随机抽样，随机函数只接收固定的三种手势，不依赖玩家出拳。规则函数按双方手势判定胜、负或平，格式化函数据此渲染双方手势和结果。该指令在私聊和群聊均即时结算。 |

`plugins/agent.py` 提供显式 `/agent` 命令。它使用与娱乐指令一致的 Matcher 优先级、阻断及参数空白规则，将纯文本任务交给平台无关的 Agent Service，并向原始会话发送纯文本回复。v0.0.3 的短期会话按发起人隔离，桥接端确认投递后保存正常完成的对话轮次。`/agent --reset` 清空发起人的当前会话。[Agent Stage C 设计](DESIGN_AGENT.md#agent-stage-c-会话管理) · [真实 QQ 验收](TEST_PLAN.md#agent-stage-c-真实-qq-人工验收)

`plugins/social.py` 的 D1 群消息感知使用优先级 `20` 和 `block=False`。优先级 `10` 的固定指令和 `/agent` 继续走原有路径。`chatbot.onebot.Adapter` 继承 OneBot V11 的连接与事件解析，允许群里的普通引用消息直接进入 NoneBot 分发，因此无需查找引用原文。[D1 设计](DESIGN_AGENT.md#agent-stage-d1-消息感知)

D2 从同一个感知 handler 获取 D1 已接受的 `NormalizedMessage`。启用时，handler 将授权群的消息交给平台无关的群上下文管理器，在内存追加和清理窗口。[D2 设计](DESIGN_AGENT.md#agent-stage-d2-群聊上下文)

D3 继续使用该感知 handler。在 D2 追加成功且通过独立外部传输授权后，平台无关的唤醒策略才可把结构化 @ 或可信引用送入与 `/agent` 共用的 Agent Service。群聊普通事件仍读取 `original_message`，普通引用沿用 D1 跳过 `get_msg` 的处理。OneBot V11 WebSocket 回执经 `status=ok`、整数 `retcode=0` 与整数 `message_id` 校验后用于登记。显式命令的优先级与模型上下文沿用原有路径。[D3 设计](DESIGN_AGENT.md#agent-stage-d3-自然唤醒)

娱乐功能仅使用当前消息、本地时间、随机逻辑和静态语录，无需持久化。测试使用固定日期或可控的随机来源验证规则，并通过独立进程验证真实的本地 WebSocket 收发。

## 模拟客户端

`tests/mock_onebot.py` 分别处理私聊事件构造、消息段显示、WebSocket 往返和终端交互。每个事件和模拟 API 回执使用递增的消息 ID，API 回执原样带回请求的 `echo`。`echo` 用于匹配 API 请求与回执。基础指令发出的 `send_msg` 请求没有触发事件 ID。

交互模式的回复等待按轮次计时。一轮无回复时，终端提示后继续读取输入，WebSocket 连接保持打开。单次命令模式仍将回复超时作为失败。

同一连接上的每条交互输入使用独立的模拟 `user_id`。OneBot V11 Adapter 将私聊发送者的 ID 带入 `send_msg` 的收件人字段，客户端据此找到对应轮次。客户端在等待输入时继续接收 API 请求，回执照常发送。只有当前轮次的回复会显示为 `Bot>`，已结束轮次的回复在发出回执后丢弃。

每轮更换 `user_id` 使现有客户端适合验证单轮指令。验证同一用户跨轮次的行为时，使用集成测试直接发送指定用户 ID 的事件。现有命令行客户端只支持私聊，群聊由集成测试构造事件验证。

对于可识别但无法模拟的 API 请求，客户端返回带原 `echo` 的失败回执，并报告 API 调用错误。无法识别为 API 请求的消息按协议错误报告。WebSocket 异常有独立的连接提示。

## 测试隔离

集成测试从临时工作目录初始化独立的 NoneBot2 进程，再加载项目插件。Uvicorn 由系统分配端口，pytest 读取监听就绪日志后建立连接。测试结束时只关闭该测试进程。

## Stage C～F 设计规划

游戏 Stage C～F 暂停。Agent 的模型客户端、工具注册、执行循环、预算、QQ 接入及短期会话在 Agent 文档中维护。[Agent 技术设计](DESIGN_AGENT.md)

- Stage C 计划在独立的 `game_engine` 包中使用 `(bot_id, chat_type, group_id, user_id)` 管理内存会话。会话操作需原子化，同一键最多一个进行中的游戏。用单调时钟实现惰性过期，限制会话总量，合法操作才刷新活跃时间。状态更新在发起网络调用前完成。
- Stage C 计划为模拟客户端添加固定身份模式。固定身份复用收件人 ID，同一身份下的 API 请求会持续接收、确认并显示。`echo` 仍用于匹配 OneBot API 请求和回执。原有独立身份模式仍按收件人区分轮次并确认迟到回复。
- Stage D 计划将猜数字的目标值、剩余次数及已猜集合放在会话中。重复开始返回当前游戏信息。胜负、退出及超时清理会话。
- Stage E 计划使用本地四字成语集及首字索引。会话跟踪接龙尾字、已用词和得分。外部词库须经许可核验，固定来源与版本。
- Stage D 和 E 的明确命令按优先级 `10` 处理。私聊快捷输入计划按优先级 `20` 处理，用规则过滤自身消息、命令前缀、会话类型及输入形式，且仅在实际处理时阻断后续传播。
- Stage F 计划通过独立进程和临时环回端口完成八条娱乐与游戏指令、会话并发及隔离、模拟客户端和 v0.0.1 全量回归。真实 QQ 收发另行人工验收。

详细规则及阶段边界见 [v0.0.2 版本需求](PRD_v0.0.2.md)。
