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
3. 群里发送 `/agent 先调用 add 计算 123+456，得到结果后再调用 add 把上一步的和与 789 相加，最后只回复第二次工具的 sum`。在原群应看到一次 `1368`，同一 `turn_id` 有两条成功的加法执行记录和一次成功投递。
4. 分别发送 `/agent 读取服务器现在的时间`、`/agent 掷 2 颗六面骰并报告点数和总和`、`/agent 抛一次硬币`、`/agent 从火锅、烧烤、外卖中随机选一个`。检查手机 QQ 的结果及对应工具成功记录。骰子要有两个 1～6 的点数及正确总和，硬币应为正面或反面，选项应属于给定列表。
5. 一个群请求仍在推理时，由另一位群成员发第二个 `/agent`。仍有在途推理时应收到忙碌提示，同时不同私聊可发起独立请求。等首轮结束后同群再次发送应能执行。若首轮太快完成，重试以获得实际重叠。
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

待用户执行。只使用明确授权且成员已经知情的测试群，并使用无敏感信息的测试文本与媒体。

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

待用户执行。D1 的完整真实 QQ 验收也待确认。使用已获明确授权且成员知情的测试群，用无敏感信息的受控消息操作。只记录服务端的状态、计数、修订编号和加盐 `chat_ref`，无需抄录消息正文、原始群号、成员 ID 或原始事件。

1. 启动 D1，将 `SOCIAL_CONTEXT_ENABLED` 留为 `false`，在白名单群发一条普通测试消息。核对服务端有 `social_message status=accepted`，没有 `group_context` 写入事件，手机 QQ 没有机器人回复。可再关闭 D1 并单独开启 D2，确认没有写入。
2. 保持 D1 白名单，只在本地测试配置设置 `SOCIAL_CONTEXT_ENABLED=true`。运行 `LOG_LEVEL=INFO uv run --locked nb run`，核对 `group_context_startup status=enabled`，等待 LLBot 连接。由两位成员在同一授权群连续发送受控消息，核对同一 `chat_ref` 下消息数增加、修订编号递增。再向另一个授权群发送单条消息，核对独立 `chat_ref` 和独立消息计数。未授权群、普通私聊及机器人自身消息均不应产生 D2 写入。
3. 在授权群引用窗口内一条受控消息并发送普通回复，核对 `reference=resolved`。随后引用已过期或已因容量被淘汰的消息，核对 `reference=unresolved`。双方都应保持 QQ 静默。若有受控事件重放工具，重放同一条测试消息，确认窗口消息数和修订编号不因重复而增加。手工发送同样文字会产生新 ID。
4. 在测试实例临时把 `SOCIAL_CONTEXT_MAX_MESSAGES` 调小并设置较短的 `SOCIAL_CONTEXT_MESSAGE_TTL`。连续发送超过条数上限的受控消息，核对日志计数未超限。然后停止发消息并等待过期及下一次清理，核对 `event=expired` 和过期计数。再发一条消息并在过期前关闭实例，核对 `event=cleared`、缓存群数降为零及服务正常退出。重启时群窗口从首次写入开始计数。
5. 在授权群先用 `/agent` 建立一个受控标识，再发普通消息并追问，核对原 Stage C 用户会话未被普通群内容改写。复验 `/agent --reset`、`/help` 和 `/dice`，确认命令照常回复且没有 D2 写入。普通消息期间核对没有模型请求记录或 QQ 投递动作。
6. 检查日志只含元数据，结束后关闭测试配置中的 D2。真实运行使用 `LOG_LEVEL=INFO`，NoneBot 启动阶段 DEBUG 配置日志仍可能输出凭据。逐项记录通过、失败或未执行状态。

## Agent Stage D3 本地验收

开发前全量基线 558 项通过，失败和跳过均为 0。D3 验证使用 Mock LLM、可控单调时钟和本地 OneBot 模拟客户端。

D3 新增 81 项单元测试和 21 项 OneBot 模拟用例。关联单元专项 169 项通过，D3 OneBot 专项 21 项通过，最终全量 660 项通过，0 失败、0 跳过。离线锁文件检查和 `git diff --check` 通过。

| 验收项 | 本地覆盖 |
| --- | --- |
| 唤醒信号 | 结构化 @ 当前账号、引用可信回复、两个信号只执行一轮。私聊、自身消息、伪造 CQ 文本、@ 其他人、@ 全体、未知或过期引用以及重复事件保持静默 |
| 授权 | 默认关闭，D1 白名单和独立群传输白名单同时生效。只有本地感知许可时可保留 D2 窗口，不能发给模型 |
| 群上下文 | 发起人独立历史、隔离群窗口、局部成员和引用别名、单次当前消息、完整边界和序列化限制、执行期间不受后续消息影响 |
| Agent 语义 | 原有 `/agent` 和固定指令路由、共享群并发、模型和工具调用、超时取消及资源释放 |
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

待用户执行。D1、D2 的真实 QQ 人工验收也待确认。只使用明确授权向当前 MiniMax 传输近期群聊文本、且已告知成员处理范围的测试群。使用无敏感数据的测试消息。只记录手机实际回复、脱敏 `chat_ref`、`turn_id`、来源、状态和计数。

1. 在测试配置中启用 Agent、D1 和 D2，将两个授权本地感知的群填入 `SOCIAL_GROUP_ALLOWLIST`。`SOCIAL_WAKEUP_ENABLED` 保持关闭时，先对机器人发送结构化 @ 加简单文本任务，确认只感知、不唤醒。再开启 D3，只把获准外部传输的群加入 `SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST`，用 `LOG_LEVEL=INFO uv run --locked nb run` 重启。群只在 D1 名单内时，确认可出现 D2 写入，但没有模型调用和机器人回复。
2. 在两份名单均包含的群中，用 QQ 的原生 @ 选择机器人并问一个受控问题，例如请用 `add` 算 2 加 3。核对一条群回复、同一个 `turn_id` 下的 `source=mention`、模型及工具状态、有效投递和消息登记。发普通文本、机器人昵称、伪造 CQ 字符串、@ 其他成员、@ 全体、只有 @ 或只有媒体的消息，确认均无唤醒模型调用及回复。
3. 引用步骤 2 的已确认回复并继续问一个带文本的问题。核对 `source=reply_to_bot` 和一条回复。再用显式 `/agent` 生成一条成功群回复并引用，确认同样可唤醒。在引用消息内再显式 @ 当前机器人，核对只启动一个 turn。同群引用其他成员、固定指令回复或仅引用不写任务时保持静默。用短 `SOCIAL_BOT_MESSAGE_TTL` 的测试实例验证超期引用保持静默，受控重放同一事件时不出现第二次执行。
4. 由两位成员用普通消息提供无敏感信息的近期线索，再让其中一人 @ 机器人询问该线索。查看 `agent_social_input` 的修订、条数及字符数。再用同一人的 `/agent` 检查自然唤醒的任务和最终回复已进入自己的历史。用不同账号、另一群或私聊执行 `/agent`，复核用户及群隔离，且普通群线索不会额外注入显式命令。复验 `/agent --reset`、`/help`、`/dice`。
5. 在一个 Agent 请求尚未结束时，于同群用另一个入口触发，核对只有一次忙碌回应。两次请求之间发普通群消息，核对 D1/D2 仍记录接收。首轮结束后核对 `agent_slot status=released`，再发新请求确认可完成。其他群可独立处理。
6. 查看投递及登记日志，只核对标识与状态。故障回执和投递确认边界以本地 OneBot 模拟为准。测试后关闭测试配置的 D3，保留必要的脱敏验收记录。真实运行继续保持 `LOG_LEVEL=INFO`，NoneBot 插件加载前的 DEBUG 配置日志仍可能泄露凭据。
