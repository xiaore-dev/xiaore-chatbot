from random import choice

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.params import CommandArg

from chatbot.entertainment import flip_coin as sample_coin


def flip_coin() -> str:
    return sample_coin(choice=choice)


async def from_user(event: MessageEvent) -> bool:
    return event.user_id != event.self_id


coin = on_command("coin", rule=from_user, force_whitespace=True, priority=10, block=True)


@coin.handle()
async def handle_coin(args: Message = CommandArg()) -> None:
    if any(not segment.is_text() for segment in args) or args.extract_plain_text().strip():
        await coin.finish("用法：/coin（抛一枚硬币）")

    await coin.finish(f"硬币结果：{flip_coin()}")
