import asyncio
import hmac
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app.miniapp.api import MiniApp, authenticate
from app.plugin_system.middleware import PluginMiddleware
from utils.postgres import BotDatabase as db


def signed(uid=42, age=0):
    fields = {
        "auth_date": str(int(time.time()) - age),
        "user": json.dumps({"id": uid}),
        "signature": "test",
    }
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    key = hmac.new(b"WebAppData", b"test-token", "sha256").digest()
    fields["hash"] = hmac.new(key, check.encode(), "sha256").hexdigest()
    return urlencode(fields)


def test_authentication():
    raw = signed()
    assert authenticate(raw, "test-token") == 42
    for invalid in (
        "",
        raw.replace("42", "99"),
        raw + "&auth_date=0",
        signed(age=3602),
        signed(age=-60),
    ):
        with pytest.raises(web.HTTPUnauthorized):
            authenticate(invalid, "test-token")


def test_group_access(monkeypatch):
    monkeypatch.setattr("app.miniapp.api.is_bot_admin", lambda uid: False)
    pool = AsyncMock()
    monkeypatch.setattr(db, "conn", pool)
    pool.fetch.return_value = [{"group_id": -1}, {"group_id": -2}]
    pool.fetchrow.return_value = {
        "stats": True,
        "sticker_stats": False,
        "language": "en",
    }
    bot = AsyncMock(token="test-token")
    person = NS(status="member", can_change_info=False)
    bot.get_chat_member.side_effect = lambda gid, uid: (
        person if gid == -1 else NS(status="left")
    )
    bot.get_chat.return_value = NS(type="group", title="demo")
    registry = PluginMiddleware()
    registry.mark_toggleable("stats")
    registry.mark_toggleable("sticker_stats")
    registry.scheduled_jobs.update(
        {"stats.daily_stats": "daily", "stats.dragon_king": "dragon"}
    )
    service = MiniApp(bot, registry, 99)
    service.rankings.read = AsyncMock(return_value={"rows": []})
    setter = AsyncMock(return_value=True)
    monkeypatch.setattr(db, "set_plugin_enabled", setter)

    async def run():
        async with TestClient(TestServer(service.application())) as client:
            assert (await client.get("/api/groups")).status == 401
            client.session.headers["X-Telegram-Init-Data"] = signed()
            data = await (await client.get("/api/groups")).json()
            assert data["groups"] == [{"id": -1, "title": "demo", "manage": False}]
            assert (await client.get("/api/groups/-2/overview")).status == 403
            path = "/api/groups/-1/"
            bot.get_chat.return_value.photo = NS(small_file_id="private-avatar")
            bot.get_file.return_value = NS(file_size=100, file_path="photo.jpg")
            bot.download_file.return_value = bytes.fromhex("ffd8ff")
            data = await (await client.get("/api/groups")).json()
            assert data["groups"][0]["avatar"].startswith("data:image/jpeg;base64,")
            assert "private-avatar" not in json.dumps(data)
            bot.get_file.assert_awaited_once_with("private-avatar")
            for jobs, expected in [
                ([], []),
                (["stats.daily_stats"], ["speech"]),
                (["stats.dragon_king"], ["dragon"]),
                (["stats.daily_stats", "stats.dragon_king"], ["speech", "dragon"]),
            ]:
                pool.fetch.return_value = [{"job_name": job} for job in jobs]
                overview = await (await client.get(path + "overview")).json()
                assert overview["boards"] == expected
                for name in ("speech", "dragon"):
                    assert (await client.get(path + name)).status == (
                        200 if name in expected else 403
                    )

            assert (await client.get(path + "stickers")).status == 403
            pool.fetchrow.return_value["stats"] = False
            assert (await client.get(path + "dragon")).status == 403
            assert (await client.get(path + "speech")).status == 403
            pool.fetchrow.return_value["sticker_stats"] = True
            assert (await (await client.get(path + "overview")).json())["boards"] == [
                "stickers"
            ]
            assert (await client.get(path + "stickers")).status == 200
            assert (await client.get(path + "settings")).status == 403
            change = {"kind": "plugin", "key": "sticker_stats", "value": True}
            person.status = "administrator"
            assert (await client.patch(path + "settings", json=change)).status == 403
            person.can_change_info = True
            pool.fetch.return_value = []
            for bad in ({"key": "language"}, {"value": "true"}, {"kind": "job"}):
                assert (
                    await client.patch(path + "settings", json=change | bad)
                ).status == 400
            assert (await client.patch(path + "settings", json=change)).status == 200
            setter.assert_awaited_once_with(-1, "sticker_stats", True)
            person.status = "left"
            assert (await client.get(path + "overview")).status == 403
            assert (await client.patch(path + "settings", json=change)).status == 403
            setter.assert_awaited_once()

    asyncio.run(run())


def test_reload_clears_stale_features():
    registry = PluginMiddleware()
    registry.mark_toggleable("stats")
    registry.scheduled_jobs["stats.dragon_king"] = "job.dragon_king"
    registry.clear_handlers()
    assert registry.get_toggleable_plugins() == []
    assert registry.get_toggleable_jobs() == []


def test_sticker_ranking_scope_and_media(monkeypatch):
    pool = AsyncMock()
    monkeypatch.setattr(db, "conn", pool)
    pool.fetch.side_effect = [
        [{"user_id": 17, "name": "Kimmy"}],
        [
            {
                "thumbnail_id": "expired",
                "file_id": "private-file-id",
                "emoji": "🐾",
                "count": 2,
                "total": 30,
                "distinct_count": 13,
            }
        ],
    ]
    bot = AsyncMock()
    bot.get_file.side_effect = [
        RuntimeError("stale thumbnail"),
        NS(file_size=10, file_path="private-path"),
    ]
    bot.download_file.return_value = b"RIFF0000WEBP"
    service = MiniApp(bot, PluginMiddleware(), 99)
    result = asyncio.run(
        service.rankings.read(-100, 42, "stickers", {"page": "1", "user": "17"})
    )
    assert [call.args[0] for call in bot.get_file.await_args_list] == [
        "expired",
        "private-file-id",
    ]
    assert pool.fetch.await_args.args[1:] == (-100, 17, 12)
    assert result["total"] == 30 and result["distinct"] == 13
    assert result["rows"][0]["src"].startswith("data:image/webp;base64,")
    assert "private" not in json.dumps(result)
