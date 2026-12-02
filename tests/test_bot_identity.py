import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telebot import apihelper, asyncio_helper

from app import controller
from app.plugin_system.manager import PluginManager
from app.plugin_system import middleware as middleware_module
from plugins import ocr
from setting.telegrambot import BotSetting


@pytest.mark.parametrize("active_usernames", [None, ["CurrentBot", "NepnepAI"]])
def test_startup_loads_identity_before_registering_commands(
    monkeypatch, active_usernames
):
    identity = {"id": 42, "username": "CurrentBot"}
    if active_usernames is not None:
        identity["active_usernames"] = active_usernames

    async def get_me(token):
        assert token == "42:test"
        assert asyncio_helper.API_URL == "https://test.invalid/bot{0}/{1}"
        assert asyncio_helper.proxy == "http://proxy.invalid:8080"
        return identity

    def load_plugins():
        assert BotSetting.bot_id == "42"
        assert BotSetting.bot_username == "CurrentBot"
        assert BotSetting.bot_link == "https://t.me/CurrentBot"

    for helper in (apihelper, asyncio_helper):
        for attr in ("API_URL", "FILE_URL", "proxy"):
            monkeypatch.setattr(helper, attr, getattr(helper, attr))
    for attr, value in {
        "token": "42:test",
        "proxy_address": "http://proxy.invalid:8080",
        "bot_id": "7",
        "bot_username": "StaleBot",
        "bot_link": "https://t.me/StaleBot",
        "active_usernames": ("StaleAlias",),
    }.items():
        monkeypatch.setattr(BotSetting, attr, value)
    monkeypatch.setitem(
        controller.BotConfig,
        "botapi",
        {"enable": True, "api_server": "https://test.invalid"},
    )
    monkeypatch.setattr(asyncio_helper, "get_me", get_me)
    monkeypatch.setattr(controller.plugin_manager, "load_local_plugins", load_plugins)
    monkeypatch.setattr(controller.plugin_manager, "load_plugin_handlers", AsyncMock())
    monkeypatch.setattr(controller.scheduler, "attach_bot", Mock())
    monkeypatch.setattr(controller.scheduler, "start", Mock())
    monkeypatch.setattr(controller.event, "set_bot_commands", AsyncMock())
    monkeypatch.setattr(controller, "is_bot_admin", lambda user_id: user_id == 1)

    runner = controller.BotRunner()
    monkeypatch.setattr(runner.bot, "polling", AsyncMock())
    asyncio.run(runner.run())
    runner.bot.polling.assert_awaited_once()

    for name, command, chat_type in (
        ("listen_help_command", "help", "private"),
        ("handle_plugin_command", "plugin", "private"),
        ("core_plugin_settings", "plugin_settings", "supergroup"),
        ("core_private_language", "language", "private"),
        ("core_group_language", "language", "supergroup"),
    ):
        handler = next(
            h for h in runner.bot.message_handlers if h["function"].__name__ == name
        )

        def matches(suffix, user_id=1):
            message = SimpleNamespace(
                text=f"/{command}{suffix}",
                content_type="text",
                chat=SimpleNamespace(type=chat_type),
                from_user=SimpleNamespace(id=user_id),
            )
            return asyncio.run(runner.bot._test_message_handler(handler, message))

        assert matches("")
        assert matches("@CURRENTBOT")
        assert matches("@nEpNePaI") == (active_usernames is not None)
        assert not matches("@StaleBot")
        assert not matches("@StaleAlias")
        if command == "plugin":
            assert not matches("@CurrentBot", user_id=2)


def test_inline_help_uses_current_username(monkeypatch):
    monkeypatch.setattr(BotSetting, "bot_username", "NepnepAI")
    monkeypatch.setitem(
        sys.modules,
        "plugins.xiatou",
        SimpleNamespace(
            __commands__=["inb"],
            __command_help__={"inb": "Inline: {bot_mention} inb"},
        ),
    )
    manager = PluginManager()
    manager.plugins = [SimpleNamespace(name="xiatou", status=True)]
    for lang in ("en", "zh-CN", "zh-TW", "ja"):
        assert manager.get_plugin_commands_info(lang)[0]["help_text"] == (
            "Inline: @NepnepAI inb"
        )
        assert manager.get_inline_commands_info(lang)[0]["help_text"] == (
            "Inline: @NepnepAI inb"
        )


def test_ocr_caption_uses_active_usernames(monkeypatch):
    monkeypatch.setattr(BotSetting, "bot_username", "CurrentBot")
    monkeypatch.setattr(BotSetting, "active_usernames", ("NepnepAI",))
    monkeypatch.setattr(
        middleware_module, "get_message_language", AsyncMock(return_value="en")
    )
    monkeypatch.setattr(
        middleware_module, "make_localized_bot", lambda bot, plugin, lang: bot
    )
    process_ocr = AsyncMock()
    monkeypatch.setattr(ocr, "_process_ocr", process_ocr)
    middleware = middleware_module.PluginMiddleware()
    bot = object()

    async def check_captions():
        await ocr.register_handlers(bot, middleware, "ocr")
        message = SimpleNamespace(content_type="photo", photo=[object()])
        for caption in ("/ocr", "/ocr@CURRENTBOT", "/ocr@nepnepai"):
            message.caption = caption
            assert await middleware.dispatch_message(bot, message) == 1
        message.caption = "/ocr@OtherAI"
        assert await middleware.dispatch_message(bot, message) == 0

    asyncio.run(check_captions())
    assert process_ocr.await_count == 3
