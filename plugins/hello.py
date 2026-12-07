from nonebot import on_command

# 注册命令响应器
hello = on_command(
    "hello",
    priority=10,
    block=True,
)


# 注册事件处理函数
@hello.handle()
async def handle_hello():
    await hello.finish("你好，我是你的聊天机器人！")
