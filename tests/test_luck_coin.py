from datetime import UTC, date, datetime

import pytest


def test_luck_changes_date_at_shanghai_midnight(entertainment_plugin):
    luck = entertainment_plugin("luck")

    assert luck.shanghai_date(datetime(2026, 12, 7, 15, 59, 59, tzinfo=UTC)) == date(2026, 12, 7)
    assert luck.shanghai_date(datetime(2026, 12, 7, 16, 0, tzinfo=UTC)) == date(2026, 12, 8)


def test_luck_sha256_score_is_stable_for_date_and_user(entertainment_plugin):
    luck = entertainment_plugin("luck")
    today = date(2026, 12, 7)

    assert luck.daily_luck(10002, today) == luck.daily_luck(10002, today) == 71
    assert luck.daily_luck(10003, today) == 20
    assert luck.daily_luck(10002, date(2026, 12, 8)) == 22


@pytest.mark.parametrize(
    ("low", "high", "title"),
    [
        (0, 20, "非酋本酋"),
        (21, 40, "运气欠佳"),
        (41, 60, "平平无奇"),
        (61, 80, "小有好运"),
        (81, 95, "幸运达人"),
        (96, 100, "欧皇附体"),
    ],
)
def test_luck_titles_and_wording_at_score_boundaries(entertainment_plugin, low, high, title):
    luck = entertainment_plugin("luck")
    low_heading, *low_wording = luck.format_luck(low).splitlines()
    high_heading, *high_wording = luck.format_luck(high).splitlines()

    assert low_heading == f"今日人品：{low}/100（{title}）"
    assert high_heading == f"今日人品：{high}/100（{title}）"
    assert low_wording == high_wording
    comment, good, bad = low_wording
    assert comment
    assert good.startswith("宜：") and len(good) > 2
    assert bad.startswith("忌：") and len(bad) > 2


def test_coin_samples_both_sides_independently(entertainment_plugin, monkeypatch):
    coin = entertainment_plugin("coin")
    outcomes = iter((0, 1, 1))

    def choose_side(sides):
        assert sides == ("正面", "反面")
        return sides[next(outcomes)]

    monkeypatch.setattr(coin, "choice", choose_side)

    assert [coin.flip_coin() for _ in range(3)] == ["正面", "反面", "反面"]
