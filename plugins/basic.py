from time import monotonic

from nonebot import get_driver, on_command
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.params import CommandArg

from chatbot.entertainment import current_time


help_cmd = on_command("help", priority=10, block=True)
time_cmd = on_command("time", priority=10, block=True)
echo_cmd = on_command("echo", priority=10, block=True)
status_cmd = on_command("status", priority=10, block=True)

started_at: float


@get_driver().on_startup
async def record_startup_time():
    global started_at
    # 用服务启动时的单调时钟作为基准，避免校时影响运行时长。
    started_at = monotonic()


@help_cmd.handle()
async def handle_help():
    await help_cmd.finish(
        "Chatbot 功能列表\n"
        "/hello - 问候\n"
        "/help - 查看帮助\n"
        "/time - 查看当前时间\n"
        "/echo <内容> - 复读纯文本\n"
        "/status - 查看运行状态和时长\n"
        "/luck - 查询今日人品\n"
        "/dice [NdM] - 掷骰子，默认 1d6\n"
        "/coin - 抛硬币\n"
        "/choose <选项> - 用空格或竖线分隔选项\n"
        "/moyu - 随机获取摸鱼语录\n"
        "/猜拳 [石头|剪刀|布] - 玩一局石头剪刀布\n"
        "/agent <任务内容> - 使用 Agent（私聊可直接发文字，群聊需 @机器人），/agent --reset 清空当前会话"
    )


@time_cmd.handle()
async def handle_time():
    await time_cmd.finish(f"当前时间：{current_time()}")


@echo_cmd.handle()
async def handle_echo(args: Message = CommandArg()):
    content = args.extract_plain_text().strip()

    if not content:
        await echo_cmd.finish("请输入需要复读的内容，例如 /echo 你好世界")

    # 强制构造文本段，避免用户输入的 CQ 码被解析成其他消息段。
    await echo_cmd.finish(MessageSegment.text(content))


@status_cmd.handle()
async def handle_status():
    uptime = int(monotonic() - started_at)
    await status_cmd.finish(
        f"运行状态：正常\n当前时间：{current_time()}\n已运行：{uptime} 秒"
    )
