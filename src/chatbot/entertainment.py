import random
from collections.abc import Callable, Sequence
from datetime import datetime


def current_time() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def roll_dice(
    count: int,
    sides: int,
    *,
    randint: Callable[[int, int], int] = random.randint,
) -> list[int]:
    return [randint(1, sides) for _ in range(count)]


def flip_coin(*, choice: Callable[[tuple[str, ...]], str] = random.choice) -> str:
    return choice(("正面", "反面"))


def random_choice(options: Sequence[str]) -> str:
    return random.choice(options)
