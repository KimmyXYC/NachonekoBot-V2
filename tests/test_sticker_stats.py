import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.plugin_system.middleware import PluginMiddleware
from plugins import sticker_stats
from utils.postgres import AsyncPostgresDB, BotDatabase


def test_plugin_defaults_and_read_errors():
    db = AsyncPostgresDB()
    db.conn = MagicMock()
    conn = db.conn.acquire.return_value.__aenter__.return_value
    conn.fetchval = AsyncMock(return_value=False)
    conn.execute = AsyncMock()
    name = sticker_stats.__plugin_name__
    asyncio.run(db.ensure_plugin_column(name, sticker_stats.__default_enabled__))
    assert "DEFAULT FALSE" in conn.execute.await_args.args[0]
    assert not asyncio.run(db.get_plugin_enabled(-1, name))
    asyncio.run(db.ensure_plugin_column("stats"))
    assert "DEFAULT TRUE" in conn.execute.await_args.args[0]
    conn.fetchval.side_effect = RuntimeError("settings unavailable")
    assert not asyncio.run(db.get_plugin_enabled(-1, name))
    assert asyncio.run(db.get_plugin_enabled(-1, "stats"))


@pytest.mark.parametrize(
    "chat_type,content_type,enabled,is_bot,sender_chat,expected",
    [
        ("group", "sticker", True, False, None, True),
        ("supergroup", "sticker", True, False, None, True),
        ("group", "sticker", False, False, None, False),
        ("group", "sticker", True, True, None, False),
        ("group", "sticker", True, False, -2, False),
        ("private", "sticker", True, False, None, False),
        ("group", "animation", True, False, None, False),
    ],
)
def test_sticker_dispatch(
    monkeypatch, chat_type, content_type, enabled, is_bot, sender_chat, expected
):
    middleware = PluginMiddleware()
    name = sticker_stats.__plugin_name__
    middleware.mark_toggleable(name)
    asyncio.run(sticker_stats.register_handlers(None, middleware, name))
    assert not middleware.handlers["command"]
    pool = AsyncMock()
    monkeypatch.setattr(BotDatabase, "conn", pool)
    monkeypatch.setattr(
        BotDatabase, "get_plugin_enabled", AsyncMock(return_value=enabled)
    )
    monkeypatch.setattr(
        "app.plugin_system.middleware.get_message_language",
        AsyncMock(return_value="en"),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-1, type=chat_type),
        from_user=SimpleNamespace(id=42, is_bot=is_bot, first_name="Kimmy"),
        content_type=content_type,
        sender_chat=sender_chat,
        sticker=SimpleNamespace(
            file_unique_id="stable",
            file_id="current",
            thumbnail=SimpleNamespace(file_id="preview"),
            emoji="🌸",
        ),
    )
    asyncio.run(middleware.dispatch_message(None, message))
    if expected:
        pool.execute.assert_awaited_once()
        assert pool.execute.await_args.args[1:] == (
            -1,
            42,
            "stable",
            "current",
            "preview",
            "Kimmy",
            "🌸",
        )
    else:
        pool.execute.assert_not_awaited()


def test_setup_database_creates_ranking_index():
    pool = AsyncMock()
    asyncio.run(sticker_stats.setup_database(pool))
    sql = "\n".join(call.args[0] for call in pool.execute.await_args_list)
    assert "idx_sticker_stats_group_user_count" in sql
    assert "(group_id, user_id, count DESC, file_unique_id)" in sql
