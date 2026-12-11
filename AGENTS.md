# Chatbot 仓库协作指南

本文件适用于整个仓库。项目使用 Python 3.12+、uv、NoneBot2、OneBot V11 和 pytest。先核对 Git 工作区、暂存区与版本标签，再按当前任务范围修改。保留用户已有的改动。

## 项目入口与文档

- `plugins/` 包含 NoneBot 指令插件及 QQ 消息路由。`src/chatbot/agent/` 包含平台无关的 ReAct 引擎、模型客户端、工具、会话管理和服务层。
- `src/chatbot/entertainment.py` 提供固定指令与 Agent 工具共用的业务逻辑。`tests/mock_onebot.py` 是本地 OneBot 模拟客户端。
- [README](README.md) 记录安装、启动与指令用法。[Agent 需求](docs/PRD_AGENT.md)和[技术设计](docs/DESIGN_AGENT.md)记录功能契约。[机器人设计](docs/DESIGN.md)、[测试计划](docs/TEST_PLAN.md)、[开发进度](docs/PROGRESS.md)及[v0.0.4 版本说明](docs/RELEASE_v0.0.4.md)记录回归和验收边界。

## 实现约定

- Agent 启用时，私聊普通纯文本和 `/agent 任务` 共用当前私聊会话，`/agent --reset` 清空该会话。固定指令走原有插件，未知斜杠指令、非纯文本和自身消息不触发私聊 Agent。群聊 Agent 任务要求用 QQ 真正 @ 当前机器人。群里可用 `@机器人 /agent 任务`，配置了 D3 和传输授权后也可用 `@机器人 任务`。引用只提供随 @ 请求使用的上下文。普通群消息只有通过独立授权的主动社交流程才可触发普通文本回复。QQ 事件解析和回复投递放在插件层。
- 沿用现有 ReAct 引擎、工具注册表和预算控制。工具直接调用业务函数，校验参数，返回实际结果。
- 会话历史按平台、机器人、聊天类型、聊天和用户隔离。群内用户拥有各自历史，同群请求共享并发名额。只有正常完成且收到有效 OneBot 投递回执的轮次才写入历史。内部推理和工具轨迹留在当前轮次。
- 模型、供应商、运行依赖和项目版本以当前任务授权为准。发布时同步更新 `pyproject.toml` 和 `uv.lock` 中的项目版本，并核对依赖差异。

## 验证

优先使用模型替身、内存传输、可控时钟和本地 OneBot 模拟测试。Agent 专项与全量验证从仓库根目录运行。

```sh
uv lock --check --offline --no-cache
uv run --locked pytest -v tests/test_agent_*.py
uv run --locked pytest -v
git diff --check
```

记录实际运行结果。真实 QQ 或供应商联调依据实际证据填写，用户人工确认和自动化结果分别记录。功能变更同步更新对应的使用说明、设计或测试记录。

## 配置和发布

- 凭据保存在本地 `.env` 或进程环境中。`.env.example` 仅存放示例与默认值。提交前排查实际凭据、日志和临时文件。Agent 日志省略对话正文、隐藏推理及凭据。
- QQ 插件在项目 `.env` 定义 `AGENT_ENABLED` 时从该文件成套读取模型配置。会话配置仍以进程环境为优先。NoneBot 在插件加载前可能将凭据写入 DEBUG 配置日志。使用真实凭据启动时运行 `LOG_LEVEL=INFO uv run --locked nb run`。
- 仅在任务明确授权时执行提交、打标签或推送。封版前核对项目版本、锁文件版本、实际安装版本、工作区、暂存区和标签。确认发布模板中的社交模式为 `off`，实际 `.env` 由 Git 忽略。保留 Shadow 和 Active 的真实 QQ 专项验收及 MiniMax 社交质量评估状态。
