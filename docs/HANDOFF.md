# xiaore-chatbot 项目交接

## 接续摘要

这是一个个人 QQ 机器人，使用 Python 3.12+、uv、NoneBot2、OneBot V11 和 pytest，真实 QQ 通过 LLBot 接入。项目已有基础与娱乐指令、单局猜拳和手写 ReAct Agent。Agent 支持私聊自然文本及 `/agent`，群内明确 Agent 任务要求真正 @ 当前机器人。普通群聊则走独立授权、限频和投递复核的社交流程。

**v0.0.5 范围已冻结，综合真实 QQ 人工验收通过。** 机器归档可验证历史 Stage E 计数、严格拒绝，以及综合隔离实例启动与恢复。人工确认对应的成功候选链路仍缺日志。生产继续严格复核，P5.3 只读影子默认关闭，原 Stage D2 主动 KEEP 和有限 RECHECK 延期。 [发布说明](RELEASE_v0.0.5.md) · [综合归档](TEST_PLAN.md#v005-综合真实-qq-归档)

## 已完成的工作

| 阶段 | 状态 |
| --- | --- |
| v0.0.4 稳定基线 | 交付手写 Agent、工具注册与执行预算、QQ 路由、会话隔离，以及 D1～D5.3 群消息感知、上下文、自然唤醒、攒批与社交决策。用户已确认真实 QQ 的 @ 回复和基础链路体验，逐项 Shadow、Active 和 MiniMax 社交质量验收待补。 |
| v0.0.5 P0～P2 | 完成本地基线、普通群聊本地观察和独立授权的 Shadow 分类。`off` 与 `shadow` 授权对照通过。 |
| P3～P4 | 普通主动回复和自然接话均有 OneBot 桥接确认及用户确认显示。第二轮索引覆盖接话资格拒绝和窗口到期。隔离 Active 补测覆盖共享额度耗尽后拒绝接话。 |
| P5.1 | 三轮真实测试已有 11 个候选终态汇总及用户提供的第二轮事件索引。本地逐事件复核与可核验的参与率分母仍待原日志。 |
| P5.2-A | 完成活跃度计量、参与档位、时机策略和硬额度组合。离线模拟覆盖 11 个合成时间序列。48 次真实 MiniMax 分类档位对照已归档，预览默认关闭，生产继续使用固定参数。 |
| P5.3 Stage A～B | 完成现行复核审计、真实证据复盘、纯离线变更链和时效评估。Stage B 接受可信、连续的变化证据，一次重判建议保留原候选、截止和额度约束。 |
| P5.3 Stage C | 默认关闭的只读影子评估，D2 可提供有界本地证据。平台完整性仍未知，生产原严格行为保持。 |

封版全量 **2135 项通过，0 失败、0 跳过**，原 2135 个测试节点全部保留。项目声明、锁文件和当前安装包均为 0.0.5。 [封版检查](TEST_PLAN.md#封版前回归清单)

已有 Agent 任务工具权限和 QQ 出站熔断的本地回归。停止实际 LLBot 或切断网络的部署验收仍待执行。

## 仓库与迁移边界

- `main`、本地 `origin/main` 和 `v0.0.4` 解引用均为 `768c48f`。封版候选版本为 0.0.5，Git 发布由用户人工执行。
- Stage D 开发前有 **36 个已跟踪工作区修改、47 个未跟踪条目**，暂存区为空。P1～P5.2-B 的开发成果保留在该工作区。换环境时需连接原工作区，或另行传递经过筛选的源码与测试。
- 本文件可直接上传到 ChatGPT。若新对话仅收到本文件，可梳理验收或解读后续提供的日志。代码检查和测试需要接入实际工作区。上传资料只包含获准的源码和脱敏证据，真实 `.env`、账号、群号、群聊正文及原始日志留在本地。

## 未解决的问题

综合人工验收通过对应的成功段原始日志仍缺，待有证据时补录候选关联、实际调用、投递与供应商用量。QQ 平台连续性、撤回覆盖和断线补偿仍缺证。 [综合归档](TEST_PLAN.md#v005-综合真实-qq-归档)

## 后续工作顺序

1. **复用历史证据。** 原三轮日志由用户保留在 ChatGPT 会话中。测试计划记录第二轮时间窗及用户提供的序号索引，本地尚未独立复核原事件流。沿用两次桥接确认、六项用户确认和已经定位的 Active 事件。 [历史索引](TEST_PLAN.md#p52-a-历史日志复核)
2. **归档本轮三项补测。** 复用 12-09 的 P1 负例和 12-10 的 P1 正例、P2 及隔离 Active 实际记录。 [脱敏证据](evidence/p52-b-admission-live.jsonl)
3. **核对综合证据。** 已归档当前可查综合日志和人工确认。取得成功段原始日志后可离线提取脱敏事件。 [综合归档](TEST_PLAN.md#v005-综合真实-qq-归档)
4. **人工发布。** 按发布说明核对候选文件，保留主动时效策略为后续版本待办。 [发布说明](RELEASE_v0.0.5.md)

继续遵守仓库 [协作指南](../AGENTS.md)。使用纯手写 Agent 核心，涉及明确任务、D4 攒批、旧求助授权、快照时效、OneBot 完整回执和发送记账的行为沿用现行契约。真实配置、实例启停、付费模型调用、真实 QQ 发信和 Git 提交、标签或推送由用户明确授权。

## 入口与复现

| 用途 | 路径 |
| --- | --- |
| 实现和配置 | [README](../README.md)、[Agent 需求](PRD_AGENT.md)、[技术设计](DESIGN_AGENT.md) |
| 验收及历史 | [测试计划](TEST_PLAN.md)、[开发进度](PROGRESS.md)、[v0.0.5 发布说明](RELEASE_v0.0.5.md) |
| QQ 路由与 Agent | `plugins/social.py`、`plugins/agent.py`、`src/chatbot/agent/` |
| 脱敏观测与离线诊断 | `src/chatbot/social_telemetry.py`、`src/chatbot/social_analysis.py` |
| 活跃度、预览与合成回放 | `src/chatbot/social_activity.py`、`src/chatbot/social_policy.py`、`src/chatbot/social_policy_simulation.py` |

```fish
# 在仓库根目录验证或复现
uv lock --check --offline --no-cache
uv run --locked --offline --no-cache pytest -v
git diff --check
uv run --locked --offline --no-cache python -m chatbot.social_policy_simulation --profile balanced

# 仅在收到明确提供的脱敏日志之后运行，替换为实际文件路径
uv run --locked --offline --no-cache python -m chatbot.social_analysis /path/to/redacted-social.log
```

上传到新对话时，可以附上这句话。

> v0.0.5 已封版并等待人工发布。综合真实 QQ 人工验收通过，候选级机器证据缺口见测试计划。
