import asyncio
import base64
from collections import OrderedDict
from pathlib import Path

from aiohttp import web
from loguru import logger
from utils.postgres import BotDatabase as db
from utils.yaml import BotConfig

MAX_PREVIEW_BYTES = 512 * 1024


def _read_local_media(path: Path) -> bytes:
    if not path.is_file():
        raise FileNotFoundError
    with path.open("rb") as stream:
        return stream.read(MAX_PREVIEW_BYTES + 1)


class Rankings:
    def __init__(self, bot):
        self.bot = bot
        self.cache = OrderedDict()
        self.downloads = asyncio.Semaphore(4)

    async def preview(self, file_id):
        if file_id in self.cache:
            self.cache.move_to_end(file_id)
            return self.cache[file_id]
        async with self.downloads:
            try:
                async with asyncio.timeout(5):
                    file = await self.bot.get_file(file_id)
                    if not file.file_path or (file.file_size or 0) > MAX_PREVIEW_BYTES:
                        return None
                    # Only getFile from the configured local Bot API may supply a disk path.
                    path = Path(file.file_path)
                    if path.is_absolute():
                        config = BotConfig.get("botapi") or {}
                        if not (config.get("enable") and config.get("api_server")):
                            return None
                        try:
                            data = await asyncio.to_thread(_read_local_media, path)
                        except OSError as exc:
                            # The Bot API data directory can contain the bot token.
                            logger.warning(
                                "Mini App local media read failed: {}",
                                type(exc).__name__,
                            )
                            return None
                    else:
                        data = await self.bot.download_file(file.file_path)
                if len(data) > MAX_PREVIEW_BYTES:
                    return None
                if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                    mime = "image/webp"
                elif data.startswith(b"\x89PNG\r\n\x1a\n"):
                    mime = "image/png"
                elif data.startswith(b"\xff\xd8"):
                    mime = "image/jpeg"
                elif data.startswith(b"\x1aE\xdf\xa3"):
                    mime = "video/webm"
                else:
                    return None
                src = f"data:{mime};base64," + base64.b64encode(data).decode()
                if len(src) < 128 * 1024:
                    self.cache[file_id] = src
                    if len(self.cache) > 128:
                        self.cache.popitem(last=False)
                return src
            except Exception as exc:
                logger.debug("Mini App media unavailable: {}", type(exc).__name__)
                return None

    async def sticker_preview(self, row):
        # A stale thumbnail must not mask a usable original.
        if row["thumbnail_id"] and row["thumbnail_id"] != row["file_id"]:
            thumbnail = await self.preview(row["thumbnail_id"])
            if thumbnail:
                return thumbnail
        return await self.preview(row["file_id"])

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
        if (
            not target.isdecimal()
            or len(target) > 16
            or not page.isdecimal()
            or len(page) > 6
        ):
            raise web.HTTPBadRequest()
        users = await db.conn.fetch(
            """
            SELECT user_id, MAX(display_name) AS name FROM sticker_stats
            WHERE group_id=$1 GROUP BY user_id ORDER BY name, user_id
        """,
            gid,
        )
        rows = await db.conn.fetch(
            """
            SELECT thumbnail_id, file_id, emoji, count,
                   SUM(count) OVER () AS total, COUNT(*) OVER () AS distinct_count
            FROM sticker_stats WHERE group_id=$1 AND user_id=$2
            ORDER BY count DESC, file_unique_id LIMIT 12 OFFSET $3
        """,
            gid,
            int(target),
            int(page) * 12,
        )
        previews = await asyncio.gather(*(self.sticker_preview(r) for r in rows))
        return {
            "users": [dict(u) for u in users],
            "total": int(rows[0]["total"]) if rows else 0,
            "distinct": rows[0]["distinct_count"] if rows else 0,
            "rows": [
                {"count": r["count"], "emoji": r["emoji"], "src": src}
                for r, src in zip(rows, previews)
            ],
        }
