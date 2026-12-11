# xiaore-chatbot 项目架构图

本页展示 v0.0.5 的 QQ 入站、任务分发、社交决策和出站回执。图中离线预览对应 P5.2-A。运行时可按授权群启用自适应时序和软预算，P5.3 在严格复核旁采集只读时效影子。 [运行时设计](DESIGN_AGENT.md#v005-p52-自适应参与策略) · [时效设计](DESIGN_P5.3.md)

![xiaore-chatbot 项目架构图](architecture.svg)

## 主要边界

| 路径 | 处理规则 |
| --- | --- |
| 固定指令 | NoneBot Matcher 调用本地业务函数，结果经 OneBot 发送。 |
| Agent 任务 | 私聊纯文本和群内真实 @ 可以触发任务。自然 @ 可先经 D4 攒批。启用内存队列后同群任务有序等待，跨群仍可并行。会话历史按发起用户隔离，并在成功投递后提交。 |
| 群聊社交 | D1/D2 负责授权感知和有界群上下文。开放求助、接话和普通批次分别准入。Active 回复在生成与投递前复核快照、权限、时效和额度。普通 P3 投递确认后，可按独立授权创建 P4 窗口。 |
| 离线分析 | P5.1 分析结构化脱敏事件。P5.2-A 用本地模拟比较自适应策略与固定策略。 |

## Mermaid 可编辑版本

```mermaid
flowchart TB
    QQ["QQ 群聊与私聊"] <-->|事件与回复| LLBot["LLBot"]
    LLBot <-->|OneBot V11 反向 WebSocket| Adapter["OneBot V11 Adapter"]
    Adapter --> Matcher["NoneBot2 Matcher / Handler"]

    subgraph Fixed["固定指令"]
        ContextCommands["基础、娱乐、猜拳"] --> Business["本地业务函数与静态资源"]
    end

    subgraph Agent["Agent 任务"]
        Explicit["私聊纯文本、群内真实 @ /agent"] --> Queue["AgentService 与可选内存队列"]
        Wake["D3 授权唤醒 / D4 攒批"] --> Queue
        Queue --> ReAct["手写 ReAct 与执行预算"]
        ReAct <-->|会话上下文| History["按群与用户隔离的历史"]
        ReAct <-->|工具调用| Tools["工具注册表与本地业务"]
    end

    subgraph Social["群聊社交"]
        Perception["D1 授权、标准化与去重"] --> Context["D2 有界群上下文"]
        Context --> Legacy["D5 开放求助门控"]
        Context --> P1["P1 普通群聊批次"]
        Context --> P4["P4 接话窗口与续文门控"]
        P1 -->|off| Local["仅本地候选"]
        P1 -->|Shadow 或 Active| Decision["社交分类"]
        Legacy -->|按授权准入| Decision
        P4 -->|合格续文| Decision
        Decision -->|Shadow 或 silent| Observe["记录分类结果"]
        Decision -->|Active respond| Action["Action Gate 与回复生成"]
        Action --> Guard["Delivery Guard 与发送记账"]
    end

    Matcher --> ContextCommands
    Matcher --> Explicit
    Matcher --> Perception
    Context -.->|自然 @ 的任务上下文| Wake
    Business --> Send["统一 QQ 出站与回执"]
    ReAct --> Send
    Guard --> Send
    Send -->|回复经 Adapter 发给 LLBot| Adapter
    Send -.->|Agent 确认后提交历史| History
    Send -.->|P3 确认可建窗，P4 确认可更新| P4

    Model["MiniMax 模型端点"]
    ReAct <-->|Agent 客户端| Model
    Decision <-->|分类客户端| Model
    Action <-->|生成客户端| Model

    ReAct -.->|Agent 运行与投递日志| AgentLog["Agent 日志"]
    P1 -.-> Telemetry["P5.1 social_participation 脱敏事件"]
    Decision -.-> Telemetry
    Guard -.-> Telemetry
    Observe -.-> Telemetry
    Telemetry --> Analyze["social_analysis 离线分析"]

    subgraph Offline["P5.2-A 仅离线预览"]
        Samples["合成时间序列"] --> Simulate["活跃度、档位、时机与预算模拟"]
        Simulate --> Compare["固定策略与实验策略对照"]
    end

    classDef entry fill:#edf3fb,stroke:#819ec4,color:#14243d
    classDef agent fill:#eaf1ff,stroke:#7d9ada,color:#14243d
    classDef social fill:#e6f5f0,stroke:#67a89a,color:#14243d
    classDef offline fill:#f4efff,stroke:#a58acb,color:#3d2c62
    class QQ,LLBot,Adapter,Matcher,ContextCommands,Business entry
    class Explicit,Wake,Queue,ReAct,History,Tools agent
    class Perception,Context,Legacy,P1,P4,Local,Decision,Observe,Action,Guard social
    class Samples,Simulate,Compare offline
```

[机器人设计](DESIGN.md) · [Agent 与社交技术设计](DESIGN_AGENT.md) · [测试计划](TEST_PLAN.md)
