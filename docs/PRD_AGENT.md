# QQ 机器人 ReAct Agent 需求

## 当前范围

现有 QQ 机器人已实现游戏 Stage A 的五条娱乐指令及 Stage B 的单局猜拳。游戏 Stage C～F 暂停。Agent Stage A 和 Stage B 均已完成并由用户确认验收通过。Stage A 交付 LLM 客户端、工具注册、执行循环和预算。Stage B 交付 QQ 接入及业务工具。[原游戏需求](PRD_v0.0.2.md)

## Agent Stage A ReAct Core

- 复用异步 OpenAI 兼容客户端及其配置，支持注入模型替身。核心使用 Python 自行实现，调用 OpenAI SDK 的 Function Calling 接口。
- 注册工具及其参数 schema，按单次运行绑定允许使用的工具。执行前校验工具名、授权、JSON 和参数约束。回传结构化结果并保留真实的失败状态。内置无副作用的整数加法用于验证闭环。
- 保存模型的 assistant 工具调用消息，按原顺序执行其中的调用，使用对应的 `tool_call_id` 回填 tool 消息并继续调用模型。结果区分完成、失败、超时和预算耗尽。
- 独立限制模型调用次数、工具尝试次数和总时长，并限制单个工具的运行时间。预算默认值依次为 8 次、12 次、60 秒和 10 秒。工具失败计入尝试次数。调用方取消时传播取消异常。
- 日志限于状态、调用计数、受控的工具标识、工具结果状态、耗时和终止原因。QQ 平台适配由 Agent Stage B 交付。会话及长期记忆、主动发言和独立规划、后台调度与技能管理属于后续工作。

## Agent Stage B QQ 接入

- 私聊和群聊通过显式 `/agent` 发起独立请求，回复送回原会话。普通消息保持静默。
- 接入五个受校验的工具，实施同会话及全局并发限制。日志记录执行和投递状态。

## 验收

使用模型替身和内存模拟传输离线验证配置、消息协议、顺序执行、授权及参数约束、状态隔离、异常、超时、预算和取消。运行全部已有测试，核验插件及 OneBot V11 收发。用户已确认 MiniMax-M3.1-Flash 的单次 Function Calling、多轮 ReAct 联调、本地 OneBot 模拟客户端及真实 QQ 人工验收。真实 QQ 人工验收共 21/21 项通过。[Agent 设计](DESIGN_AGENT.md) · [Stage A 验收](TEST_PLAN.md#agent-stage-a-react-core-验收) · [Stage B 人工验收](TEST_PLAN.md#agent-stage-b-真实-qq-人工验收)
