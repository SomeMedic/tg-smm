"""Native Telegram profile changes through real aiogram request/response models."""

import asyncio
import json
from collections import Counter

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import GetMyCommands, GetMyDescription, SetMyShortDescription

from app.bot import profile


class ProfileWireSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.commands = []
        self.menu = {"type": "default"}
        self.description = ""
        self.short_description = ""
        self.requests = []
        self.effects = {}
        self.blocked = set()

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Profile configuration must not download media")
        yield b""  # pragma: no cover

    async def make_request(self, bot, method, timeout=None):
        api = method.__api_method__
        files = {}
        wire = {
            name: value
            for name, raw in method.model_dump(warnings=False).items()
            if (value := self.prepare_value(raw, bot=bot, files=files)) is not None
        }
        assert not files
        self.requests.append((api, wire, timeout))
        if api in self.blocked:
            await asyncio.Event().wait()
        effects = self.effects.get(api, [])
        if effects:
            effect = effects.pop(0)
            if isinstance(effect, Exception):
                raise effect
            result = effect
        elif api == "getMyCommands":
            result = self.commands
        elif api == "setMyCommands":
            self.commands = json.loads(wire["commands"])
            result = True
        elif api == "getChatMenuButton":
            result = self.menu
        elif api == "setChatMenuButton":
            self.menu = json.loads(wire["menu_button"])
            result = True
        elif api == "getMyDescription":
            result = {"description": self.description}
        elif api == "setMyDescription":
            self.description = wire["description"]
            result = True
        elif api == "getMyShortDescription":
            result = {"short_description": self.short_description}
        elif api == "setMyShortDescription":
            self.short_description = wire["short_description"]
            result = True
        else:
            raise AssertionError(f"Unexpected API: {api}")
        return self.check_response(
            bot, method, 200, json.dumps({"ok": True, "result": result})
        ).result


@pytest.fixture
def profile_bot():
    transport = ProfileWireSession()
    return Bot(token="42:fixture-token", session=transport), transport


async def test_profile_sets_only_supported_private_commands_menu_and_descriptions(profile_bot):
    bot, transport = profile_bot
    result = await profile.configure_profile(bot)
    assert result == {
        "updated": ["commands", "menu_button", "description", "short_description"],
        "unchanged": [],
        "failed": {},
    }
    assert [command["command"] for command in transport.commands] == [
        "start",
        "menu",
        "help",
        "cancel",
    ]
    assert all(1 <= len(command["description"]) <= 256 for command in transport.commands)
    assert transport.menu == {"type": "commands"}
    assert transport.description == profile.DESCRIPTION and len(transport.description) <= 512
    assert transport.short_description == profile.SHORT_DESCRIPTION
    assert len(transport.short_description) <= 120
    requests = {name: wire for name, wire, _ in transport.requests}
    assert json.loads(requests["getMyCommands"]["scope"]) == {"type": "all_private_chats"}
    assert requests["getMyCommands"]["language_code"] == ""
    assert requests["setMyCommands"]["scope"] == requests["getMyCommands"]["scope"]
    assert "chat_id" not in requests["setChatMenuButton"]
    assert not {"setMyName", "setMyProfilePhoto", "setMySettings"} & requests.keys()
    assert all(timeout == profile.REQUEST_TIMEOUT_SECONDS for _, _, timeout in transport.requests)


async def test_profile_noop_recheck_performs_no_writes(profile_bot):
    bot, transport = profile_bot
    await profile.configure_profile(bot)
    transport.requests.clear()
    result = await profile.configure_profile(bot)
    assert result == {
        "updated": [],
        "unchanged": ["commands", "menu_button", "description", "short_description"],
        "failed": {},
    }
    assert {name for name, _, _ in transport.requests} == {
        "getMyCommands",
        "getChatMenuButton",
        "getMyDescription",
        "getMyShortDescription",
    }


async def test_failed_comparison_does_not_overwrite_unknown_setting_or_leak_error(profile_bot):
    bot, transport = profile_bot
    transport.effects["getMyDescription"] = [
        TelegramForbiddenError(method=GetMyDescription(), message="fixture-token secret detail")
    ]
    result = await profile.configure_profile(bot)
    assert result["failed"] == {"description": "TelegramForbiddenError"}
    assert "description" not in result["updated"]
    assert not any(name == "setMyDescription" for name, _, _ in transport.requests)
    assert "fixture-token" not in json.dumps(result)
    assert set(result["updated"]) == {"commands", "menu_button", "short_description"}


async def test_transient_profile_read_retries_without_rewriting_other_settings(profile_bot):
    bot, transport = profile_bot
    transport.effects["getMyDescription"] = [
        TelegramNetworkError(method=GetMyDescription(), message="fixture temporary outage")
    ]
    result = await profile.configure_profile(bot)
    counts = Counter(name for name, _, _ in transport.requests)
    assert not result["failed"]
    assert counts["getMyDescription"] == 2 and counts["setMyDescription"] == 1
    assert all(count == 1 for name, count in counts.items() if name != "getMyDescription")


async def test_profile_rate_limit_is_recorded_without_long_wait_or_setter(profile_bot):
    bot, transport = profile_bot
    transport.effects["getMyCommands"] = [
        TelegramRetryAfter(method=GetMyCommands(), message="fixture rate limit", retry_after=3600)
    ]
    async with asyncio.timeout(1):
        result = await profile.configure_profile(bot)
    counts = Counter(name for name, _, _ in transport.requests)
    assert result["failed"] == {"commands": "TelegramRetryAfter"}
    assert counts["getMyCommands"] == 1 and not counts["setMyCommands"]


@pytest.mark.parametrize(
    "effect,error_class",
    [
        (
            TelegramBadRequest(method=SetMyShortDescription(), message="fixture invalid value"),
            "TelegramBadRequest",
        ),
        (False, "_NotApplied"),
    ],
)
async def test_profile_failed_setter_is_not_reported_as_updated(profile_bot, effect, error_class):
    bot, transport = profile_bot
    transport.effects["setMyShortDescription"] = [effect]
    result = await profile.configure_profile(bot)
    assert result["failed"] == {"short_description": error_class}
    assert "short_description" not in result["updated"]
    assert "short_description" not in result["unchanged"]


async def test_profile_hanging_transport_has_bounded_attempts(profile_bot, monkeypatch):
    bot, transport = profile_bot
    transport.blocked.add("getMyCommands")
    monkeypatch.setattr(profile, "REQUEST_TIMEOUT_SECONDS", 0.01)
    async with asyncio.timeout(1):
        result = await profile.configure_profile(bot)
    assert result["failed"] == {"commands": "TimeoutError"}
    counts = Counter(name for name, _, _ in transport.requests)
    assert counts["getMyCommands"] == profile.MAX_ATTEMPTS
    assert not counts["setMyCommands"]


async def test_profile_shutdown_cancellation_propagates(profile_bot):
    bot, transport = profile_bot
    transport.blocked.add("getMyCommands")
    task = asyncio.create_task(profile.configure_profile(bot))
    for _ in range(10):
        if any(name == "getMyCommands" for name, _, _ in transport.requests):
            break
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
