from datetime import UTC, date, datetime
from hashlib import sha256
from zoneinfo import ZoneInfo

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.params import CommandArg


SHANGHAI = ZoneInfo("Asia/Shanghai")
LUCK_LEVELS = (
    (20, "非酋本酋", "今天的好运可能还在加载。", "提前保存文件", "挑战最后一班公交"),
    (40, "运气欠佳", "给计划留一点缓冲时间。", "带上备用雨伞", "卡点出门"),
    (60, "平平无奇", "普通的一天也值得加个鸡腿。", "清空一个待办", "反复刷新物流"),
    (80, "小有好运", "今天的小事大概会比预想顺利。", "尝试新菜单", "把充电留到最后一格"),
    (95, "幸运达人", "可以给那件一直想做的小事开个头了。", "翻开一本新书", "把提醒全设成稍后"),
    (100, "欧皇附体", "今天连耳机线都可能自己理顺。", "和朋友分享好消息", "把好运全花在选壁纸上"),
)


def shanghai_date(now: datetime) -> date:
    return now.astimezone(SHANGHAI).date()


def daily_luck(user_id: int, day: date) -> int:
    seed = f"{day.isoformat()}:{user_id}".encode("utf-8")
    return int.from_bytes(sha256(seed).digest(), "big") % 101


def format_luck(score: int) -> str:
    for maximum, title, comment, good, bad in LUCK_LEVELS:
        if 0 <= score <= maximum:
            return f"今日人品：{score}/100（{title}）\n{comment}\n宜：{good}\n忌：{bad}"
    raise ValueError("人品分数必须在 0～100 之间")


async def from_user(event: MessageEvent) -> bool:
    return event.user_id != event.self_id


luck = on_command("luck", rule=from_user, force_whitespace=True, priority=10, block=True)


@luck.handle()
async def handle_luck(event: MessageEvent, args: Message = CommandArg()) -> None:
    if any(not segment.is_text() for segment in args) or args.extract_plain_text().strip():
        await luck.finish("用法：/luck（查询今日人品）")

    score = daily_luck(event.user_id, shanghai_date(datetime.now(UTC)))
    await luck.finish(format_luck(score))
