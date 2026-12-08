import json
from unittest.mock import Mock

import pytest


def test_loads_original_quote_resource_from_another_cwd(entertainment_plugin, monkeypatch, tmp_path):
    moyu = entertainment_plugin("moyu")
    monkeypatch.chdir(tmp_path)

    quotes = moyu.load_quotes()

    assert len(quotes) >= 50
    assert {quote.category for quote in quotes} == {"程序员", "职场", "生活", "冷幽默"}
    assert len({quote.id for quote in quotes}) == len(quotes)
    assert len({quote.content for quote in quotes}) == len(quotes)
    assert all(quote.content.strip() for quote in quotes)


def test_missing_quote_resource_is_reported(entertainment_plugin, tmp_path):
    moyu = entertainment_plugin("moyu")
    path = tmp_path / "missing.json"

    with pytest.raises(RuntimeError, match="无法读取摸鱼语录资源.*missing.json"):
        moyu.load_quotes(path)


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"[", "UTF-8 JSON 格式无效"),
        (b"\xff", "UTF-8 JSON 格式无效"),
        ({}, "顶层必须是数组"),
        ([], "至少需要 50 条"),
        ([None], "必须是对象"),
        ([{"category": "生活", "content": "示例语录"}], "唯一的正整数 id"),
        ([{"id": True, "category": "生活", "content": "示例语录"}], "唯一的正整数 id"),
        ([{"id": 1, "category": "其他", "content": "示例语录"}], "category 无效"),
        ([{"id": 1, "category": "生活", "content": " \n\t"}], "非空的 content"),
        ([{"id": 1, "category": "生活"}], "非空的 content"),
        (
            [
                {"id": 1, "category": "生活", "content": "示例语录"},
                {"id": 1, "category": "生活", "content": "另一条语录"},
            ],
            "唯一的正整数 id",
        ),
        (
            [
                {"id": 1, "category": "生活", "content": "示例语录"},
                {"id": 2, "category": "生活", "content": " 示例语录 "},
            ],
            "content 重复",
        ),
        (
            [{"id": i, "category": "生活", "content": f"示例语录 {i}"} for i in range(1, 51)],
            "缺少类别",
        ),
    ],
    ids=[
        "json", "encoding", "top-level", "empty", "entry", "missing-id", "boolean-id",
        "invalid-category", "blank-content", "missing-content", "duplicate-id",
        "duplicate-content", "missing-categories",
    ],
)
def test_invalid_quote_resource_is_reported(entertainment_plugin, tmp_path, data, error):
    moyu = entertainment_plugin("moyu")
    path = tmp_path / "moyu.json"
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(RuntimeError, match=error):
        moyu.load_quotes(path)


def test_random_quote_uses_the_loaded_collection(entertainment_plugin, monkeypatch):
    moyu = entertainment_plugin("moyu")
    quotes = moyu.load_quotes()
    choose = Mock(side_effect=[quotes[0], quotes[-1]])
    monkeypatch.setattr(moyu, "choice", choose)

    assert moyu.select_quote(quotes) == quotes[0]
    assert moyu.select_quote(quotes) == quotes[-1]
    assert choose.call_count == 2
    assert all(call.args == (quotes,) for call in choose.call_args_list)
