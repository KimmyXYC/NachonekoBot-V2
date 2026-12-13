import asyncio
import base64
import hmac
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from app.miniapp.api import MiniApp, authenticate
from app.miniapp.rankings import Rankings, MAX_PREVIEW_BYTES
from app.plugin_system.middleware import PluginMiddleware
from utils.yaml import BotConfig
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
            # Both rankings stay accessible even when no scheduled jobs are enabled.
            pool.fetch.return_value = []
            overview = await (await client.get(path + "overview")).json()
            assert overview["boards"] == ["speech", "dragon"]
            for name in ("speech", "dragon"):
                assert (await client.get(path + name)).status == 200

            pool.fetch.return_value = [
                {"job_name": job} for job in registry.scheduled_jobs
            ]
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


@pytest.fixture
def local_bot(monkeypatch):
    monkeypatch.setitem(
        BotConfig, "botapi", {"enable": True, "api_server": "http://127.0.0.1:8081"}
    )
    return AsyncMock()


@pytest.mark.parametrize("extension, mime", [("jpg", "jpeg"), ("webp", "webp")])
def test_local_avatar_and_sticker(local_bot, tmp_path, extension, mime):
    path = tmp_path / f"file.{extension}"
    Image.new("RGB", (16, 16), "red").save(path)
    local_bot.get_file.return_value = NS(file_size=None, file_path=str(path))
    result = asyncio.run(Rankings(local_bot).preview("media"))
    assert (
        result
        == f"data:image/{mime};base64," + base64.b64encode(path.read_bytes()).decode()
    )
    local_bot.download_file.assert_not_awaited()


def test_missing_local_thumbnail_falls_back_to_original(local_bot, tmp_path):
    path = tmp_path / "sticker.webp"
    Image.new("RGB", (16, 16)).save(path)
    local_bot.get_file.side_effect = [
        NS(file_size=None, file_path=str(tmp_path / "missing.webp")),
        NS(file_size=None, file_path=str(path)),
    ]
    result = asyncio.run(
        Rankings(local_bot).sticker_preview(
            {"thumbnail_id": "thumb", "file_id": "original"}
        )
    )
    assert result.startswith("data:image/webp;base64,")
    local_bot.download_file.assert_not_awaited()


def test_local_preview_size_and_disabled_mode(local_bot, tmp_path, monkeypatch):
    path = tmp_path / "large.jpg"
    path.write_bytes(bytes.fromhex("ffd8") + bytes(MAX_PREVIEW_BYTES))
    local_bot.get_file.return_value = NS(file_size=None, file_path=str(path))
    assert asyncio.run(Rankings(local_bot).preview("large")) is None
    monkeypatch.setitem(BotConfig, "botapi", {"enable": False})
    Image.new("RGB", (16, 16)).save(path)
    assert asyncio.run(Rankings(local_bot).preview("disabled")) is None
    local_bot.download_file.assert_not_awaited()


def test_local_server_relative_path_uses_http(local_bot):
    local_bot.get_file.return_value = NS(file_size=3, file_path="photos/file.jpg")
    local_bot.download_file.return_value = bytes.fromhex("ffd8ff")
    assert asyncio.run(Rankings(local_bot).preview("avatar")).startswith(
        "data:image/jpeg;"
    )
    local_bot.download_file.assert_awaited_once_with("photos/file.jpg")


def test_optional_setting_descriptions(monkeypatch):
    pool = AsyncMock()
    pool.fetch.return_value = []
    monkeypatch.setattr(db, "conn", pool)
    from utils.i18n import service as i18n

    monkeypatch.setattr(
        i18n,
        "_PLUGIN_CACHE",
        {
            "zh-CN:stats": {
                "meta.display_name": "统计",
                "meta.setting_description": "  发言次数  ",
                "job.dragon_king": "龙王推送",
                "job.dragon_king.description": "只控制通知",
                "job.daily_stats": "每日推送",
            },
            "zh-CN:sticker_stats": {
                "meta.display_name": "贴纸",
                "meta.setting_description": "  ",
            },
            "en:stats": {},
        },
    )
    service = MiniApp(None, PluginMiddleware(), 99)
    result = asyncio.run(
        service.settings(
            -1,
            {"language": "zh-CN", "stats": True},
            {"stats": "统计", "sticker_stats": "贴纸"},
            {
                "stats.dragon_king": "job.dragon_king",
                "stats.daily_stats": "job.daily_stats",
            },
        )
    )
    assert {
        item["key"]: item["description"] for item in result["plugins"] + result["jobs"]
    } == {
        "stats": "发言次数",
        "sticker_stats": None,
        "stats.daily_stats": None,
        "stats.dragon_king": "只控制通知",
    }
