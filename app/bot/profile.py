"""Best-effort native Telegram chrome, kept separate from business processing.

Only existing private-chat commands, the command menu and descriptive text are
managed here. Name, photo, permissions, inline mode and group settings are not.
See https://core.telegram.org/bots/api#setmycommands and related profile methods.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypedDict

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramServerError
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, MenuButtonCommands

DESCRIPTION = (
    "Рабочее пространство команды для заказов в SMM-панелях.\n\n"
    "Каталог услуг, одиночные заказы и Mass Order, история, персональные лимиты и согласования.\n\n"
    "Нажмите «Начать», затем выберите раздел. Доступ выдаёт администратор."
)
SHORT_DESCRIPTION = "Заказы в SMM-панелях: каталог, Mass Order, история и лимиты команды."
COMMANDS = (
    ("start", "Открыть главное меню"),
    ("menu", "Вернуться в главное меню"),
    ("help", "Помощь по заказам и файлам"),
    ("cancel", "Закрыть текущую форму"),
)
REQUEST_TIMEOUT_SECONDS = 3
MAX_ATTEMPTS = 2


class ProfileSummary(TypedDict):
    updated: list[str]
    unchanged: list[str]
    failed: dict[str, str]


class _NotApplied(Exception):
    """Telegram returned False instead of confirming the setting."""


async def _bounded_call[T](call: Callable[[], Awaitable[T]]) -> T:
    for attempt in range(MAX_ATTEMPTS):
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                return await call()
        except TelegramNetworkError, TelegramServerError, TimeoutError:
            if attempt + 1 == MAX_ATTEMPTS:
                raise
            await asyncio.sleep(0.1)
    raise AssertionError("Profile attempt loop exhausted")


async def configure_profile(bot: Bot) -> ProfileSummary:
    """Compare before writing; Telegram failures cannot stop bot startup.

    The four independent settings run concurrently. Each read/write gets at most
    two three-second attempts; rate limits and permanent Telegram errors are
    recorded immediately, without sleeping through a long retry_after. Repeating
    a profile setter is safe: it sets the same desired value, not a business action.
    Cancellation still propagates so shutdown does not wait for this optional work.
    The summary contains only setting names and exception classes, never messages.
    """
    scope = BotCommandScopeAllPrivateChats()
    commands = [BotCommand(command=command, description=text) for command, text in COMMANDS]
    request_options = {"request_timeout": REQUEST_TIMEOUT_SECONDS}

    async def sync(
        name: str,
        read: Callable[[], Awaitable[Any]],
        matches: Callable[[Any], bool],
        write: Callable[[], Awaitable[bool]],
    ) -> tuple[str, str, str | None]:
        try:
            current = await _bounded_call(read)
            if matches(current):
                return name, "unchanged", None
            if not await _bounded_call(write):
                raise _NotApplied
            return name, "updated", None
        except (TelegramAPIError, TimeoutError, _NotApplied) as error:
            return name, "failed", type(error).__name__

    results = await asyncio.gather(
        sync(
            "commands",
            lambda: bot.get_my_commands(scope=scope, language_code="", **request_options),
            # aiogram attaches a private bot context to decoded objects, so
            # model equality would report a difference on every startup.
            lambda current: (
                [(item.command, item.description) for item in current] == list(COMMANDS)
            ),
            lambda: bot.set_my_commands(commands, scope=scope, language_code="", **request_options),
        ),
        sync(
            "menu_button",
            lambda: bot.get_chat_menu_button(**request_options),
            lambda current: current.type == "commands",
            lambda: bot.set_chat_menu_button(menu_button=MenuButtonCommands(), **request_options),
        ),
        sync(
            "description",
            lambda: bot.get_my_description(language_code="", **request_options),
            lambda current: current.description == DESCRIPTION,
            lambda: bot.set_my_description(DESCRIPTION, language_code="", **request_options),
        ),
        sync(
            "short_description",
            lambda: bot.get_my_short_description(language_code="", **request_options),
            lambda current: current.short_description == SHORT_DESCRIPTION,
            lambda: bot.set_my_short_description(
                SHORT_DESCRIPTION, language_code="", **request_options
            ),
        ),
    )
    return {
        "updated": [name for name, state, _ in results if state == "updated"],
        "unchanged": [name for name, state, _ in results if state == "unchanged"],
        "failed": {name: error for name, state, error in results if state == "failed" and error},
    }
