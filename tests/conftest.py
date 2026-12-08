from functools import cache
from pathlib import Path

import nonebot
import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def entertainment_plugin(tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.chdir(tmp_path_factory.mktemp("chatbot-unit"))
        nonebot.init(driver="~fastapi", command_start={"/"}, log_level="WARNING")

    @cache
    def load(name):
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.syspath_prepend(str(PROJECT_ROOT))
            plugin = nonebot.load_plugin(f"plugins.{name}")
        assert plugin is not None, f"插件 {name} 加载失败"
        return plugin.module

    return load
