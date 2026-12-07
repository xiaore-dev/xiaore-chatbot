# 测试计划

| 范围 | 验收标准 |
| --- | --- |
| 指令 | `/hello` 返回原问候。`/help` 仅列出五条已实现指令。`/time` 返回有效且格式正确的本机日期时间。`/echo` 返回中英文纯文本，空白参数显示用法。`/status` 返回状态、日期时间和非负运行时长。未知指令无回复。 |
| 模拟客户端 | 私聊事件能通过 OneBot V11 模型校验，消息 ID 递增，消息段按顺序转为可读文本，回执与请求的 `echo` 一致。命令行能解析模式、地址和超时，连接关闭与超时有明确结果。 |
| 集成 | 模拟客户端通过真实本地 WebSocket 触发 Adapter、Matcher、Handler 和 `send_msg`，可在同一连接上多轮交互，`/exit`、EOF 和 Ctrl+C 正常退出。Ctrl+C 测试还检查终端状态恢复。 |
| 超时回归 | 交互模式输入 `nihao` 后提示无回复，接着在同一连接上执行 `/hello`。单次模式等待回复超时应以非零退出码结束。迟到回复应得到正确的 API 回执且与后续输入保持独立。连接异常与 API 调用失败应输出各自的错误提示。 |

```sh
uv run --locked pytest -v
uv run --locked pytest -v tests/test_mock_onebot.py
uv run --locked pytest -v tests/test_integration.py
```

单元测试使用替身 WebSocket。集成测试绑定系统分配的环回端口，等待服务明确就绪后连接，不使用现有的 `8090` 服务。时间断言检查格式和字段，未知指令使用有界的接收等待。

## 模拟客户端人工复验

启动独立测试实例，按 README 中的命令检查单次模式、交互模式和 Ctrl+C。交互模式可设置 `--timeout 1`，依次输入 `nihao`、`/hello` 和 `/exit`，在每条输入之间等待提示或回复。当前每轮使用独立的模拟 `user_id`。

## 真实 QQ 私聊验收

| 证据或验收项 | 状态 |
| --- | --- |
| LLBot Auth Token 人工审核、真实 QQ 登录 | 用户已确认成功。 |
| 反向 WebSocket 建连、真实私聊事件到达 | 据已有服务端联调记录，已通过。 |
| `/hello`、`/time` 的 Matcher、Handler 和 `send_msg` API 调用 | 据已有服务端联调记录，已完成。 |
| 手机 QQ 私聊界面收到 `/hello`、`/time` 的回复 | 待用户确认。 |
| `/help`、`/echo`、`/status` 的真实 QQ 私聊收发 | 待验证。验收时依照上表的指令标准核对回复。 |
