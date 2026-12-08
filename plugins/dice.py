import re

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.params import CommandArg

from chatbot.entertainment import roll_dice


DICE_USAGE = "用法：/dice 或 /dice 2d6\n骰子数量为 1～10，每颗骰子的面数为 2～100。"


async def is_from_user(event: MessageEvent) -> bool:
    return event.user_id != event.self_id


dice_cmd = on_command(
    "dice", rule=is_from_user, force_whitespace=True, priority=10, block=True,
)


def parse_dice(text: str) -> tuple[int, int]:
    text = text.strip()
    if not text:
        return 1, 6

    # 限制有效数字的长度，避免将任意长的参数传给 int。
    match = re.fullmatch(r"0*([0-9]{1,2})[dD]0*([0-9]{1,3})", text)
    if match is None:
        raise ValueError(DICE_USAGE)
    count, sides = map(int, match.groups())
    if not 1 <= count <= 10 or not 2 <= sides <= 100:
        raise ValueError(DICE_USAGE)
    return count, sides


@dice_cmd.handle()
async def handle_dice(args: Message = CommandArg()):
    if any(not segment.is_text() for segment in args):
        await dice_cmd.finish(DICE_USAGE)
    try:
        count, sides = parse_dice(args.extract_plain_text())
    except ValueError:
        await dice_cmd.finish(DICE_USAGE)

    rolls = roll_dice(count, sides)
    individual = "、".join(str(roll) for roll in rolls)
    await dice_cmd.finish(f"掷骰子（{count}d{sides}）：{individual}\n总点数：{sum(rolls)}")
