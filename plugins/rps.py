from collections.abc import Callable
from random import choice
from typing import Literal

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.params import CommandArg


MOVE_ICONS = {"石头": "✊", "剪刀": "✌️", "布": "✋"}
BEATS = {"石头": "剪刀", "剪刀": "布", "布": "石头"}
RESULT_TEXT = {
    "win": "恭喜，你赢了！",
    "loss": "这局我赢啦，下局再战！",
    "draw": "平局！这回想到一块儿了。",
}
USAGE = (
    "✊ 石头剪刀布\n\n"
    "选一种手势和我比一局。石头胜剪刀，剪刀胜布，布胜石头，相同则平局。\n"
    "出拳方式：/猜拳 石头、/猜拳 剪刀、/猜拳 布"
)


def parse_move(text: str) -> str | None:
    move = text.strip()
    return move if move in MOVE_ICONS else None


def choose_move(*, draw: Callable[[tuple[str, ...]], str] = choice) -> str:
    return draw(tuple(MOVE_ICONS))


def round_result(player_move: str, bot_move: str) -> Literal["win", "loss", "draw"]:
    if player_move == bot_move:
        return "draw"
    if BEATS[player_move] == bot_move:
        return "win"
    return "loss"


def format_round(player_move: str, bot_move: str) -> str:
    result = round_result(player_move, bot_move)
    return (
        "✊ 石头剪刀布\n\n"
        f"你的出拳：{player_move} {MOVE_ICONS[player_move]}\n"
        f"我的出拳：{bot_move} {MOVE_ICONS[bot_move]}\n\n"
        f"结果：{RESULT_TEXT[result]}\n\n"
        "再来一局？输入 /猜拳"
    )


async def from_user(event: MessageEvent) -> bool:
    return event.user_id != event.self_id


rps_cmd = on_command("猜拳", rule=from_user, force_whitespace=True, priority=10, block=True)


@rps_cmd.handle()
async def handle_rps(args: Message = CommandArg()) -> None:
    if any(not segment.is_text() for segment in args):
        await rps_cmd.finish(USAGE)

    player_move = parse_move(args.extract_plain_text())
    if player_move is None:
        await rps_cmd.finish(USAGE)

    await rps_cmd.finish(format_round(player_move, choose_move()))
