import asyncio
from types import SimpleNamespace

import pytest

from app.plugin_system import middleware as middleware_module
from app.plugin_system.middleware import PluginMiddleware
from setting.telegrambot import BotSetting


def _make_group_message(text: str):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=-100123, type="supergroup"),
    )


def test_extract_command_name_keeps_foreign_bot_commands(monkeypatch):
    monkeypatch.setattr(BotSetting, "bot_username", "NachonekoBot")

    assert PluginMiddleware.extract_command("/ping@OtherBot arg") is None
    assert PluginMiddleware._extract_command_name("/ping@OtherBot arg") == "ping"


@pytest.mark.parametrize(
    ("text", "expected_calls"),
    [
        ("/ping@OtherAI example", ["guard"]),
        ("/ping@nEpNePaI example", ["guard", "ping"]),
        ("/ping@NachonekoBot example", ["guard", "ping"]),
        ("/ping example", ["guard", "ping"]),
    ],
)
def test_addressed_command_routing(monkeypatch, text, expected_calls):
    monkeypatch.setattr(BotSetting, "bot_username", "NachonekoBot")
    monkeypatch.setattr(BotSetting, "active_usernames", ("NepnepAI",))

    async def get_language(message):
        return "en"

    monkeypatch.setattr(middleware_module, "get_message_language", get_language)
    monkeypatch.setattr(
        middleware_module, "make_localized_bot", lambda bot, plugin, lang: bot
    )

    calls = []
    middleware = PluginMiddleware()

    async def wildcard_guard(bot, message):
        calls.append("guard")
        return True

    async def ping_handler(bot, message):
        calls.append("ping")

    middleware.register_command_handler(
        commands=["*"],
        callback=wildcard_guard,
        plugin_name="lock",
        priority=100,
        chat_types=["group", "supergroup"],
    )
    middleware.register_command_handler(
        commands=["ping"],
        callback=ping_handler,
        plugin_name="ping",
        chat_types=["group", "supergroup"],
    )

    executed = asyncio.run(
        middleware.dispatch_command(object(), _make_group_message(text))
    )

    assert executed == len(expected_calls) - 1
    assert calls == expected_calls


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/ping@NEPNEPAI example", "/ping example"),
        ("/ping example @NepnepAPP", "/ping example"),
        ("喜报@nepnepagent 示例", "喜报 示例"),
        ("/ping@NepnepGame", "/ping"),
        ("/ping@NepnepAISuffix @NepnepAI", "/ping@NepnepAISuffix"),
        ("/ping@NepnepAI@OtherBot", "/ping@NepnepAI@OtherBot"),
    ],
)
def test_guest_mentions_use_active_usernames(monkeypatch, text, expected):
    monkeypatch.setattr(
        BotSetting,
        "active_usernames",
        ("NepnepAI", "NepnepApp", "NepnepAgent", "NepnepGame"),
    )
    assert PluginMiddleware.normalize_guest_command_text(text) == expected
