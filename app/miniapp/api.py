import asyncio
import hmac
import json
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from loguru import logger
from telebot.asyncio_helper import ApiTelegramException

from app.security.permissions import is_bot_admin
from utils.i18n import optional_plugin_t, plugin_t, supported_languages
from utils.postgres import BotDatabase as db
from .rankings import Rankings

STATIC = Path(__file__).resolve().parents[2] / "frontend"
GROUPS_SCAN_LIMIT = 200
GROUPS_LIVE_BUDGET = 40
CHAT_INFO_TTL = 300
DEAD_GROUP_TTL = 600
MEMBER_CACHE_TTL = 60
MAX_CHAT_CACHE = 4096
MAX_MEMBER_CACHE = 8192
ACCESS_CONCURRENCY = 12


def _is_bot_chat_error(exc: ApiTelegramException) -> bool:
    if exc.error_code == 403:
        return True
    if exc.error_code == 400:
        desc = (getattr(exc, "description", None) or str(exc)).lower()
        return any(
            marker in desc
            for marker in (
                "chat not found",
                "upgraded to a supergroup",
                "bot was kicked",
                "not a member",
                "channel_private",
                "chat_write_forbidden",
            )
        )
    return False


def authenticate(raw, token):
    try:
        pairs = parse_qsl(raw, strict_parsing=True, max_num_fields=32)
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError
        signature = bytes.fromhex(fields.pop("hash"))
        data = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        if not hmac.compare_digest(
            hmac.digest(secret, data.encode(), "sha256"), signature
        ):
            raise ValueError
        if not -30 <= time.time() - int(fields["auth_date"]) <= 3600:
            raise ValueError
        uid = json.loads(fields["user"])["id"]
        if type(uid) is not int or uid <= 0:
            raise ValueError
        return uid
    except (KeyError, TypeError, ValueError):
        raise web.HTTPUnauthorized() from None


def active(member):
    return member.status in ("creator", "administrator", "member") or (
        member.status == "restricted" and member.is_member
    )


def can_manage(member):
    return member.status == "creator" or (
        member.status == "administrator" and bool(member.can_change_info)
    )


class MiniApp:
    def __init__(self, bot, middleware, bot_id):
        self.bot = bot
        self.bot_id = int(bot_id)
        self.registry = middleware
        self.slots = asyncio.Semaphore(ACCESS_CONCURRENCY)
        self.rankings = Rankings(bot)
        self.recent = OrderedDict()
        self.chat_cache = OrderedDict()
        self.member_cache = OrderedDict()
        self._chat_inflight = {}

    def _chat_cache_get(self, gid: int):
        item = self.chat_cache.get(gid)
        if item is None:
            return None
        status, info, exp = item
        if time.monotonic() < exp:
            self.chat_cache.move_to_end(gid)
            return status, info
        self.chat_cache.pop(gid, None)
        return None

    def _chat_cache_set(self, gid: int, status: str, info):
        ttl = CHAT_INFO_TTL if status == "active" else DEAD_GROUP_TTL
        self.chat_cache[gid] = (status, info, time.monotonic() + ttl)
        self.chat_cache.move_to_end(gid)
        while len(self.chat_cache) > MAX_CHAT_CACHE:
            self.chat_cache.popitem(last=False)

    def _member_cache_get(self, gid: int, uid: int):
        key = (gid, uid)
        item = self.member_cache.get(key)
        if item is None:
            return False, None
        entry, exp = item
        if time.monotonic() < exp:
            self.member_cache.move_to_end(key)
            return True, entry
        self.member_cache.pop(key, None)
        return False, None

    def _member_cache_set(self, gid: int, uid: int, entry):
        key = (gid, uid)
        self.member_cache[key] = (entry, time.monotonic() + MEMBER_CACHE_TTL)
        self.member_cache.move_to_end(key)
        while len(self.member_cache) > MAX_MEMBER_CACHE:
            self.member_cache.popitem(last=False)

    def _format_group_item(
        self, gid: int, title: str, manage: bool, photo_id, uid: int, *, with_avatar
    ):
        result = {"id": gid, "title": title, "manage": manage}
        if with_avatar and photo_id:
            avatar = self.rankings.register_file_media(photo_id, uid)
            if avatar:
                result["avatar"] = avatar
        return result

    async def _fetch_chat_info(self, gid: int, *, force: bool = False):
        if not force:
            cached = self._chat_cache_get(gid)
            if cached is not None:
                return cached
        existing = self._chat_inflight.get(gid)
        if existing is not None and not force:
            return await asyncio.shield(existing)

        async def _load():
            if not force:
                rechecked = self._chat_cache_get(gid)
                if rechecked is not None:
                    return rechecked
            try:
                bot_member, chat = await asyncio.gather(
                    self.bot.get_chat_member(gid, self.bot_id),
                    self.bot.get_chat(gid),
                )
            except ApiTelegramException as exc:
                if exc.error_code in (400, 403):
                    self._chat_cache_set(gid, "inactive", None)
                    return "inactive", None
                raise
            if not active(bot_member) or chat.type not in ("group", "supergroup"):
                self._chat_cache_set(gid, "inactive", None)
                return "inactive", None
            photo = getattr(chat, "photo", None)
            info = {
                "title": chat.title,
                "photo_id": getattr(photo, "small_file_id", None),
            }
            self._chat_cache_set(gid, "active", info)
            return "active", info

        task = asyncio.create_task(_load())
        self._chat_inflight[gid] = task

        def _cleanup(done_task):
            if self._chat_inflight.get(gid) is done_task:
                self._chat_inflight.pop(gid, None)
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def discover_group(self, gid: int, uid: int, *, refresh: bool = False):
        if not refresh:
            chat_entry = self._chat_cache_get(gid)
            if chat_entry is not None and chat_entry[0] == "inactive":
                return None
            hit, cached = self._member_cache_get(gid, uid)
            if hit:
                if cached is None:
                    return None
                return self._format_group_item(
                    gid,
                    cached["title"],
                    cached["manage"],
                    cached["photo_id"],
                    uid,
                    with_avatar=True,
                )

        async with self.slots:
            async with asyncio.timeout(8):
                try:
                    member = await self.bot.get_chat_member(gid, uid)
                except ApiTelegramException as exc:
                    if exc.error_code in (400, 403):
                        if _is_bot_chat_error(exc):
                            self._chat_cache_set(gid, "inactive", None)
                        self._member_cache_set(gid, uid, None)
                        return None
                    raise
                if not active(member):
                    self._member_cache_set(gid, uid, None)
                    return None
                status, info = await self._fetch_chat_info(gid, force=refresh)
                if status != "active":
                    self._member_cache_set(gid, uid, None)
                    return None
                manage = can_manage(member) or is_bot_admin(uid)
                entry = {
                    "title": info["title"],
                    "manage": manage,
                    "photo_id": info["photo_id"],
                }
                self._member_cache_set(gid, uid, entry)
                return self._format_group_item(
                    gid,
                    info["title"],
                    manage,
                    info["photo_id"],
                    uid,
                    with_avatar=True,
                )

    @web.middleware
    async def guard(self, request, handler):
        try:
            if request.path.startswith("/api/media/"):
                verified = self.rankings.verify_media(
                    request.path.removeprefix("/api/media/")
                )
                if verified is None:
                    raise web.HTTPForbidden()
                request["media_key"], request["uid"] = verified
                bucket, limit = "media", 120
            elif request.path.startswith("/api/"):
                request["uid"] = authenticate(
                    request.headers.get("X-Telegram-Init-Data", ""), self.bot.token
                )
                is_groups = request.path == "/api/groups"
                bucket, limit = ("groups", 20) if is_groups else ("api", 30)
            else:
                bucket = None
            if bucket is not None:
                # Bound Telegram fan-out per signed user.
                key = (request["uid"], bucket)
                now = time.monotonic()
                start, count = self.recent.pop(key, (now, 0))
                if now - start >= 10:
                    start, count = now, 0
                self.recent[key] = (start, count + 1)
                if len(self.recent) > 4096:
                    self.recent.popitem(last=False)
                if count >= limit:
                    raise web.HTTPTooManyRequests()
            response = await handler(request)
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.warning("Mini App request failed: {}", type(exc).__name__)
            raise web.HTTPServiceUnavailable() from None
        response.headers.setdefault("Cache-Control", "private, no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' https://telegram.org; img-src 'self' data:; media-src 'self' data:; style-src 'self' 'unsafe-inline'; base-uri 'none'; object-src 'none'"
        )
        return response

    async def access(self, gid, uid, *, with_avatar=False, eager=False):
        async with self.slots:
            try:
                async with asyncio.timeout(8):
                    if eager:
                        member, bot_member, chat = await asyncio.gather(
                            self.bot.get_chat_member(gid, uid),
                            self.bot.get_chat_member(gid, self.bot_id),
                            self.bot.get_chat(gid),
                        )
                        if not active(bot_member) or chat.type not in (
                            "group",
                            "supergroup",
                        ):
                            self._chat_cache_set(gid, "inactive", None)
                            self.member_cache.pop((gid, uid), None)
                            raise web.HTTPForbidden()
                        if not active(member):
                            self.member_cache.pop((gid, uid), None)
                            raise web.HTTPForbidden()
                    else:
                        member, bot_member = await asyncio.gather(
                            self.bot.get_chat_member(gid, uid),
                            self.bot.get_chat_member(gid, self.bot_id),
                        )
                        if not active(bot_member):
                            self._chat_cache_set(gid, "inactive", None)
                            self.member_cache.pop((gid, uid), None)
                            raise web.HTTPForbidden()
                        if not active(member):
                            self.member_cache.pop((gid, uid), None)
                            raise web.HTTPForbidden()
                        chat = await self.bot.get_chat(gid)
                        if chat.type not in ("group", "supergroup"):
                            self._chat_cache_set(gid, "inactive", None)
                            self.member_cache.pop((gid, uid), None)
                            raise web.HTTPForbidden()
                    photo = getattr(chat, "photo", None)
                    photo_id = getattr(photo, "small_file_id", None)
                    manage = can_manage(member) or is_bot_admin(uid)
                    self._chat_cache_set(
                        gid, "active", {"title": chat.title, "photo_id": photo_id}
                    )
                    self._member_cache_set(
                        gid,
                        uid,
                        {"title": chat.title, "manage": manage, "photo_id": photo_id},
                    )
                    return self._format_group_item(
                        gid,
                        chat.title,
                        manage,
                        photo_id,
                        uid,
                        with_avatar=with_avatar,
                    )
            except ApiTelegramException as exc:
                if exc.error_code in (400, 403):
                    if _is_bot_chat_error(exc):
                        self._chat_cache_set(gid, "inactive", None)
                    self.member_cache.pop((gid, uid), None)
                    raise web.HTTPForbidden() from None
                raise

    async def media(self, request):
        media_key = request["media_key"]
        etag = f'"{media_key}"'
        if (
            request.headers.get("If-None-Match") == etag
            and self.rankings._cache_get(media_key) is not None
        ):
            return web.Response(
                status=304,
                headers={
                    "Cache-Control": "private, max-age=600, immutable",
                    "ETag": etag,
                },
            )
        media = await self.rankings.resolve_media(media_key)
        if media is None:
            return web.Response(
                status=404, headers={"Cache-Control": "private, max-age=60"}
            )
        mime, data = media
        return web.Response(
            body=data,
            content_type=mime,
            headers={
                "Cache-Control": "private, max-age=600, immutable",
                "ETag": etag,
            },
        )

    async def groups(self, request):
        offset = request.query.get("offset", "0")
        if not offset.isdecimal() or len(offset) > 8:
            raise web.HTTPBadRequest()
        refresh = request.query.get("refresh") == "1"
        rows = await db.conn.fetch(
            "SELECT group_id FROM setting WHERE group_id < 0 ORDER BY group_id DESC LIMIT $1 OFFSET $2",
            GROUPS_SCAN_LIMIT + 1,
            int(offset),
        )
        uid = request["uid"]
        batch = []
        live_count = 0
        for r in rows[:GROUPS_SCAN_LIMIT]:
            gid = r["group_id"]
            needs_live = True
            if not refresh:
                chat_entry = self._chat_cache_get(gid)
                if (
                    chat_entry is not None and chat_entry[0] == "inactive"
                ) or self._member_cache_get(gid, uid)[0]:
                    needs_live = False
            if needs_live:
                if live_count >= GROUPS_LIVE_BUDGET:
                    break
                live_count += 1
            batch.append(gid)
        results = await asyncio.gather(
            *(self.discover_group(gid, uid, refresh=refresh) for gid in batch),
            return_exceptions=True,
        )
        return web.json_response(
            {
                "groups": [item for item in results if isinstance(item, dict)],
                "partial": any(
                    isinstance(item, Exception)
                    and not isinstance(item, web.HTTPForbidden)
                    for item in results
                ),
                "next": int(offset) + len(batch) if len(batch) < len(rows) else None,
                "uid": uid,
            }
        )

    async def group(self, request):
        if len(request.match_info["gid"]) > 17:
            raise web.HTTPBadRequest()
        gid = int(request.match_info["gid"])
        uid = request["uid"]
        row = await db.conn.fetchrow("SELECT * FROM setting WHERE group_id=$1", gid)
        if not row:
            raise web.HTTPForbidden()
        group = await self.access(gid, uid, eager=True)
        section = request.match_info["section"]
        plugins = dict(self.registry.get_toggleable_plugins())
        jobs = dict(self.registry.get_toggleable_jobs())
        if section == "settings":
            if not group["manage"]:
                raise web.HTTPForbidden()
            if request.method == "PATCH":
                await self.update(gid, request, plugins, jobs)
                row = await db.conn.fetchrow(
                    "SELECT * FROM setting WHERE group_id=$1", gid
                )
            return web.json_response(await self.settings(gid, row, plugins, jobs))
        if request.method != "GET":
            raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        enabled = [
            k for k in ("stats", "sticker_stats") if k in plugins and row.get(k) is True
        ]
        boards = ["speech", "dragon"] if "stats" in enabled else []
        if "sticker_stats" in enabled:
            boards.append("stickers")
        if section == "overview":
            return web.json_response({**group, "enabled": enabled, "boards": boards})
        if section not in ("speech", "dragon", "stickers"):
            raise web.HTTPNotFound()
        if section not in boards:
            raise web.HTTPForbidden()
        return web.json_response(
            await self.rankings.read(gid, uid, section, request.query)
        )

    async def settings(self, gid, row, plugins, jobs):
        states = await db.conn.fetch(
            "SELECT job_name,enabled FROM scheduled_jobs WHERE group_id=$1", gid
        )
        enabled = {r["job_name"]: r["enabled"] for r in states}

        lang = "zh-CN"

        def description(name, key):
            return (optional_plugin_t(name, key, lang) or "").strip() or None

        def label(name, key, fallback):
            translated = plugin_t(name, key, lang)
            return fallback if translated == key else translated

        return {
            "plugins": [
                {
                    "key": k,
                    "label": label(k, "meta.display_name", v),
                    "description": description(k, "meta.setting_description"),
                    "value": bool(row.get(db._sanitize_plugin_column(k))),
                }
                for k, v in sorted(plugins.items())
            ],
            "jobs": [
                {
                    "key": k,
                    "label": label(k.split(".")[0], v, k),
                    "description": description(k.split(".")[0], f"{v}.description"),
                    "value": enabled.get(k, False),
                }
                for k, v in sorted(jobs.items())
            ],
            "languages": supported_languages(),
            "language": row["language"],
            "cutoff": row.get("stats_cutoff_hour") if "stats" in plugins else None,
        }

    async def update(self, gid, request, plugins, jobs):
        try:
            body = await request.json()
            kind, key, value = body["kind"], body["key"], body["value"]
            if not isinstance(key, str):
                raise ValueError
        except (TypeError, ValueError, KeyError):
            raise web.HTTPBadRequest() from None
        if kind == "plugin" and key in plugins and type(value) is bool:
            ok = await db.set_plugin_enabled(gid, key, value)
        elif kind == "job" and key in jobs and type(value) is bool:
            ok = await db.set_scheduled_job_enabled(gid, key, value)
        elif (
            kind == "language"
            and isinstance(value, str)
            and value in supported_languages()
        ):
            ok = await db.set_group_language(gid, value)
        elif (
            kind == "cutoff"
            and "stats" in plugins
            and type(value) is int
            and 0 <= value < 24
        ):
            from plugins.stats import _set_cutoff_hour

            ok = await _set_cutoff_hour(gid, value)
        else:
            raise web.HTTPBadRequest()
        if not ok:
            raise web.HTTPServiceUnavailable()

    def application(self):
        app = web.Application(middlewares=[self.guard], client_max_size=4096)
        app.router.add_get("/api/groups", self.groups)
        app.router.add_get(r"/api/media/{token}", self.media)
        for method in ("GET", "PATCH"):
            app.router.add_route(
                method, r"/api/groups/{gid:-[0-9]+}/{section}", self.group
            )

        async def static(request):
            return web.FileResponse(STATIC / (request.path[1:] or "index.html"))

        for path in ("/", "/app.js", "/style.css"):
            app.router.add_get(path, static)
        return app


async def start(bot, registry, bot_id, config):
    runner = web.AppRunner(
        MiniApp(bot, registry, bot_id).application(), access_log=None
    )
    await runner.setup()
    try:
        await web.TCPSite(
            runner, config.get("host", "127.0.0.1"), int(config.get("port", 8088))
        ).start()
    except Exception:
        await runner.cleanup()
        raise
    return runner
