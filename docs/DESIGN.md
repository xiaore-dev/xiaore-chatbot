# 设计

## 启动与消息路径

`uv run nb run` 读取 `pyproject.toml` 中的 Adapter 和插件目录配置。FastAPI 驱动接收 LLBot 或模拟客户端发起的 OneBot V11 反向 WebSocket 连接。Adapter 将私聊事件交给 NoneBot2 分发，Matcher 调用对应的异步 Handler。回复沿同一连接通过 `send_msg` 发送，OneBot 客户端返回 API 回执。

LLBot Auth Token 已通过人工审核，真实 QQ 已登录。服务端联调记录覆盖反向 WebSocket 建连、真实 QQ 私聊事件接收和 `/hello`、`/time` 的处理与 `send_msg` API 调用。手机端的验收标准是实际看到回复，对应结果由用户单独确认。

## 插件

- `plugins/hello.py` 继续注册 `/hello`。
- `plugins/basic.py` 提供 `/help`、`/time`、`/echo` 和 `/status`。帮助内容与实际指令列表同步维护。
- `/echo` 用 `CommandArg` 获取参数，沿用去除首尾空白的行为。回复使用 OneBot 文本段，确保 CQ 码样式的输入按原样显示。
- `/status` 在驱动启动时记录单调时钟，时长按整秒显示。本机日期时间由标准库 `datetime` 获取。

## 模拟客户端

`tests/mock_onebot.py` 分别处理私聊事件构造、消息段显示、WebSocket 往返和终端交互。每个事件和模拟 API 回执使用递增的消息 ID，API 回执原样带回请求的 `echo`。`echo` 用于匹配 API 请求与回执。基础指令发出的 `send_msg` 请求没有触发事件 ID。

交互模式的回复等待按轮次计时。一轮无回复时，终端提示后继续读取输入，WebSocket 连接保持打开。单次命令模式仍将回复超时作为失败。

同一连接上的每条交互输入使用独立的模拟 `user_id`。OneBot V11 Adapter 将私聊发送者的 ID 带入 `send_msg` 的收件人字段，客户端据此找到对应轮次。客户端在等待输入时继续接收 API 请求，回执照常发送。只有当前轮次的回复会显示为 `Bot>`，已结束轮次的回复在发出回执后丢弃。

每轮更换 `user_id` 使现有客户端适合验证无用户状态的指令。同一用户跨轮次的状态无法用这一模式验收。后续多轮对话版本需要支持固定用户身份，并设计在固定身份下区分当前回复和迟到回复的方式。

对于可识别但无法模拟的 API 请求，客户端返回带原 `echo` 的失败回执，并报告 API 调用错误。无法识别为 API 请求的消息按协议错误报告。WebSocket 异常有独立的连接提示。

## 测试隔离

集成测试从临时工作目录初始化独立的 NoneBot2 进程，再加载项目插件。Uvicorn 由系统分配端口，pytest 读取监听就绪日志后建立连接。测试结束时只关闭该测试进程。
