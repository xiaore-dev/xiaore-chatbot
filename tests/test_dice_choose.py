from unittest.mock import Mock, call

import pytest


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", (1, 6)),
        (" \t\n", (1, 6)),
        ("2d6", (2, 6)),
        ("3d10", (3, 10)),
        ("1d100", (1, 100)),
        ("10d2", (10, 2)),
        (" 02D006\t", (2, 6)),
    ],
)
def test_parse_dice(entertainment_plugin, text, expected):
    dice = entertainment_plugin("dice")
    assert dice.parse_dice(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "0d6",
        "11d6",
        "1d0",
        "1d1",
        "1d101",
        "-1d6",
        "1d-6",
        "1.5d6",
        "d6",
        "2d6 1d100",
        "2 d6",
        "two dice",
        pytest.param(f"{'9' * 5000}d6", id="oversized-count"),
        pytest.param(f"1d{'9' * 5000}", id="oversized-sides"),
    ],
)
def test_parse_dice_rejects_invalid_input(entertainment_plugin, text):
    dice = entertainment_plugin("dice")
    with pytest.raises(ValueError, match="/dice"):
        dice.parse_dice(text)


def test_roll_dice_draws_once_per_die_with_inclusive_bounds(entertainment_plugin):
    dice = entertainment_plugin("dice")
    randint = Mock(side_effect=[1, 5, 10])

    assert dice.roll_dice(3, 10, randint=randint) == [1, 5, 10]
    assert randint.call_args_list == [call(1, 10)] * 3


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("  火锅\t烧烤\n外卖 火锅", ("火锅", "烧烤", "外卖")),
        (" 火锅 | |烧烤|火锅 | 外卖 | ", ("火锅", "烧烤", "外卖")),
        ("在家写代码| 出去 看电影 ", ("在家写代码", "出去 看电影")),
        ("|".join(str(i) for i in range(20)), tuple(str(i) for i in range(20))),
        (f"{'火' * 50}|烧烤", ("火" * 50, "烧烤")),
    ],
)
def test_parse_options(entertainment_plugin, text, expected):
    choose = entertainment_plugin("choose")
    assert choose.parse_options(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\t | | ",
        "火锅",
        "火锅 火锅",
        "火锅| 火锅 ||",
        "|".join(str(i) for i in range(21)),
        f"{'火' * 51}|烧烤",
    ],
)
def test_parse_options_rejects_invalid_input(entertainment_plugin, text):
    choose = entertainment_plugin("choose")
    with pytest.raises(ValueError, match="/choose"):
        choose.parse_options(text)


def test_choose_draws_from_distinct_options_once(entertainment_plugin):
    choose = entertainment_plugin("choose")
    choice = Mock(return_value="烧烤")

    assert choose.choose_option("火锅 | 火锅 || 烧烤", choice=choice) == "烧烤"
    choice.assert_called_once_with(("火锅", "烧烤"))
