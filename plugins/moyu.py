import json
from dataclasses import dataclass
from pathlib import Path
from random import choice

from nonebot import get_driver, on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent, MessageSegment
from nonebot.params import CommandArg


RESOURCE_PATH = Path(__file__).resolve().parents[1] / "resources" / "moyu.json"
CATEGORIES = frozenset({"程序员", "职场", "生活", "冷幽默"})
MIN_QUOTES = 50


@dataclass(frozen=True)
class Quote:
    id: int
    category: str
    content: str


def load_quotes(path: Path = RESOURCE_PATH) -> tuple[Quote, ...]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise RuntimeError(f"无法读取摸鱼语录资源 {path}：{error}") from error
    except (ValueError, RecursionError) as error:
        raise RuntimeError(f"摸鱼语录资源 {path} 的 UTF-8 JSON 格式无效：{error}") from error

    if not isinstance(data, list):
        raise RuntimeError(f"摸鱼语录资源 {path} 的顶层必须是数组")

    quotes = []
    ids = set()
    contents = set()
    for index, entry in enumerate(data, start=1):
        location = f"摸鱼语录资源 {path} 的第 {index} 条"
        if not isinstance(entry, dict):
            raise RuntimeError(f"{location}必须是对象")
        quote_id, category, content = entry.get("id"), entry.get("category"), entry.get("content")
        if type(quote_id) is not int or quote_id < 1 or quote_id in ids:
            raise RuntimeError(f"{location}需要唯一的正整数 id")
        if not isinstance(category, str) or category not in CATEGORIES:
            raise RuntimeError(f"{location}的 category 无效")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError(f"{location}需要非空的 content")
        content = content.strip()
        if content in contents:
            raise RuntimeError(f"{location}的 content 重复")

        quotes.append(Quote(quote_id, category, content))
        ids.add(quote_id)
        contents.add(content)

    if len(quotes) < MIN_QUOTES:
        raise RuntimeError(f"摸鱼语录资源 {path} 至少需要 {MIN_QUOTES} 条语录")
    missing_categories = CATEGORIES.difference(quote.category for quote in quotes)
    if missing_categories:
        raise RuntimeError(f"摸鱼语录资源 {path} 缺少类别：{'、'.join(sorted(missing_categories))}")

    return tuple(quotes)


def select_quote(quotes: tuple[Quote, ...]) -> Quote:
    return choice(quotes)


async def from_user(event: MessageEvent) -> bool:
    return event.user_id != event.self_id


moyu_cmd = on_command("moyu", rule=from_user, priority=10, block=True, force_whitespace=True)
quotes: tuple[Quote, ...]


@get_driver().on_startup
async def load_moyu_resource() -> None:
    global quotes
    quotes = load_quotes()


@moyu_cmd.handle()
async def handle_moyu(args: Message = CommandArg()) -> None:
    if args.extract_plain_text().strip() or any(not segment.is_text() for segment in args):
        await moyu_cmd.finish("用法：/moyu（随机获取一条摸鱼语录）")

    quote = select_quote(quotes)
    await moyu_cmd.finish(MessageSegment.text(f"摸鱼语录（{quote.category}）\n{quote.content}"))
