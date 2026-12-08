from collections.abc import Callable

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent, MessageSegment
from nonebot.params import CommandArg

from chatbot.entertainment import random_choice


CHOOSE_USAGE = (
    "用法：/choose 火锅 烧烤 外卖 或 /choose 在家写代码|出去看电影\n"
    "请提供 2～20 个不同选项，每项最多 50 个字符。"
)


async def is_from_user(event: MessageEvent) -> bool:
    return event.user_id != event.self_id


choose_cmd = on_command(
    "choose", rule=is_from_user, force_whitespace=True, priority=10, block=True,
)


def parse_options(text: str) -> tuple[str, ...]:
    parts = text.split("|") if "|" in text else text.split()
    options = dict.fromkeys(part.strip() for part in parts)
    options.pop("", None)
    if not 2 <= len(options) <= 20 or any(len(option) > 50 for option in options):
        raise ValueError(CHOOSE_USAGE)
    return tuple(options)


def choose_option(
    text: str,
    *,
    choice: Callable[[tuple[str, ...]], str] = random_choice,
) -> str:
    return choice(parse_options(text))


@choose_cmd.handle()
async def handle_choose(args: Message = CommandArg()):
    if any(not segment.is_text() for segment in args):
        await choose_cmd.finish(CHOOSE_USAGE)
    try:
        option = choose_option(args.extract_plain_text())
    except ValueError:
        await choose_cmd.finish(CHOOSE_USAGE)

    await choose_cmd.finish(MessageSegment.text(f"我选：{option}"))
