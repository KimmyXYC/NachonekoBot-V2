import asyncio
import base64
import hmac
import os
import time
from collections import OrderedDict
from pathlib import Path

from aiohttp import web
from loguru import logger
from utils.postgres import BotDatabase as db
from utils.yaml import BotConfig

MAX_PREVIEW_BYTES = 512 * 1024
MAX_CACHE_BYTES = 64 * 1024 * 1024
MAX_CACHE_ITEMS = 2048
MAX_MISSING_ITEMS = 4096
MAX_MEDIA_HANDLES = 4096
NEGATIVE_CACHE_TTL = 600
MEDIA_TOKEN_BUCKET = 300
DOWNLOAD_CONCURRENCY = 12


def _read_local_media(path: Path) -> bytes:
    if not path.is_file():
        raise FileNotFoundError
    with path.open("rb") as stream:
        return stream.read(MAX_PREVIEW_BYTES + 1)


def _detect_mime(data: bytes) -> str | None:
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    return None


def _to_data_uri(mime: str, data: bytes) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode()


class Rankings:
    def __init__(self, bot):
        self.bot = bot
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.missing = OrderedDict()
        self.inflight = {}
        self.media_handles = OrderedDict()
        self.media_secret = os.urandom(32)
        self.downloads = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)

    def _cache_get(self, key: str):
        item = self.cache.get(key)
        if item is not None:
            self.cache.move_to_end(key)
        return item

    def _cache_set(self, key: str, mime: str, data: bytes):
        self.missing.pop(key, None)
        old = self.cache.pop(key, None)
        if old is not None:
            self.cache_bytes -= len(old[1])
        self.cache[key] = (mime, data)
        self.cache_bytes += len(data)
        while (
            len(self.cache) > MAX_CACHE_ITEMS or self.cache_bytes > MAX_CACHE_BYTES
        ) and len(self.cache) > 1:
            _, (_, evicted) = self.cache.popitem(last=False)
            self.cache_bytes -= len(evicted)

    def _is_missing(self, key: str) -> bool:
        exp = self.missing.get(key)
        if exp is None:
            return False
        if time.monotonic() < exp:
            self.missing.move_to_end(key)
            return True
        self.missing.pop(key, None)
        return False

    def _mark_missing(self, key: str):
        self.missing[key] = time.monotonic() + NEGATIVE_CACHE_TTL
        self.missing.move_to_end(key)
        while len(self.missing) > MAX_MISSING_ITEMS:
            self.missing.popitem(last=False)

    async def _dedupe(self, key: str, factory):
        existing = self.inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)
        task = asyncio.create_task(factory())
        self.inflight[key] = task

        def _cleanup(done_task):
            if self.inflight.get(key) is done_task:
                self.inflight.pop(key, None)

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def fetch_media(self, file_id: str, *, cache_key: str | None = None):
        target_key = cache_key or file_id
        cached = self._cache_get(target_key)
        if cached is not None:
            return cached
        if self._is_missing(file_id):
            return None

        async def _download():
            rechecked = self._cache_get(target_key)
            if rechecked is not None:
                return rechecked
            if self._is_missing(file_id):
                return None
            async with self.downloads:
                try:
                    async with asyncio.timeout(5):
                        file = await self.bot.get_file(file_id)
                        if (
                            not file.file_path
                            or (file.file_size or 0) > MAX_PREVIEW_BYTES
                        ):
                            self._mark_missing(file_id)
                            return None
                        # Only getFile from the configured local Bot API may supply a disk path.
                        path = Path(file.file_path)
                        if path.is_absolute():
                            config = BotConfig.get("botapi") or {}
                            if not (config.get("enable") and config.get("api_server")):
                                self._mark_missing(file_id)
                                return None
                            try:
                                data = await asyncio.to_thread(_read_local_media, path)
                            except OSError as exc:
                                # The Bot API data directory can contain the bot token.
                                logger.warning(
                                    "Mini App local media read failed: {}",
                                    type(exc).__name__,
                                )
                                self._mark_missing(file_id)
                                return None
                        else:
                            data = await self.bot.download_file(file.file_path)
                    if len(data) > MAX_PREVIEW_BYTES:
                        self._mark_missing(file_id)
                        return None
                    mime = _detect_mime(data)
                    if not mime:
                        self._mark_missing(file_id)
                        return None
                    self._cache_set(target_key, mime, data)
                    return (mime, data)
                except Exception as exc:
                    logger.debug("Mini App media unavailable: {}", type(exc).__name__)
                    self._mark_missing(file_id)
                    return None

        return await self._dedupe(f"file:{file_id}", _download)

    async def preview(self, file_id: str):
        media = await self.fetch_media(file_id)
        return _to_data_uri(*media) if media else None

    async def sticker_media(
        self, thumbnail_id: str | None, file_id: str, cache_key: str | None = None
    ):
        if cache_key:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached
            if self._is_missing(cache_key):
                return None

        async def _load():
            if cache_key:
                rechecked = self._cache_get(cache_key)
                if rechecked is not None:
                    return rechecked
                if self._is_missing(cache_key):
                    return None
            # A stale thumbnail must not mask a usable original.
            if thumbnail_id and thumbnail_id != file_id:
                thumbnail = await self.fetch_media(thumbnail_id, cache_key=cache_key)
                if thumbnail:
                    return thumbnail
            original = await self.fetch_media(file_id, cache_key=cache_key)
            if original:
                return original
            if cache_key:
                self._mark_missing(cache_key)
            return None

        return await self._dedupe(f"sticker:{cache_key or file_id}", _load)

    async def sticker_preview(self, row):
        media = await self.sticker_media(row.get("thumbnail_id"), row["file_id"])
        return _to_data_uri(*media) if media else None

    def _register_sticker_media(self, row) -> str:
        raw_key = row.get("file_unique_id") or row["file_id"]
        media_key = hmac.digest(self.media_secret, str(raw_key).encode(), "sha256")[
            :12
        ].hex()
        thumb = row.get("thumbnail_id")
        file_id = row["file_id"]
        existing = self.media_handles.get(media_key)
        if existing is not None:
            best_thumb = thumb or existing[0]
            best_file = file_id or existing[1]
            if (best_thumb, best_file) != existing:
                self.missing.pop(media_key, None)
            self.media_handles[media_key] = (best_thumb, best_file)
            self.media_handles.move_to_end(media_key)
        else:
            self.media_handles[media_key] = (thumb, file_id)
            while len(self.media_handles) > MAX_MEDIA_HANDLES:
                self.media_handles.popitem(last=False)
        return media_key

    def register_file_media(self, file_id: str, uid: int) -> str | None:
        media_key = hmac.digest(
            self.media_secret, f"file:{file_id}".encode(), "sha256"
        )[:12].hex()
        if self._is_missing(media_key) or self._is_missing(file_id):
            return None
        self.media_handles[media_key] = (None, file_id)
        self.media_handles.move_to_end(media_key)
        while len(self.media_handles) > MAX_MEDIA_HANDLES:
            self.media_handles.popitem(last=False)
        return f"/api/media/{self.sign_media(media_key, uid)}"

    def sign_media(self, media_key: str, uid: int) -> str:
        exp = (int(time.time()) // MEDIA_TOKEN_BUCKET + 2) * MEDIA_TOKEN_BUCKET
        sig = hmac.digest(
            self.media_secret, f"{media_key}:{uid}:{exp}".encode(), "sha256"
        )[:16].hex()
        return f"{media_key}.{uid}.{exp}.{sig}"

    def verify_media(self, token: str) -> tuple[str, int] | None:
        parts = token.split(".")
        if len(parts) != 4:
            return None
        media_key, uid_str, exp_str, sig = parts
        if (
            len(media_key) != 24
            or len(sig) != 32
            or not uid_str.isdecimal()
            or not exp_str.isdecimal()
            or len(uid_str) > 16
            or len(exp_str) > 12
        ):
            return None
        uid = int(uid_str)
        exp = int(exp_str)
        now = time.time()
        if uid <= 0 or exp < now or exp - now > MEDIA_TOKEN_BUCKET * 3:
            return None
        expected = hmac.digest(
            self.media_secret, f"{media_key}:{uid}:{exp}".encode(), "sha256"
        )[:16].hex()
        if not hmac.compare_digest(expected, sig):
            return None
        return media_key, uid

    async def resolve_media(self, media_key: str):
        cached = self._cache_get(media_key)
        if cached is not None:
            return cached
        handle = self.media_handles.get(media_key)
        if handle is None:
            return None
        self.media_handles.move_to_end(media_key)
        thumb, file_id = handle
        return await self.sticker_media(thumb, file_id, cache_key=media_key)

    async def read(self, gid, uid, section, query):
        if section == "stickers":
            return await self.stickers(gid, uid, query)
        from plugins import stats

        if section == "dragon":
            rows, total = await stats._query_dragon_king_leaderboard(gid)
            return {"total": total, "rows": [dict(r) for r in rows[:100]]}
        period = query.get("period", "1d")
        if period not in ("1d", "7d", "30d"):
            raise web.HTTPBadRequest()
        cutoff = await stats._get_cutoff_hour(gid)
        start, end = stats._get_time_range(int(period[:-1]), "d", cutoff)
        rows, total = await stats._query_stats(gid, start, end, 100)
        return {"total": total, "rows": [dict(r) for r in rows], "cutoff": cutoff}

    async def stickers(self, gid, uid, query):
        target = query.get("user", str(uid))
        page = query.get("page", "0")
        include_users = query.get("users", "1") != "0"
        if (
            not target.isdecimal()
            or len(target) > 16
            or not page.isdecimal()
            or len(page) > 6
        ):
            raise web.HTTPBadRequest()
        if include_users:
            users_query = db.conn.fetch(
                """
                SELECT user_id, MAX(display_name) AS name FROM sticker_stats
                WHERE group_id=$1 GROUP BY user_id ORDER BY name, user_id
            """,
                gid,
            )
            rows_query = db.conn.fetch(
                """
                SELECT file_unique_id, thumbnail_id, file_id, emoji, count,
                       SUM(count) OVER () AS total, COUNT(*) OVER () AS distinct_count
                FROM sticker_stats WHERE group_id=$1 AND user_id=$2
                ORDER BY count DESC, file_unique_id LIMIT 12 OFFSET $3
            """,
                gid,
                int(target),
                int(page) * 12,
            )
            users, rows = await asyncio.gather(users_query, rows_query)
        else:
            users = None
            rows = await db.conn.fetch(
                """
                SELECT file_unique_id, thumbnail_id, file_id, emoji, count,
                       SUM(count) OVER () AS total, COUNT(*) OVER () AS distinct_count
                FROM sticker_stats WHERE group_id=$1 AND user_id=$2
                ORDER BY count DESC, file_unique_id LIMIT 12 OFFSET $3
            """,
                gid,
                int(target),
                int(page) * 12,
            )

        items = []
        for r in rows:
            media_key = self._register_sticker_media(r)
            if self._is_missing(media_key):
                items.append({"count": r["count"], "emoji": r["emoji"], "src": None})
            else:
                item = {
                    "count": r["count"],
                    "emoji": r["emoji"],
                    "src": f"/api/media/{self.sign_media(media_key, uid)}",
                }
                cached = self._cache_get(media_key)
                if cached is not None:
                    item["kind"] = (
                        "video" if cached[0].startswith("video/") else "image"
                    )
                items.append(item)

        result = {
            "total": int(rows[0]["total"]) if rows else 0,
            "distinct": rows[0]["distinct_count"] if rows else 0,
            "rows": items,
        }
        if include_users:
            result["users"] = [dict(u) for u in users]
        return result
