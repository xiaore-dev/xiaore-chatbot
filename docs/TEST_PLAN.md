# 测试计划

## 已执行的自动化验证

使用 `uv run --locked pytest -v` 执行全量测试。Stage A 开发前通过 43 项。Stage A 复测和 Stage B 基线均通过 131 项，包括 86 项单元测试和 45 项集成测试。Stage B 复测通过 167 项，包括 109 项单元测试和 58 项集成测试。各次运行的失败和跳过均为 0。

| 范围 | 验收标准 |
| --- | --- |
| 基础指令 | `/hello` 返回原问候。`/help` 准确列出当前十二条已实现指令，含 `/猜拳` 和 `/agent`。`/time` 返回有效且格式正确的本机日期时间。`/echo` 返回中英文纯文本，空白参数显示用法。`/status` 返回状态、日期时间和非负运行时长。未知指令无回复。 |
| `/luck` | 固定日期和用户 ID 获得确定性结果。覆盖上海午夜、分段称号边界、相同用户在私聊和两个群聊的回复一致性，以及多余参数的用法提示。 |
| `/dice` | 覆盖默认规格、自定义规格、上下界及异常输入。可控随机源验证逐颗抽样，WebSocket 回复核验各骰点数及总和。 |
| `/coin` | 可控随机源验证两面都能返回及独立抽样。有多余参数时显示用法。 |
| `/choose` | 验证空白和竖线分隔、选项清理、上下界、非法输入及从去重后选项随机抽样。CQ 码样式的选项以纯文本返回。 |
| `/moyu` | 验证语录数据、随机选取与不同工作目录下的路径解析。缺失文件、无效 JSON、空集、字段异常及重复记录均须报错。 |
| Stage A 路由 | 使用真实本地 WebSocket 构造私聊及群聊事件，验证五条指令的正常输入和错误提示、`send_msg` 目标及 API 回执。机器人自身消息、普通消息及未知命令保持静默。 |
| `/猜拳` 单元测试 | 覆盖全部九种手势组合及胜、负、平局文案。检查三种合法手势、首尾空白、空参数、非法和多余参数。用可控随机源核验抽样范围及调用次数。 |
| `/猜拳` 集成测试 | 验证私聊和群聊的出拳及结果、空参数规则说明和非法输入提示，并覆盖群聊参数携带非文本消息段。机器人自身消息和未知指令保持静默。 |
| 模拟客户端 | 私聊事件能通过 OneBot V11 模型校验，消息 ID 递增，消息段按顺序转为可读文本，回执与请求的 `echo` 一致。命令行能解析模式、地址和超时，连接关闭与超时有明确结果。 |
| 集成 | 模拟客户端通过真实本地 WebSocket 触发 Adapter、Matcher、Handler 和 `send_msg`，可在同一连接上多轮交互，`/exit`、EOF 和 Ctrl+C 正常退出。Ctrl+C 测试还检查终端状态恢复。 |
| 超时回归 | 交互模式输入 `nihao` 后提示无回复，接着在同一连接上执行 `/hello`。单次模式等待回复超时应以非零退出码结束。迟到回复应得到正确的 API 回执且与后续输入保持独立。连接异常与 API 调用失败应输出各自的错误提示。 |

```sh
uv run --locked pytest -v
uv run --locked pytest -v tests/test_mock_onebot.py
uv run --locked pytest -v tests/test_luck_coin.py tests/test_dice_choose.py tests/test_moyu.py
uv run --locked pytest -v tests/test_rps.py
uv run --locked pytest -v tests/test_integration.py
```

模拟客户端单元测试使用替身 WebSocket。集成测试在独立进程绑定系统分配的环回端口，等待服务明确就绪后连接。未知指令使用有界的接收等待。自动化测试无需真实 QQ 或外部网络。

## Agent Stage A ReAct Core 验收

开发前 `uv run --locked pytest -q` 通过 247 项，包括 167 项机器人和 80 项 Agent 客户端相关测试，失败和跳过均为 0。ReAct 测试使用异步模型替身，客户端测试及 SDK 到执行循环的集成验证使用内存模拟传输。测试环境无需配置真实 API Key 或可用的模型服务。

初次离线验收使用 `uv run --locked pytest -q`，298 项通过，失败和跳过均为 0。

| 全量复测范围 | 通过 |
| --- | ---: |
| 新增 ReAct 测试（含 SDK 接入） | 35 |
| 新增工具注册表测试 | 16 |
| 原有 Agent 配置及客户端 | 80 |
| 原有机器人用例 | 167 |

| 范围 | 验收标准 |
| --- | --- |
| 执行闭环 | 覆盖纯文本、单工具、多轮工具和同一响应中的多条顺序调用。核对 assistant 消息以及对应 `tool_call_id` 的实际结构化回执。 |
| 工具注册和执行 | 拒绝重复注册、未知工具、未授权工具、非法 JSON 和类型错误。核对 schema 与实际参数模型、工具异常或超时回执。 |
| 终止和预算 | 覆盖模型异常和超时、总超时、模型调用和工具尝试预算耗尽、无效响应和空回复。工具错误计入预算，取消沿调用链传播。 |
| 状态和日志 | 核对多次运行的消息隔离、预算重置、工具绑定以及日志中的状态、计数、耗时与敏感数据省略。 |
| 机器人回归 | 运行基础指令、娱乐指令、猜拳、模拟客户端和本地 OneBot V11 集成的全部历史用例。 |

```sh
uv run --locked pytest -v tests/test_agent_react.py tests/test_agent_tool_registry.py
uv run --locked pytest -v tests/test_agent_*.py
uv run --locked pytest -v
uv lock --check --offline --no-cache
git diff --check
```

### MiniMax-M3.1-Flash 真实模型验收

2026-12-08 使用 MiniMax 国内开放平台的 OpenAI 兼容端点 `https://api.minimax.cn/v1/chat/completions`。实际请求及响应的模型 ID 均为 `MiniMax-M3.1-Flash`。沿用本地 `.env` 的 30 秒单次请求超时及零 SDK 重试，正常用例使用默认回合预算。复用 README 的 `OpenAICompatibleClient`、`ReActEngine` 和已注册的 `add`，在联调时用 SDK 的 HTTP 钩子检查请求与响应，记录状态、工具参数和回执值。[配置与单工具复测](../README.md#接入-minimax-m31-flash) · [MiniMax OpenAI 兼容协议](https://platform.minimax.cn/docs/api-reference/text-openai-api)

| 真实用例 | 请求与执行轨迹 | 终止 |
| --- | --- | --- |
| 基础对话 | 请求一次，未声明或执行工具。响应含 `reasoning_content`，最终文本为 `联调成功`。 | `completed / final_reply` |
| 单工具 | 请求 1 返回 `add(123, 456)`。请求 2 携带该 assistant 消息与匹配调用 ID 的成功回执 `{"ok":true,"result":{"sum":579}}`，返回 `579`。 | `completed / final_reply` |
| 连续工具调用 | 请求 1 返回 `add(123, 456)`，结果 `579`。请求 2 带回首个回执，模型以该结果作为下一次调用的 `a`，返回 `add(579, 789)`，结果 `1368`。请求 3 带回两组 assistant 与 tool 消息，返回 `1368`。 | `completed / final_reply` |
| 含推理的连续调用 | 用数位谜题求各加数。三个加数的数位分别连续递增，数位平方和依次为 14、77、194。模型执行同样两次加法。两次 `tool_calls` 响应均包含非空 `reasoning_content`，下一次请求逐字保留该字段，工具回执分别为 `579` 与 `1368`。第三次请求返回 `1368`。 | `completed / final_reply` |
| 模型调用预算 | 单次用例设 `TurnBudget(max_model_calls=1)`。只发送一次模型请求，成功执行一次 `add`，没有发出续传请求，`reply=None`。 | `budget_exhausted / model_budget` |

以上真实请求均返回 HTTP 200。工具轮次的 `finish_reason=tool_calls`，最终文本轮次为 `stop`。逐轮核对了 assistant 的 `content` 和 `tool_calls`（ID、函数名和 JSON 参数字符串），以及对应的 `tool_call_id` 和实际工具结果。简单加法的工具响应未包含 `reasoning_content`，续传请求也省略该字段。首次验收探针把它当成必填字段而误报，按字段实际返回情况修正检查后复测通过。含推理用例验证了非空值的实际续传。记录仅保留字段是否存在及校验结果，省略原始调用 ID、推理原文和凭据。

### 2026-12-08 离线回归

| 检查 | 结果 |
| --- | --- |
| Agent 专项 `uv run --locked pytest -v tests/test_agent_config.py tests/test_agent_llm_client.py tests/test_agent_react.py tests/test_agent_tool_registry.py` | 132 通过，0 失败，0 跳过。包含当前工作区已有的 MiniMax SDK 模拟传输用例。 |
| 全量 `uv run --locked pytest -v` | 299 通过，0 失败，0 跳过。包含 167 项机器人回归。 |
| `uv lock --check --offline --no-cache` | 通过。 |

Mock 覆盖模型与工具预算、请求与回合及单工具超时、401/403 认证与权限错误、500/503 服务端错误、异常转换、取消和正常终止。真实服务仅用于上表中的成功请求及调用预算验证。Agent Stage A 的真实模型联调和技术验收已由用户确认通过。

## LLM Client 前置验收记录

客户端开发前，`uv run --locked pytest -v` 通过 167 项，包括 109 项单元测试和 58 项集成测试，失败和跳过均为 0。下表为该次开发的历史验收结果。

| 执行范围 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| 客户端专项 | 80（配置 44，客户端 36） | 0 | 0 |
| 当时全量 | 247（单元 189，集成 58） | 0 | 0 |

| 范围 | 验收标准 |
| --- | --- |
| 配置 | 默认关闭，启用时校验必需字段、地址、超时及重试。验证本地地址和凭据脱敏。 |
| SDK 请求 | 核对模型和 Base URL、消息角色、工具声明和缺省选项。验证输入不变、SDK 重试配置及资源关闭。 |
| SDK 响应 | 核对纯文本、单条及多条工具调用、调用顺序和原始参数。核对空文本、可选用量、结束原因和 assistant 消息重建。 |
| 失败处理 | 模拟连接、超时、认证或权限、限流、请求、服务端与结构错误。核对取消传播和异常输出脱敏。 |
| 机器人回归 | 现有娱乐指令、基础指令、猜拳、启动及 `/help` 沿用原用例。 |

```sh
uv run --locked pytest -v tests/test_agent_config.py tests/test_agent_llm_client.py
uv run --locked pytest -v
git diff --check
```

## Stage A 本地人工验收

在项目根目录的第一个终端启动独立测试实例。进程在临时目录初始化测试配置，使用项目的插件加载配置，并在系统分配的环回端口监听。

```sh
uv run --locked python - <<'PY'
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import nonebot
import uvicorn
from nonebot.adapters.onebot.v11 import Adapter

project_root = Path.cwd()
with TemporaryDirectory(prefix="chatbot-acceptance-") as workdir:
    os.chdir(workdir)
    nonebot.init(
        driver="~fastapi", command_start={"/"}, command_sep={"."}, log_level="INFO",
        onebot_v11_access_token=None, onebot_v11_secret=None,
        onebot_v11_ws_urls=set(), onebot_v11_api_roots={},
    )
    nonebot.get_driver().register_adapter(Adapter)
    os.chdir(project_root)
    sys.path.insert(0, str(project_root))
    nonebot.load_from_toml("pyproject.toml")
    uvicorn.run(nonebot.get_asgi(), host="127.0.0.1", port=0)
PY
```

在第二个终端输入 Uvicorn 日志中 `http://127.0.0.1` 后的端口号，然后启动私聊模拟客户端。

```sh
read -r -p '测试实例端口：' CHATBOT_TEST_PORT
CHATBOT_TEST_URL="ws://127.0.0.1:${CHATBOT_TEST_PORT}/onebot/v11/ws"
uv run --locked python tests/mock_onebot.py --url "$CHATBOT_TEST_URL" --interactive --timeout 3
```

依次输入以下命令。应看到当前十二条指令的帮助、人品结果、合法骰子点数与总和、正面或反面、给定选项之一，以及语录。三条非法命令应分别提示用法。

```text
/help
/luck
/dice
/dice 3d10
/coin
/choose 在家写代码|出去看电影
/moyu
/dice 11d6
/coin 正面
/choose 火锅|火锅
/exit
```

交互客户端每轮使用不同的模拟用户 ID。若要本地观察同一用户同日重复查询的结果，可退出交互模式后单独执行两次下面的命令。每次新连接的首轮使用同一模拟用户，上海时区同一天的两次回复应相同。

```sh
uv run --locked python tests/mock_onebot.py --url "$CHATBOT_TEST_URL" "/luck"
uv run --locked python tests/mock_onebot.py --url "$CHATBOT_TEST_URL" "/luck"
```

完成后在第一个终端按 Ctrl+C 关闭测试实例。

## Stage B 本地人工验收

复用上面的独立测试实例和私聊模拟客户端启动命令。进入交互模式后依次发送以下消息。[独立实例启动命令](#stage-a-本地人工验收)

```text
/help
/猜拳
/猜拳 石头
/猜拳 剪刀
/猜拳 布
/猜拳    石头
/猜拳 木头
/猜拳 石头 剪刀
/猜拳王
/exit
```

`/help` 应显示十二条指令。空参数应展示规则和三个合法指令。每次合法出拳应显示双方手势和对应结果。非法手势和多余参数应提示用法。`/猜拳王` 应保持静默，等待模拟客户端显示超时后再退出。

## 模拟客户端人工复验

启动独立测试实例，按 README 中的命令检查单次模式、交互模式和 Ctrl+C。交互模式可设置 `--timeout 1`，依次输入 `nihao`、`/hello` 和 `/exit`，在每条输入之间等待提示或回复。当前每轮使用独立的模拟 `user_id`。

## 真实 QQ 私聊与群聊验收

LLBot 登录、反向 WebSocket 建连及基础指令的服务端收发已有联调记录。五条娱乐指令的真实功能体验此前已由用户确认。v0.0.2 封版时，原有功能补充验收由用户实际操作确认 7/7 通过，并计入下方 21 项人工验收总数。[封版人工验收记录](#agent-stage-b-真实-qq-人工验收)

## Stage C～F 后续测试

游戏 Stage C～F 暂停，以下为恢复开发后的验收范围。

规划覆盖两种多轮游戏的会话生命周期、超时、并发与隔离，私聊快捷输入与群聊指令路由，固定身份客户端多轮通信和旧客户端超时恢复。Stage F 将运行八条新增指令及 v0.0.1 的完整回归。[版本需求](PRD_v0.0.2.md#stage-f-集成验收规划)

## Agent Stage B 本地模拟验收

在项目根目录运行。测试在独立的 NoneBot 进程中注入 Mock LLM，并通过本地 OneBot V11 WebSocket 发送私聊和群聊事件。模型调用和真实 QQ 收发不需要任何外部服务或凭据。

```sh
uv run --locked pytest -v tests/test_agent_*.py
uv run --locked pytest -v tests/test_integration.py -k 'agent or help'
uv lock --check --offline --no-cache
uv run --locked pytest -v
git diff --check
```

验收覆盖私聊单次 `add` 返回 579，群聊连续两次 `add` 返回 1368，OneBot 收件人、群号及纯文本消息段准确，现有私聊模拟命令行客户端能显示回复。同群两个发送者共享一个推理名额，私聊和群聊独立，固定命令可在群 Agent 推理期间使用。失败回执不会触发第二次发送或重新推理。离线专项验证全局并发、机器人账号隔离、预算与超时、取消清理、关闭流程、工具参数、回执上限及真实执行失败状态。

## Agent Stage B 真实 QQ 人工验收

用户实际操作确认 **21/21 项全部通过**。同群并发保护、群聊与私聊隔离及终端日志均已由用户核验。

| 验收范围 | 用户确认 |
| --- | ---: |
| 指令路由 | 4/4 |
| Agent 核心能力 | 3/3 |
| 业务工具 | 4/4 |
| 并发与隔离 | 3/3 |
| 原有功能补充验收 | 7/7 |
| 合计 | 21/21 |

### 人工复验步骤

使用已登录真实 QQ 的 LLBot。先确认机器人服务停在可重启状态，在项目根目录的本地 `.env` 设置 `AGENT_ENABLED=true`、`AGENT_API_KEY`、`AGENT_BASE_URL=https://api.minimax.cn/v1` 和 `AGENT_MODEL=MiniMax-M3.1-Flash`。保持 `COMMAND_START=["/"]`、`LOG_LEVEL=INFO`。运行以下命令，并确认桥接端已连上配置的反向 WebSocket，默认地址为 `ws://127.0.0.1:8090/onebot/v11/ws`。

```sh
LOG_LEVEL=INFO uv run --locked nb run
```

1. 用另一个 QQ 账号私聊及在测试群分别发送 `/help` 和 `/agent`。帮助应包含 Agent，空参数应显示用法。在两处分别发送普通消息、`agent 你好` 和 `/agent王`，应保持静默。
2. 私聊发送 `/agent 先且只调用一次 add，参数 a=123、b=456，收到工具结果后只回复 sum`。在原私聊应看到一次 `579`。服务日志以同一个 `turn_id` 记录一条 `agent_tool … tool=add status=ok`、两次模型调用及 `agent_delivery … status=ok`。
3. 在群里用 QQ 真正 @ 机器人并发送 `/agent 先调用 add 计算 123+456，得到结果后再调用 add 把上一步的和与 789 相加，最后只回复第二次工具的 sum`。在原群应看到一次 `1368`，同一 `turn_id` 有两条成功的加法执行记录和一次成功投递。复验历史版本时沿用当时的指令形式。
4. 分别发送 `/agent 读取服务器现在的时间`、`/agent 掷 2 颗六面骰并报告点数和总和`、`/agent 抛一次硬币`、`/agent 从火锅、烧烤、外卖中随机选一个`。在群里用当前版本复验时，每条任务都需使用 QQ 的 @ 选择器选中机器人。检查手机 QQ 的结果及对应工具成功记录。骰子要有两个 1～6 的点数及正确总和，硬币应为正面或反面，选项应属于给定列表。
5. 一个群请求仍在推理时，由另一位群成员用 `@机器人 /agent 任务` 发起第二个请求。仍有在途推理时应收到忙碌提示，同时不同私聊可发起独立请求。等首轮结束后，同群再次 @ 并发送任务应能执行。若首轮太快完成，重试以获得实际重叠。
6. 用 `/time`、`/dice 2d6`、`/coin` 和 `/choose 火锅|烧烤` 核对固定指令和原格式，确认这些指令及普通群消息均没有对应的 `agent_model` 调用，并复核猜拳及既有基础指令的行为。
7. 以手机 QQ 实际收到的回复和服务端 `turn_id` 关联结果。工具执行以 `agent_tool` 的成功状态为证据，桥接器回执仅记录 API 投递状态。记录通过、失败和未运行的项目，凭据及聊天正文留在本地。

## Agent Stage C 本地验收

开发基线为已发布的 `v0.0.2`，全量 336 项通过，0 失败、0 跳过。Stage C 使用模型替身、可控单调时钟和本地 OneBot 反向 WebSocket。重复发送时保留相同事件身份，便于验证同一会话的历史。命令行客户端的交互模式逐轮更换用户标识，适合验证单轮收发。

初次本地验收中，新增的会话管理与上下文构建专项 30 项通过，Agent 离线专项 214 项、OneBot 与帮助专项 14 项及全量 394 项通过。QQ 启动配置修复增加 6 项回归用例。v0.0.3 封版复跑通过 Agent 离线专项 220 项、OneBot 与帮助专项 14 项及全量 400 项，失败和跳过均为 0。OneBot 模拟服务在进程带有冲突模型变量时从临时 `.env` 读取整组模型配置。离线锁文件检查和 `git diff --check` 均通过。

| 验收项 | 核对标准 |
| --- | --- |
| 首轮和连续对话 | 首轮仅带系统提示和当前任务。正常投递后，下次模型请求按时间顺序带上完整用户与助手消息，并将当前任务放在末尾一次。 |
| 会话隔离和重启 | 分别改变平台、机器人账号、聊天类型、聊天标识和用户标识，确认历史独立。新的进程从空历史开始。 |
| 轮数、字符数、TTL 与容量 | 双重上限按完整轮次裁剪。可控时钟模拟空闲到期。容量不足时优先淘汰最久未使用的空闲会话，全部受保护时立即拒绝。 |
| 并发和清空 | 同群的请求共享并发名额。未收到当前轮的投递回执时，同会话请求或清空返回忙碌。精确清空不调用模型。不同用户或不同群的历史互不受影响。 |
| 历史提交 | 测试正常投递、回执失败或不确定、模型异常、超时、预算耗尽、工具失败和取消。只提交正常完成且投递确认的一对正文，无自动重试。 |
| 工具协议和隐私 | 当轮工具标识、参数和推理字段保持 Stage A 协议，后续请求只携带已完成的用户和助手消息。普通消息无 Agent 调用和历史记录，日志仅含状态与计数。 |
| 固定指令回归 | `/help` 提示 `/agent --reset`，其余固定指令继续按原路由、格式和行为运行。 |

```sh
uv lock --check --offline --no-cache
uv run --locked pytest -v tests/test_agent_*.py
uv run --locked pytest -v tests/test_integration.py -k 'agent or help'
uv run --locked pytest -v
git diff --check
```

## Agent Stage C 真实 QQ 人工验收

用户在真实 QQ 中实际操作并确认 **20/20 项通过**。跨请求加法的三次结果为 `579 → 1368 → 1468`，用户在终端核对了实际工具调用。

| 轮次 | 结果 | 用户核验内容 |
| --- | ---: | --- |
| 连续对话 | 3/3 | 私聊连续对话、群聊连续对话、理解上一轮内容及指代 |
| 跨请求工具调用 | 4/4 | 首次 `add` 得到 579、继续得到 1368、再次得到 1468、终端确认真实工具调用 |
| 会话隔离 | 3/3 | 私聊与群聊、同群不同用户、不同群之间的历史隔离 |
| 会话清空 | 3/3 | `/agent --reset` 清空、清空过程无模型调用、其他会话历史保留 |
| 稳定性 | 7/7 | 同群并发保护、在途请求期间清空保护、群聊与私聊并发隔离、普通消息静默、重启后历史清空、终端上下文计数及历史提交日志、固定指令正常 |
| 合计 | 20/20 | 用户实际操作确认 |

### Stage C 人工复验步骤

以下步骤使用已登录的 LLBot、两个测试账号、两个测试群及无隐私信息的短代号。按照 Stage B 的启动步骤配置本地 `.env`，确认 MiniMax 国内平台、`MiniMax-M3.1-Flash` 和 `LOG_LEVEL=INFO`，等待 LLBot 连接机器人。[现有配置和启动命令](#人工复验步骤)

用当前版本复验时，在群里发起或追问模型任务都用 `@机器人 /agent 任务`，其中 @ 由 QQ 选择器生成。私聊、空参数帮助和 `/agent --reset` 继续使用原有方式。上表保留 v0.0.3 的实际人工验收结果。

1. 用账号 A 私聊发送 `/agent --reset`，预期收到清空确认。发送 `/agent 本次验收代号为蓝鸥-7316，请只回复已记录`，收到回复后发送 `/agent 本次验收代号是什么？`。核对回复能复述代号。按 `turn_id` 检查投递成功与历史提交，核对第二个请求带有一轮历史。
2. 用账号 A 在测试群甲建立另一个代号。在群甲追问应得到群内代号，在私聊追问应仍得到私聊代号。再用账号 B 在群甲、账号 A 在测试群乙各自追问，确认这两个新会话均从零轮历史开始，且得不到群甲中账号 A 的代号。
3. 等当前请求结束后，用账号 A 在群甲发送 `/agent --reset`。再追问时确认历史轮数归零，账号 A 的私聊历史仍可追问。重复清空空会话，核对清空请求没有 `agent_model` 记录。
4. 在群甲发起需要工具的请求。在请求未结束时，由另一成员发送第二个 `/agent`，原发起人发送 `/agent --reset`，核对收到忙碌提示。另一个私聊可以独立运行，原请求结束后群内可继续发起任务。等待 OneBot 回执时的冲突和失败场景以本地可控回执测试验证。
5. 在同一会话先发送 `/agent 用 add 工具计算 123+456`。收到 `579` 后发送 `/agent 用 add 把上一次的结果加上 789`，确认 `1368`。再用 `add` 对上次结果加 `100`，核对 `1468` 及对应工具、投递和历史日志。
6. 发送一条带有不同测试代号的普通群消息，再用 `/agent` 追问，核对该普通消息未进入历史。复验空指令的用法、`/help` 中的清空提示、`/time` 以及 `/dice`。
7. 在测试实例中停机并重启后复用原账号和原群，确认历史从零轮开始。若需人工复验空闲过期，可在测试实例配置较短的 `AGENT_SESSION_IDLE_TIMEOUT`，记录成功回执后等过期再发起请求，核对 `agent_session` 的过期事件和新请求的历史轮数。

按手机 QQ 的实际回复和 `turn_id` 记录每项通过、失败或未运行。桥接端成功回执用于判断历史提交条件。凭据、正文及完整工具回执留在本地。

## Agent Stage D1 本地验收

开发前在 `v0.0.3` 基线上运行全量回归，400 项通过。D1 新增 78 项单元测试和 10 项 OneBot 模拟集成测试，最终全量 488 项通过，0 失败、0 跳过。离线锁文件检查和 `git diff --check` 均通过。模型使用替身，去重时间使用可控单调时钟。

| 验收项 | 本地覆盖 |
| --- | --- |
| 标准化 | 不可变字段、文本多段拼接和字符上限、结构化提及及引用、媒体与未知类型、空消息和异常输入 |
| 启用与过滤 | 默认关闭、空或无效白名单保持关闭、只接收白名单群、过滤私聊、自身消息、已知与非法命令形式 |
| 去重 | 同一事件并发抵达只接受一次、跨群和跨账号独立、到期及容量淘汰 |
| 与 Agent 和 OneBot 的边界 | 普通消息没有模型调用、会话写入或 QQ 投递。普通引用消息没有 `get_msg` 请求，原有引用指令仍可沿用 OneBot 查询 |
| 日志 | 默认日志未输出群聊正文、原始事件、素材字段、群号或成员 ID。异常事件的模拟原始载荷也未出现 |

```sh
uv run --locked pytest -v tests/test_perception.py tests/test_onebot_message.py
uv run --locked pytest -v tests/test_integration.py -k social
uv lock --check --offline --no-cache
uv run --locked pytest -v
git diff --check
```

## Agent Stage D1 真实 QQ 人工验收

待用户执行。只使用明确授权且成员已经知情的测试群，并使用无敏感信息的测试文本与媒体。保持 `SOCIAL_WAKEUP_ENABLED=false`，群里验证显式 `/agent` 模型任务时使用 `@机器人 /agent 任务`。

1. 用默认关闭配置启动，在测试群发一条普通消息，核对没有机器人回复与 `social_message status=accepted`。空白名单也应保持静默。
2. 在本地 `.env` 设置 `SOCIAL_ENABLED=true`，将获授权的测试群填入 `SOCIAL_GROUP_ALLOWLIST`。在项目根目录执行 `LOG_LEVEL=INFO uv run --locked nb run`，确认 `social_startup status=enabled` 并等待 LLBot 连接。
3. 依次发普通文本、带换行的文本、结构化 @ 成员、@ 机器人、引用及带图片或表情的混合消息。核对 `segment_types`、`text_chars`、`mentions_bot` 与 `has_reply`，确认手机 QQ 没有收到自动回复。再发送作为纯文本的 CQ 样式字符串，确认它只计为文本。
4. 在另一个未授权群及私聊发送普通消息，再用机器人账号在测试群发送一条消息。核对这三处均无感知记录。
5. 在授权群执行 `/help`、`/dice` 和已配置的 `/agent`，确认原有回复与会话正常。发送 `/agent测试` 和 `/不存在`，确认没有感知记录。用 `/agent` 建立一个测试代号，在普通聊天中发另一个代号，再用 `/agent` 追问，核对原会话结果与历史计数。
6. 如桥接器支持受控地重放同一条测试事件，核对一次 `accepted` 和后续的 `duplicate`。手工重发同样的文字会获得新消息 ID，属于不同事件。无法重放时保留本地 OneBot 验证证据。
7. 检查运行日志只含所需元数据，群聊正文、原始事件、素材字段、群号和成员 ID 留在本地消息中。使用 `LOG_LEVEL=INFO`，当前 NoneBot 启动时的 DEBUG 配置日志可能包含密钥。按实际操作记录通过、失败或未执行的项目。

## Agent Stage D2 本地验收

开发前全量基线 488 项通过，失败和跳过均为 0。D2 使用可控单调时钟、模型替身和本地 OneBot 模拟客户端，自动化测试不需要真实模型凭据。

新增 60 项单元测试，其中群上下文核心 52 项、生命周期 5 项、配置组合 3 项。关联专项共 107 项通过。新增 10 项 D2 OneBot 模拟用例，与原有 10 项 D1 用例一起通过。最终全量 558 项通过，0 失败、0 跳过，离线锁文件检查和 `git diff --check` 均通过。

| 验收项 | 本地覆盖 |
| --- | --- |
| 数据与快照 | 多发送者追加、平台与机器人及群隔离、重复和异常平台时间戳、按实际接收顺序输出、不可变快照、修订及读写一致性 |
| 去重与容量 | 窗口内消息 ID 唯一、D1 去重逐出后的重放、消息数和字符数上限、单条正文及元数据校验、群 LRU |
| 过期与关闭 | 单调时钟到期、读写清理、无人访问时的定期清理、关闭任务和缓存释放 |
| 引用与构建 | 同群单跳引用、缺失或过期引用、跨群及跨账号隔离、完整消息边界下的有界文本表示 |
| 入口与隐私 | 默认关闭、D1 关闭或群未授权拒绝写入、D1 单独开启时不保存正文、异常输入与日志脱敏 |
| 回归 | 普通群消息保持静默且无模型调用，`/agent` 历史、`/agent --reset` 和其他固定指令沿用原行为 |

```sh
uv lock --check --offline --no-cache
uv run --locked pytest -v tests/test_group_context.py tests/test_group_context_lifecycle.py tests/test_perception.py
uv run --locked pytest -v tests/test_integration.py -k 'social or group_context'
uv run --locked pytest -v
git diff --check
```

## Agent Stage D2 真实 QQ 人工验收

待用户执行。D1 的完整真实 QQ 验收也待确认。使用已获明确授权且成员知情的测试群，用无敏感信息的受控消息操作。保持 `SOCIAL_WAKEUP_ENABLED=false`，群里验证显式 `/agent` 模型任务时使用 `@机器人 /agent 任务`。只记录服务端的状态、计数、修订编号和加盐 `chat_ref`，无需抄录消息正文、原始群号、成员 ID 或原始事件。

1. 启动 D1，将 `SOCIAL_CONTEXT_ENABLED` 留为 `false`，在白名单群发一条普通测试消息。核对服务端有 `social_message status=accepted`，没有 `group_context` 写入事件，手机 QQ 没有机器人回复。可再关闭 D1 并单独开启 D2，确认没有写入。
2. 保持 D1 白名单，只在本地测试配置设置 `SOCIAL_CONTEXT_ENABLED=true`。运行 `LOG_LEVEL=INFO uv run --locked nb run`，核对 `group_context_startup status=enabled`，等待 LLBot 连接。由两位成员在同一授权群连续发送受控消息，核对同一 `chat_ref` 下消息数增加、修订编号递增。再向另一个授权群发送单条消息，核对独立 `chat_ref` 和独立消息计数。未授权群、普通私聊及机器人自身消息均不应产生 D2 写入。
3. 在授权群引用窗口内一条受控消息并发送普通回复，核对 `reference=resolved`。随后引用已过期或已因容量被淘汰的消息，核对 `reference=unresolved`。双方都应保持 QQ 静默。若有受控事件重放工具，重放同一条测试消息，确认窗口消息数和修订编号不因重复而增加。手工发送同样文字会产生新 ID。
4. 在测试实例临时把 `SOCIAL_CONTEXT_MAX_MESSAGES` 调小并设置较短的 `SOCIAL_CONTEXT_MESSAGE_TTL`。连续发送超过条数上限的受控消息，核对日志计数未超限。然后停止发消息并等待过期及下一次清理，核对 `event=expired` 和过期计数。再发一条消息并在过期前关闭实例，核对 `event=cleared`、缓存群数降为零及服务正常退出。重启时群窗口从首次写入开始计数。
5. 在授权群先用 `@机器人 /agent 任务` 建立一个受控标识，再发普通消息并用同样的显式路径追问，核对原 Stage C 用户会话未被普通群内容改写。复验 `/agent --reset`、`/help` 和 `/dice`，确认命令照常回复且没有 D2 写入。普通消息期间核对没有模型请求记录或 QQ 投递动作。
6. 检查日志只含元数据，结束后关闭测试配置中的 D2。真实运行使用 `LOG_LEVEL=INFO`，NoneBot 启动阶段 DEBUG 配置日志仍可能输出凭据。逐项记录通过、失败或未执行状态。

## Agent Stage D3 本地验收

开发前全量基线 558 项通过，失败和跳过均为 0。D3 验证使用 Mock LLM、可控单调时钟和本地 OneBot 模拟客户端。

D3 首次交付新增 81 项单元测试和 21 项 OneBot 模拟用例。调整群聊触发条件前，关联单元专项 169 项、D3 OneBot 专项 21 项和全量 660 项均通过，0 失败、0 跳过。离线锁文件检查和 `git diff --check` 通过。

统一群聊 @ 门槛后，新增 6 项单元测试与 1 项 OneBot 集成测试，全量 667 项通过，0 失败、0 跳过。新增验证覆盖真实 @、伪造 CQ、@ 错对象、引用自动附带的 @，以及固定指令和裸 `/agent --reset` 的兼容性。

| 验收项 | 本地覆盖 |
| --- | --- |
| 唤醒信号 | 群里只有独立的结构化 @ 当前账号才可启动推理。可信引用仅补充 @ 唤醒的上下文，引用后紧邻的 @ 按引用元数据处理。单独引用、自身消息、伪造 CQ 文本、@ 其他人、@ 全体及重复事件无法唤醒 |
| 授权 | 默认关闭，D1 白名单和独立群传输白名单同时生效。只有本地感知许可时可保留 D2 窗口，不能发给模型 |
| 群上下文 | 发起人独立历史、隔离群窗口、局部成员和引用别名、单次当前消息、完整边界和序列化限制、执行期间不受后续消息影响 |
| Agent 语义 | 群里 `/agent 任务` 同样要求结构化 @，私聊、无模型帮助、清空及固定指令回归。覆盖共享群并发、模型和工具调用、超时取消及资源释放 |
| 可靠投递 | 原会话只投递一次。确认成功的 Agent 最终回复才提交用户历史及登记，失败和不明确的回执跳过两者 |
| 生命周期与隐私 | 登记 TTL、容量、同范围 ID 冲突和关闭清理。普通事件零模型调用、零 QQ 回复，日志只保留状态与计数 |

```sh
uv lock --check --offline --no-cache
uv run --locked pytest -v tests/test_wakeup.py tests/test_social_context.py tests/test_agent_service.py tests/test_perception.py
uv run --locked pytest -v tests/test_integration.py -k wakeup
uv run --locked pytest -v
git diff --check
```

## Agent Stage D3 真实 QQ 人工验收

待用户执行。D1、D2 的真实 QQ 人工验收也待确认。保持 `SOCIAL_BUFFER_ENABLED=false`。只使用明确授权向当前 MiniMax 传输近期群聊文本、且已告知成员处理范围的测试群。使用无敏感数据的测试消息。只记录手机实际回复、脱敏 `chat_ref`、`turn_id`、来源、状态和计数。

1. 在测试配置中启用 Agent、D1 和 D2，将两个授权本地感知的群填入 `SOCIAL_GROUP_ALLOWLIST`。`SOCIAL_WAKEUP_ENABLED` 保持关闭时，先对机器人发送结构化 @ 加简单文本任务，确认只感知、不唤醒。再开启 D3，只把获准外部传输的群加入 `SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST`，用 `LOG_LEVEL=INFO uv run --locked nb run` 重启。群只在 D1 名单内时，确认可出现 D2 写入，但没有模型调用和机器人回复。
2. 在两份名单均包含的群中，用 QQ 的原生 @ 选择机器人并问一个受控问题，例如请用 `add` 算 2 加 3。核对一条群回复、同一个 `turn_id` 下的 `source=mention`、模型及工具状态、有效投递和消息登记。发普通文本、机器人昵称、伪造 CQ 字符串、@ 其他成员、@ 全体、只有 @ 或只有媒体的消息，确认均无唤醒模型调用及回复。
3. 引用步骤 2 的已确认回复并继续问一个带文本的问题，确认未单独 @ 时保持静默，即便桥接器自动在引用后加了 @。在另一条引用消息中先输入同样的问题，再用 QQ 选择器单独 @ 机器人并发送，核对 `source=mention`、单轮模型执行及一条回复。用 `@机器人 /agent 任务` 生成一条成功群回复，重复验证该回复的引用。同群引用其他成员或固定指令回复时，单独引用保持静默。单独 @ 仍可触发带文本任务，过期或未知的引用不应作为可信上下文。用短 `SOCIAL_BOT_MESSAGE_TTL` 的测试实例核验过期计数，受控重放同一事件时不出现第二次执行。
4. 在群里分别发带任务的裸 `/agent`、只引用旧回复的 `/agent 任务`、发给其他成员的 `@其他人 /agent 任务`，确认均没有 `agent_model` 记录。再用真正的 `@机器人 /agent 任务` 验证模型执行。空发 `/agent` 应显示用法，`/agent --reset` 应保留清空能力，两者无需 @ 或模型调用。私聊直接发 `/agent 任务`，并复验群里的 `/help` 和 `/dice`。
5. 由两位成员用普通消息提供无敏感信息的近期线索，再让其中一人真正 @ 机器人询问。查看 `agent_social_input` 的修订、条数及字符数。用同一人的 `@机器人 /agent 任务` 检查自然唤醒的任务和最终回复已进入自己的历史。用不同账号、另一群或私聊复核用户与群隔离，普通群线索不会额外注入显式命令。在一个群请求尚未结束时，从另一个带 @ 的入口发起请求，核对只有一次忙碌回应。期间普通群消息仍可感知，首轮结束后能看到 `agent_slot status=released`。
6. 查看投递及登记日志，只核对标识与状态。故障回执和投递确认边界以本地 OneBot 模拟为准。测试后关闭测试配置的 D3，保留必要的脱敏验收记录。真实运行继续保持 `LOG_LEVEL=INFO`，NoneBot 插件加载前的 DEBUG 配置日志仍可能泄露凭据。

### 真实 QQ @ 路由诊断

在测试实例停止后，用 `CHATBOT_QQ_AT_DIAGNOSTICS=1 LOG_LEVEL=INFO uv run --locked nb run` 启动，等待 LLBot 重连。依次发送裸 `/hello`、通过 QQ 选择器发送的 `@机器人 /hello` 和 `@机器人 测试唤醒`。按 `qq_at_diagnostic` 的同一加盐 `ref` 对照 `inbound`、`routed` 和 `matcher`，同时记录手机看到的回复。诊断仅记录 D1 白名单内的入站群消息，字段为消息格式、脱敏片段类型、@ 目标是否为当前机器人、`to_me`、命令形态及路由，不记录正文或实际账号。排查结束后移除环境变量并重启。

对于前置结构化 @，NoneBot 可在路由时从 `message` 去掉 @，并将 `to_me` 置为真。`original_message` 应继续保留入站片段。昵称也可将 `to_me` 置为真。Agent 的结构化 @ 授权仍基于原始片段。裸 `/hello` 走固定指令，命中固定指令的消息通常不出现 D1 的 `social_message`。

此次真实排查中，裸 `/hello` 与结构化 @ 当前机器人后的 `/hello` 均命中固定指令。收到的无斜杠样本中，一条 @ 当前机器人只带空白正文，D3 返回 `empty_task`。另有样本在适配器预处理前就指向其他账号，D3 返回 `no_trigger`。随后使用同一已确认的机器人账号，发送结构化 @ 加普通正文，服务端记录 `source=mention reason=dispatched` 和有效 OneBot 投递回执。此次取证覆盖 @ 路由及一条自然任务投递。其余 D3 人工用例按上节单独验收。本地回归使用相同的 `at,text,text` 分段格式，对照指向其他账号及当前机器人的行为。

封版审查时，用户已确认真实 QQ 群聊 @ 无响应问题解决。已有入站证据显示，所采集的静默样本分别缺少有效正文或没有提及所连接的机器人账号。路由使用 `original_message` 保留的结构化 @，避免适配器剥离前置 @ 或昵称触发 `to_me` 影响授权判断。现有证据覆盖这些样本及本地回归，未保留原始所有失败事件，无法将全部历史表现归于同一个原因。

## Agent Stage D4 本地验收

开发前全量基线 667 项通过，失败和跳过均为 0。D3 首次验收时的 660 项之后增加了群聊统一 @ 门槛的 7 项用例。D4 使用可控单调时钟、调度替身、Mock LLM 和本地 OneBot 模拟客户端。

D4 相关单元专项 100 项通过，其中新增 78 项。新增 OneBot 模拟专项 16 项全部通过。最终全量 761 项通过，0 失败、0 跳过。离线锁文件检查和 `git diff --check` 通过。

| 验收项 | 本地覆盖 |
| --- | --- |
| 创建与接续 | 明确 @ 开启、空 @ 后续补正文和静默到期、同人追加、其他发送者和不合格消息过滤、重复事件、跨群及跨账号隔离 |
| 窗口与容量 | 防抖延长、绝对期限、到期与添消息同刻、消息和字符上限、完整消息溢出拒绝、全局等待数、定时器身份及单次派发 |
| 模型输入 | 批次及背景快照不可变、按接收顺序与完整边界、局部别名、可信引用、批次消息在背景排除、序列化容量 |
| 并发与历史 | 等待时不占 Agent 名额、与显式路径共用并发、忙碌无重试、显式命令仅取消同发起人未执行批次、成功回执提交单轮、失败和取消情形不提交 |
| 授权与生命周期 | 默认关闭保留 D3 即时处理、外部传输授权、执行前再查引用、普通消息静默、日志脱敏和关闭清理 |

```sh
uv run --locked pytest -v tests/test_message_buffer.py tests/test_buffer_runtime.py tests/test_social_context.py
uv run --locked pytest -v tests/test_integration.py -k buffer
uv lock --check --offline --no-cache
uv run --locked pytest -v
git diff --check
```

## Agent Stage D4 真实 QQ 人工验收

待用户执行。D1、D2、D3 的真实 QQ 人工验收也待确认。只使用已授权向 MiniMax 传输近期群聊文本且成员已知情的测试群，使用无敏感信息的消息。用 `LOG_LEVEL=INFO uv run --locked nb run` 启动并等待 LLBot 连接。仅记录手机端实际回复条数、加盐 `chat_ref`、`pending_turn_id`、`turn_id`、等待时长、计数及状态。NoneBot 插件加载前的 DEBUG 配置日志仍可能输出凭据。

1. 保持 D4 关闭并启用已经授权的 D3。在测试群使用 QQ 选择器真正 @ 机器人，附上简单任务，确认 D3 立即派发且只有一条回复。发送裸 @、普通文本、昵称、纯文本 CQ 样式字符串、单独引用及只有媒体的消息，确认均没有模型请求。另在只授权本地感知的群重复 @ 测试，确认只有感知和上下文写入状态。
2. 在本地测试配置设 `SOCIAL_BUFFER_ENABLED=true` 并重启，核对 `social_buffer_startup status=enabled`。由同一人先发真正的 @ 和任务开头，再分条发续文。手工输入需要更多时间时可临时将防抖、空 @ 及最大等待设为 3、6、10 秒。手机应收到一条合并任务的回复。日志应在同一个 `pending_turn_id` 下显示创建、追加、冻结和派发，派发有且只有一个实际 `turn_id`。检查成功投递、登记和一次历史提交。同一人可使用 `@机器人 /agent 任务` 追问刚才的两段任务，另一人和另一群应拥有独立用户历史。
3. 只发给机器人的独立 @，在空 @ 窗口内补文本，确认从一条正文开始计数。再次只发 @ 并等待到期，核对 `status=discarded reason=empty_timeout` 和没有回复。单独引用、媒体、普通文本、@ 其他人或 @ 全体均不能凭空创建任务。机器人最终回复后发送普通文字，确认未开启新的攒批或模型调用。
4. 由成员甲创建窗口，由成员乙发普通文本并明确 @，再由甲发送包含 @ 其他人或未知引用的消息，最后由甲发一条有效续文。核对成员乙的普通文本仍可写入 D2，乙无法抢占待处理任务，当前任务消息数只统计甲的合格内容，且只有一条终态回复。如有另一个获准外传的群或另一个已获授权的机器人，在窗口内分别发受控消息，核对不同 `chat_ref` 和独立计数。别名、内容分区与原始账号最小化以本地 Mock LLM 捕获的结构化载荷为核验依据。
5. 在测试群取得一条成功送达的 Agent 回复。先独立 @ 创建窗口，同一人随后引用这条回复并带正文，确认有效续文只派发一次。在单独测试实例缩短 `SOCIAL_BOT_MESSAGE_TTL` 至小于防抖时间，收到确认回执后马上发送携带该引用的新任务，确认引用在接纳后、派发前过期时出现 `status=discarded reason=reference_invalid`，本次无模型调用和历史写入。跨群、固定指令回复和未知引用不能充当可信回复登记。
6. 临时降低 `SOCIAL_BUFFER_MAX_MESSAGES` 和 `SOCIAL_BUFFER_MAX_CHARS`，核对达到上限及时冻结，整条溢出的消息被拒绝且原批次只发一次。若有两个都获准外传的群，可把 `SOCIAL_BUFFER_MAX_PENDING_GROUPS` 调为 1，保持第一群的空 @ 窗口并在第二群明确 @，核对第二群的容量拒绝及无额外回复。测试窗口不占 Agent 名额，可在第一群开始推理前从私聊使用 `/agent` 或由群内另一人执行有效显式指令。推理期间普通消息仍可写入 D2。可控的并发、模型异常及不明确回执以本地模拟为核验依据。
7. 在等待窗口内，由发起人改发有效 `@机器人 /agent 任务`，核对 `reason=explicit_command` 与显式请求的单次执行。重复试验时改用裸 `/agent --reset`，确认只取消自己的等待任务，并且清空本身不调用模型。由其他人执行清空时保持原批次继续，同群执行中的请求继续受原并发保护。复验无 @ 的群模型命令、私聊 `/agent`、群 `/help` 和 `/dice`。
8. 在测试实例留一个等待任务并在截止前停止服务，检查 `status=cancelled reason=shutdown`，确认停止和重启均没有旧批次的模型调用或延迟回复。恢复原配置或关闭 D4，复核 D3 即时模式。逐项区分通过、失败和未执行，并避免在报告中复制群聊正文、原始账号和凭据。

## Agent Stage D5.1 本地验收

开发前全量基线 761 项通过，失败和跳过均为 0。增量测试使用可控单调时钟、Mock LLM 和现有 OneBot 模拟客户端，无需真实模型凭据。

D5.1 核心新增 87 项单元测试，配置读取、群上下文和清理新增 4 项单元测试，相关单元专项共 217 项通过。新增 OneBot 模拟专项 12 项全部通过，D3～D5.1 OneBot 联合回归 49 项通过。最终全量 864 项通过，0 失败、0 跳过。离线锁文件检查和 `git diff --check` 通过。

| 验收项 | 本地覆盖 |
| --- | --- |
| 配置和授权 | 默认关闭、空名单或不交集、独立本地授权、D1 或 D2 未启用、无效配置停用 |
| 候选规则 | 开放求助句式、闲聊及定向消息、空和纯媒体、结构化 @ 与引用、固定指令和显式 `/agent` 路由 |
| 任务优先 | D4 同群等待或派发、同群 Agent 在途、准入不会占用 Agent 名额 |
| 冷却、限频和一致性 | 各作用域隔离、单调时钟窗口边界、重复与并发、拒绝不消耗额度、不淘汰有效额度、状态过期清理 |
| 隐私与副作用 | 结果不可变、无候选正文副本、日志脱敏及高频拒绝采样、候选后零模型和工具调用、零 QQ 主动回复、Stage C 用户历史保持原样 |

```sh
uv run --locked pytest -v tests/test_social_gate.py
uv run --locked pytest -v tests/test_integration.py -k social_gate
uv lock --check --offline --no-cache
uv run --locked pytest -v
git diff --check
```

## Agent Stage D5.1 真实 QQ 人工验收

待用户执行。D1～D4 的真实 QQ 人工验收也待确认。使用已获本地感知与候选评估授权且成员知情的群，发送无敏感信息的受控文本。运行 `LOG_LEVEL=INFO uv run --locked nb run` 并等待 LLBot 连接。记录手机端实际回复条数、脱敏 `chat_ref`、状态、规则、额度与修订号。NoneBot 插件加载前的 DEBUG 配置日志仍可能输出凭据。

1. 启用 D1、D2 并填入已经获准本地感知的群。暂时保持 D3、D4 和 D5.1 关闭，发送“有没有人知道图书馆周末几点开门？”。预期仅有感知及上下文记录，手机 QQ 无回复。
2. 在同一测试配置中打开 `SOCIAL_GATE_ENABLED`，仅把获得本地候选评估授权的群加入 `SOCIAL_GATE_GROUP_ALLOWLIST`，保持 D3 关闭并重启。确认 `social_gate_startup status=enabled`。在两份名单交集内发送上一步的受控消息，核对一次 `status=accepted`、规则 `open_knowledge` 和上下文修订号，且没有模型、工具或 QQ 投递日志。只在 D1 名单中的群仍可产生 D2 记录，但没有候选准入。可再交换两份名单或清空候选名单复核。
3. 同群在 30 秒内发送不同的开放求助文本，核对 `reason=cooldown`，两项预算保持不变。以第一次准入为起点过 30 秒后再发送“谁能帮我找一下测试说明？”，核对准入计数上升。测试期间发送闲聊、一般问句、结构化 @、引用、表情和空任务，确认没有候选额度或主动回复。固定 `/dice` 和 `/help` 保留原有输出。
4. 在单独测试实例中缩短冷却时间并将每群上限设为 1，待冷却结束后验证第二条合格文本命中 `group_rate_limited`。重新启动测试实例，将全局上限设为 1，分别在两个授权群发送合格文本，验证第二群命中 `global_rate_limited`。若验证容量，将跟踪群上限设为 1 并保持全局尚有额度，确认新群命中 `capacity_exceeded`。一小时滚动边界、重放、并发一致性和过期回收以可控时钟的本地测试为核验依据。
5. 如需核对明确任务优先，仅在另行取得 D3 第三方传输许可的测试群开启 D3、D4。用 QQ 选择器真正 @ 机器人开启攒批，同一人续发合格求助文本，确认作为原任务续文处理。另一成员的合格求助文本只进入 D2。用 `@机器人 /agent 任务` 发起在途请求，期间发送开放求助文本，核对 `agent_busy`。已有任务完成后发送带任务的裸 `/agent 任务`、单独引用及普通文本，确认这些入口不会开启模型请求。使用 `/agent --reset` 和此前已确认投递的会话回合复核用户历史边界。
6. 检查 `social_gate` 日志只有元数据，连续拒绝按原因采样。关闭测试实例或恢复原配置后逐项记录通过、失败或未执行，避免复制群聊正文、账号和凭据。

## Agent Stage D5.2 本地验收

开发前全量基线为 864 项通过。新增 60 项决策、运行时和评分单测，4 项 SDK 内存传输用例，14 项 OneBot 模拟用例。最终全量 942 项通过，0 失败、0 跳过。离线锁文件检查与 `git diff --check` 通过。

- 单测验证严格 JSON、动作与原因配对、工具调用拒绝、字符和字节上限、群及机器人账号隔离、候选去重、有效期、窗口淘汰、许可复核、并发满即丢弃、取消与关闭。替身模拟响应与异常，SDK 内存传输核对请求没有工具和自动重试。
- OneBot 模拟覆盖默认关闭、无效模式、D3 许可独立、D5.1 拒绝候选、D5.2 独立名单、正常及非法输出、重复事件、明确任务抢占和全局三个 Agent 名额。检查影子流程无 QQ 消息、工具执行和会话历史变化，并核对日志隐私字段。
- 复跑专项可用 `uv run --locked pytest -v tests/test_social_decision.py tests/test_decision_runtime.py tests/test_agent_llm_client.py`。OneBot 影子专项为 `uv run --locked pytest -v tests/test_integration.py -k shadow`。

### 合成对话评分

[评分样本](../resources/social_decision_samples.json)包含 8 条带人工期望动作的虚构对话，覆盖公开求助、已回答、定向、闲聊、信息不足、敏感内容和不可信指令。离线评分命令如下。

```sh
uv run --locked python tests/evaluate_social_decision.py /tmp/d52-results.json
```

准备一个 JSON 数组，每个样本 ID 恰好一行。每行填写样本 `id`、程序 `status` 和整数 `model_calls`。有效的 `decided` 补填 `action`、`reason`，其余状态省略这两项。错误参与及错误沉默各以相应人工动作类别中获得有效模型决策的样本数为分母。有效率以总样本数为分母。模型异常率以调用次数为分母，分子为超时、非法输出及模型异常，取消及授权拒绝等程序状态由有效率体现。分母为零时输出 `null`。本地验证只覆盖评分逻辑和模型协议，真实模型判断质量待测。

## Agent Stage D5.2 真实验收

当前状态为待验收。使用得到本地感知、本地评估和向 MiniMax 传输社交分析文本许可的测试群并告知成员。仅发送合成对话。真实 MiniMax 国内配置沿用 `MiniMax-M3.1-Flash`，启动保持 `LOG_LEVEL=INFO`。NoneBot 插件加载前的 DEBUG 日志仍可能输出凭据。

1. 配置 D1、D2 和 D5.1，D3 和 D4 可保持关闭。使用默认 `off` 发送虚构公开求助。确认 D5.1 能准入，手机 QQ 没有机器人回复，并且无影子模型调用。
2. 将测试群填入 D5.2 独立传输名单并启用 `shadow`，重启。另一个只有本地权限的测试群可验证 `unauthorized` 和 `model_calls=0`。在有传输权限的群发送公开求助，核对候选、决策修订和单次调用，确认手机 QQ 仍保持静默。
3. 在同群候选冷却结束后换新消息重试，或通过重启独立测试实例清空窗口。分别发送尚未解决和已解决的合成问题，核对真实分类、有无截断以及供应商 token 用量。影子候选处理期间发送明确 @、固定指令或 `@机器人 /agent 任务`，核对已完成的明确请求或在途影子请求的 `superseded` 状态。D3 关闭时，带正文的普通 @ 仅验证优先级，不发起 Agent 任务。
4. 将每个合成评估样本送入清空窗口的独立测试轮次，按顺序发送背景与候选。若背景本身命中候选规则，等待其冷却结束后再发送当前候选。用候选对应的脱敏结果整理评分输入，按照离线命令分别记录四项指标。将超时、非法输出和程序状态保留在结果中。
5. 停止测试实例。确认无新影子模型调用，并记录 QQ 观察结果与模型质量分数。远端可能完成已经送达的请求，本地取消和作废以运行时日志为准。

## Agent Stage D5.3 本地验收

开发前运行全量测试，实际 946 项通过，0 失败、0 跳过。相较 D5.2 本地记录的 942 项，工作区已包含 4 项 OneBot 模拟用例，覆盖两种 @ 入站格式、昵称触发 `to_me` 与真实 @ 的区别、LLBot 分段正文只唤醒被提及账号。

组件专项 225 项通过，覆盖 Action Gate、回复生成、主动运行时、OneBot 传输、D5.2 决策及运行时、SDK 内存传输和群上下文生命周期。本地 OneBot 联合专项 34 项通过，其中新增 Active Mode 20 项，既有 Shadow Mode 14 项。

最终全量 1085 项通过，0 失败、0 跳过，较开发前增加 139 项。离线锁文件检查和 `git diff --check` 均通过。

| 验收项 | 核验内容 |
| --- | --- |
| 模式与授权 | `off`、`shadow` 回归，独立主动发言授权、各名单交集、配置边界和默认拒绝 |
| 观察与时效 | 观察窗口、最新合法快照、候选有效期和淘汰、修订变化及许可失效作废、全流程期限 |
| 分类与生成 | 只有允许参与的决策可生成，生成可沉默，两阶段各至多调用一次。使用相同的有界快照，无重试 |
| 回复契约 | 有效 JSON、重复及额外字段、空白和超长文本、模型停止状态、工具或函数调用、CQ 操作样式和普通文本投递 |
| 主动预算 | 同群冷却、每群与全局滚动计数、容量及重复拒绝、原子登记、未发送零发言消耗 |
| 并发与投递 | 明确任务优先、三个 Agent 名额独立、共享同群投递保护、失败或回执不明确仍消费一次且不重试 |
| 隔离与结束 | 跨账号及跨群窗口、机器人自身事件过滤、无工具、无个人历史读写及可信回复登记、各阶段关闭清理与日志脱敏 |

```sh
uv run --locked pytest -v tests/test_social_action_runtime.py tests/test_action_gate.py tests/test_social_reply.py tests/test_social_onebot.py tests/test_social_decision.py tests/test_decision_runtime.py tests/test_agent_llm_client.py tests/test_group_context_lifecycle.py
uv run --locked pytest -v tests/test_integration.py -k 'shadow or test_active'
uv lock --check --offline --no-cache
uv run --locked pytest -v
git diff --check
```

继续保留 8 条人工标注的合成分类案例和离线评分。新增主动案例覆盖简短帮助、生成选择沉默、新回复导致快照过时和拒绝 CQ 样式输出。可控时钟、异步调度、Mock LLM 和本地 WebSocket OneBot 客户端用于验证运行边界。真实模型质量按下节另行记录。[D5.2 评分样本](../resources/social_decision_samples.json) · [主动社交样本](../resources/social_active_samples.json)

## Agent Stage D5.3 真实验收

Shadow 和 Active 的逐项真实 QQ 收发、真实 MiniMax 分类与回复质量仍待记录。此前群聊 @ 无响应已由用户确认解决。仅在独立测试配置使用无敏感内容的合成对话，取得本地感知、候选评估、社交分类传输、主动发言和回复生成数据处理许可，并告知成员。沿用 MiniMax 国内接口和 `MiniMax-M3.1-Flash`，使用 `LOG_LEVEL=INFO uv run --locked nb run` 启动并等待 LLBot 连接。NoneBot 插件启动前的 DEBUG 配置日志仍可能输出凭据。

1. 先按 D5.2 步骤在同一测试群比较 `off` 和 `shadow`。确认前者无社交模型请求，后者只分类且手机没有主动消息。按离线评分步骤整理 8 条合成对话分类结果并记录指标。
2. 将明确批准回复生成与主动发言的测试群加入 `SOCIAL_ACTIVE_GROUP_ALLOWLIST`，在独立测试配置启用 `active`。保持 D1、D2 和 D5.1 及相应名单。一个只有前三项许可的对照群应无主动流程。主动路径可在 D3 和 D4 关闭时验证。
3. 发送合成样本中的公开求助。逐组观察手机送达、决策修订、分类和生成调用计数、顶层状态、可用 token 用量及有效回执。判断回复是否正确简短、围绕求助、尊重已出现的答案和私人语境、信息缺失时是否选择沉默。记录实际分类与生成表现，供应商异常及格式无效率单独列出。[主动社交样本](../resources/social_active_samples.json)
4. 在新增候选的观察窗口内，由另一位成员立即发出充分答案，核对分类使用更新后的快照。另起一轮，在分类或生成已开始时补一条有效群消息，核对过时决策作废及手机回复条数。手工无法命中调度边界时，记录未复现并引用本地可控调度用例。每轮使用新的事件，等待冷却或重启专用测试实例。
5. 核对明确任务优先。使用 QQ 选择器发 `@机器人 /agent 任务`，并按需在单独获 D3 授权且已启用 D4 的测试群复验自然任务和同人攒批。在候选观察或生成阶段插入明确任务，核对任务正常走原路由且尚未发送的主动行为作废。回归私聊 `/agent`、`/agent --reset`、固定指令、单独引用及回复后普通消息。若实际 @ 仍无响应，按原诊断步骤记录手机表现和脱敏路由状态。
6. 确认同群冷却内新的已准入候选无主动回复。另启隔离测试实例缩短冷却或把每群及全局发送预算设为 1，分别验证每群和跨群拒绝。重复事件、明确失败、不明确回执和滚动窗口边界以可控模拟为核验依据。
7. 在候选处理时停止测试实例，记录本地任务清理与状态。已发送的模型和 OneBot 请求可能仍在远端完成。关闭测试 Active Mode，按样本记录手机端实际结果、脱敏 `chat_ref`、`decision_id`、`social_action_id`、修订和计数，区分通过、失败、未执行。记录省略原始账号、正文和凭据。

## v0.0.4 Social Policy 封版审查

| 验收类型 | 当前证据 |
| --- | --- |
| 自动化基线 | 1085 项通过，0 失败、0 跳过。使用本地测试环境，未连接真实 QQ 或 MiniMax。 |
| 封版最终回归 | 1105 项通过，0 失败、0 跳过，较基线净增 20 项。离线锁文件检查与 `git diff --check` 通过。 |
| OneBot 模拟 | 回归覆盖结构化 @ 两种入站格式、同包多段正文、@ 其他账号、昵称及引用边界，以及独立授权、观察、限频、取消和投递。 |
| 用户真实 QQ 人工确认 | 用户确认基础功能、Agent、群聊感知和消息攒批体验正常，群聊 @ 无响应问题已解决。 |
| 其他真实 QQ 验收 | D2 隔离及边界、D5.1 门控，以及 Shadow 和 Active 仍按实际逐项记录。整体体验反馈只能支持用户已明确确认的范围。 |
| 真实 MiniMax 社交质量 | 待补真实分类评分及主动回复质量记录。保留 8 条分类样本和 4 条主动社交场景，Mock 仅验证程序边界。 |

封版审查结束时，项目版本、锁文件版本及实际安装版本均为 0.0.3。用户随后批准发布 v0.0.4，Shadow 和 Active 的逐项真实 QQ 记录及 MiniMax 社交质量记录继续标记为待验证。[发布进度](PROGRESS.md#v004-social-policy-发布准备)

本地个人 `.env` 由 Git 忽略。封版核对覆盖 v0.0.3 后的两个提交和待提交文件，核对本地凭据与私人群号是否出现在候选内容、常见密钥格式和本地工件路径。没有发现匹配。应用决策和模型日志记录脱敏元数据。使用临时配置和合成凭据验证，NoneBot 在插件加载前的 DEBUG 配置日志会输出凭据，同样配置使用 INFO 时未输出。真实运行保留 `LOG_LEVEL=INFO`。底层 OneBot 连接状态日志仍可能显示机器人账号，业务限额也不限制上游适配器产生的所有入站传输任务。

| 严重度 | 封版发现和修复 |
| --- | --- |
| 高 | 部分明确 Agent 请求可凭裸整数消息 ID 将异步或异常回执写进历史。私聊、群显式和自然唤醒统一校验完整同步成功回执。新增 WebSocket 与 HTTP 回执回归。 |
| 中 | D3 可将 D1 截断后的正文当作完整任务执行。增加入站全文长度复核，用三档感知上限及多段正文验证超限静默、正好达限仍能执行。 |
| 中 | 重复 OneBot WebSocket 回执可在首个等待对象尚未移除时关闭连接。忽略后续完成结果并保留首个回执，新增重复 echo 回归。 |
| 中 | 无有效 OneBot 超时时，Agent 或主动投递可能持续占用名额。经审核的发送路径默认 30 秒、最多 60 秒，覆盖传输及等待回执。新增 Agent 超时后释放名额且不提交历史，以及主动投递超时无重试的回归。 |
