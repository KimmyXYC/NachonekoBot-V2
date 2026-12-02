# -*- coding: utf-8 -*-
# @Time    : 2023/11/18 上午12:32
# @File    : schema.py
# @Software: PyCharm
from typing import Optional

from dotenv import load_dotenv
from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from telebot import asyncio_helper


class TelegramBot(BaseSettings):
    """Telegram 配置与启动时获取的机器人身份。"""

    token: Optional[str] = Field(None, validation_alias="TELEGRAM_BOT_TOKEN")
    proxy_address: Optional[str] = Field(
        None, validation_alias="TELEGRAM_BOT_PROXY_ADDRESS"
    )  # "all://127.0.0.1:7890"
    bot_link: Optional[str] = Field(None, validation_alias="TELEGRAM_BOT_LINK")
    bot_id: Optional[str] = Field(None, validation_alias="TELEGRAM_BOT_ID")
    bot_username: Optional[str] = Field(None, validation_alias="TELEGRAM_BOT_USERNAME")
    active_usernames: tuple[str, ...] = ()
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    async def load_identity(self) -> None:
        # 锁定的 SDK 版本会将 getMe 转成 User，丢弃 active_usernames。
        identity = await asyncio_helper.get_me(self.token)
        active_usernames = tuple(identity.get("active_usernames") or ())
        username = identity.get("username") or next(iter(active_usernames), None)
        self.bot_id = str(identity["id"])
        self.bot_username = username
        self.active_usernames = active_usernames
        self.bot_link = f"https://t.me/{username}" if username else None
        logger.success(
            f"🍀TelegramBot Init Connection Success --bot_name {username} --bot_id {self.bot_id}"
        )

    @property
    def command_usernames(self) -> set[str]:
        return {
            username.lstrip("@").casefold()
            for username in (self.bot_username, *self.active_usernames)
            if username
        }

    @property
    def available(self):
        return self.token is not None


load_dotenv()
BotSetting = TelegramBot()
