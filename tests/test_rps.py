from unittest.mock import Mock, call

import pytest


@pytest.mark.parametrize(
    ("player_move", "bot_move", "expected"),
    [
        ("石头", "石头", "draw"),
        ("石头", "剪刀", "win"),
        ("石头", "布", "loss"),
        ("剪刀", "石头", "loss"),
        ("剪刀", "剪刀", "draw"),
        ("剪刀", "布", "win"),
        ("布", "石头", "win"),
        ("布", "剪刀", "loss"),
        ("布", "布", "draw"),
    ],
    ids=[
        "rock-rock", "rock-scissors", "rock-paper",
        "scissors-rock", "scissors-scissors", "scissors-paper",
        "paper-rock", "paper-scissors", "paper-paper",
    ],
)
def test_rps_all_move_combinations(entertainment_plugin, player_move, bot_move, expected):
    rps = entertainment_plugin("rps")

    assert rps.round_result(player_move, bot_move) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("石头", "石头"),
        ("剪刀", "剪刀"),
        ("布", "布"),
        (" \t布\n　", "布"),
        ("", None),
        (" \t\n", None),
        ("锤子", None),
        ("石头 剪刀", None),
        ("石头布", None),
    ],
    ids=["rock", "scissors", "paper", "trim", "empty", "blank", "invalid", "extra", "attached"],
)
def test_rps_parses_one_exact_move(entertainment_plugin, text, expected):
    rps = entertainment_plugin("rps")

    assert rps.parse_move(text) == expected


def test_rps_default_random_move_is_legal(entertainment_plugin):
    rps = entertainment_plugin("rps")

    assert rps.choose_move() in {"石头", "剪刀", "布"}


def test_rps_draws_from_same_three_moves_each_round(entertainment_plugin):
    rps = entertainment_plugin("rps")
    draw = Mock(side_effect=["石头", "剪刀", "布"])

    assert [rps.choose_move(draw=draw) for _ in range(3)] == ["石头", "剪刀", "布"]
    assert draw.call_args_list == [call(("石头", "剪刀", "布"))] * 3


@pytest.mark.parametrize(
    ("player_move", "bot_move", "player_label", "bot_label", "result_text"),
    [
        ("石头", "剪刀", "石头 ✊", "剪刀 ✌️", "恭喜，你赢了！"),
        ("剪刀", "石头", "剪刀 ✌️", "石头 ✊", "这局我赢啦，下局再战！"),
        ("布", "布", "布 ✋", "布 ✋", "平局！这回想到一块儿了。"),
    ],
    ids=["win", "loss", "draw"],
)
def test_rps_formats_actual_moves_and_result(
    entertainment_plugin, player_move, bot_move, player_label, bot_label, result_text,
):
    rps = entertainment_plugin("rps")

    assert rps.format_round(player_move, bot_move) == (
        "✊ 石头剪刀布\n\n"
        f"你的出拳：{player_label}\n"
        f"我的出拳：{bot_label}\n\n"
        f"结果：{result_text}\n\n"
        "再来一局？输入 /猜拳"
    )
