import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def plugin(monkeypatch):
    locale = json.loads(
        (ROOT / "utils/i18n/zh-CN/plugins/stats.json").read_text(encoding="utf-8")
    )
    for name in ("utils.postgres", "utils.i18n.runtime", "app.security.permissions"):
        monkeypatch.setitem(sys.modules, name, Mock())
    i18n = SimpleNamespace(_t=lambda key, **kwargs: locale[key].format(**kwargs))
    monkeypatch.setitem(sys.modules, "utils.i18n", i18n)
    spec = importlib.util.spec_from_file_location(
        "stats_for_test", ROOT / "plugins/stats.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "command, mode, limit",
    [
        ("/stats", "range", 20),
        ("/stats 7", "range", 20),
        ("/stats 5h 1", "range", 1),
        ("/stats 7d 50", "range", 50),
        ("/stats 20260225", "date", 20),
        ("/stats@bot 2026-02-25 100", "date", 100),
    ],
)
def test_stats_limit(plugin, command, mode, limit):
    parsed = plugin._parse_stats_args(command)
    assert (parsed["mode"], parsed["limit"]) == (mode, limit)


@pytest.mark.parametrize("arg", ["0", "-1", "1.5", "abc", "101", "5 extra"])
def test_invalid_limit(plugin, arg):
    assert plugin._parse_stats_args(f"/stats 1d {arg}") is None


def test_stats_command_limits_ranking_only(plugin):
    plugin._get_cutoff_hour = AsyncMock(return_value=4)
    conn = plugin.BotDatabase.conn = AsyncMock()
    conn.fetch.return_value = [{"display_name": "Alice", "total": 15}]
    conn.fetchval.return_value = 42
    bot = AsyncMock()
    message = SimpleNamespace(
        text="/stats 7d 1", chat=SimpleNamespace(type="group", id=123)
    )
    asyncio.run(plugin.handle_stats_command(bot, message))

    sql, group, start, end, limit = conn.fetch.await_args.args
    assert "LIMIT $4" in sql and limit == 1
    assert (end.date() - start.date()).days in (6, 7)
    assert conn.fetchval.await_args.args[1:] == (group, start, end)
    reply = bot.reply_to.await_args.args[1]
    assert "1. Alice - 15" in reply
    assert "总计发言: 42" in reply


@pytest.mark.parametrize(
    "notify, previous_user, expected_streak",
    [(False, 42, 4), (False, 7, 1), (True, 42, 4)],
)
def test_dragon_settlement_independent_of_notification(
    plugin, notify, previous_user, expected_streak
):
    conn = plugin.BotDatabase.conn = AsyncMock()
    # Cover every possible cutoff without depending on the test machine's clock.
    conn.fetch.return_value = [
        {"group_id": -1, "stats_cutoff_hour": hour, "notify": notify}
        for hour in range(24)
    ]
    plugin._query_top_speaker = AsyncMock(
        return_value={"user_id": 42, "display_name": "Alice", "total": 25}
    )
    plugin._query_dragon_king_daily = AsyncMock(
        return_value={"user_id": previous_user, "streak_days": 3}
    )
    plugin._upsert_dragon_king_daily = AsyncMock()
    localized = AsyncMock()
    plugin.make_localized_bot_for_chat = AsyncMock(return_value=localized)
    asyncio.run(plugin.handle_dragon_king_schedule(AsyncMock()))
    plugin._upsert_dragon_king_daily.assert_awaited_once()
    group, day, user, name, total, streak = (
        plugin._upsert_dragon_king_daily.await_args.args
    )
    assert (group, user, name, total, streak) == (-1, 42, "Alice", 25, expected_streak)
    plugin._query_dragon_king_daily.assert_awaited_once_with(
        -1, day - plugin.datetime.timedelta(days=1)
    )
    assert localized.send_message.await_count == int(notify)
