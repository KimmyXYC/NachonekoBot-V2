"""按群、发送者和贴纸累计使用次数。"""

from telebot import types

from utils.postgres import BotDatabase

__plugin_name__ = "sticker_stats"
__display_name__ = "表情包使用统计"
__description__ = "按群和用户累计每张 Telegram 贴纸的发送次数"
__version__ = "1.1.0"
__toggleable__ = True
__default_enabled__ = False
__commands__ = []


async def setup_database(conn_pool):
    await conn_pool.execute("""
        CREATE TABLE IF NOT EXISTS sticker_stats (
            group_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            file_unique_id TEXT NOT NULL,
            file_id TEXT NOT NULL,
            count BIGINT NOT NULL DEFAULT 1,
            PRIMARY KEY (group_id, user_id, file_unique_id)
        )
    """)
    await conn_pool.execute("""
        ALTER TABLE sticker_stats
        ADD COLUMN IF NOT EXISTS thumbnail_id TEXT,
        ADD COLUMN IF NOT EXISTS display_name TEXT,
        ADD COLUMN IF NOT EXISTS emoji TEXT
    """)
    await conn_pool.execute("""
        CREATE INDEX IF NOT EXISTS idx_sticker_stats_group_user_count
        ON sticker_stats (group_id, user_id, count DESC, file_unique_id)
    """)


async def record_sticker(bot, message: types.Message):
    user = message.from_user
    sticker = message.sticker
    if not user or user.is_bot or message.sender_chat or not sticker:
        return

    # file_unique_id 用于归并同一张贴纸，file_id 用于后续获取预览。
    await BotDatabase.conn.execute(
        """
        INSERT INTO sticker_stats (group_id, user_id, file_unique_id, file_id, thumbnail_id, display_name, emoji)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (group_id, user_id, file_unique_id) DO UPDATE
        SET count = sticker_stats.count + 1, file_id = EXCLUDED.file_id,
            thumbnail_id = COALESCE(EXCLUDED.thumbnail_id, sticker_stats.thumbnail_id),
            display_name = EXCLUDED.display_name, emoji = EXCLUDED.emoji
        """,
        message.chat.id,
        user.id,
        sticker.file_unique_id,
        sticker.file_id,
        getattr(getattr(sticker, "thumbnail", None), "file_id", None),
        getattr(user, "full_name", None) or getattr(user, "first_name", None),
        getattr(sticker, "emoji", None),
    )


async def register_handlers(bot, middleware, plugin_name):
    middleware.register_message_handler(
        callback=record_sticker,
        plugin_name=plugin_name,
        handler_name="record_sticker",
        priority=110,
        stop_propagation=False,
        chat_types=["group", "supergroup"],
        content_types=["sticker"],
    )
