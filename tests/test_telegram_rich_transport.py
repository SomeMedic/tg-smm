"""Offline rich-screen delivery through aiogram 3.34; no live Telegram calls."""

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import EditMessageText, SendRichMessage

from app.bot import artwork
from app.runtime import _deliver_text


@pytest.fixture(autouse=True)
def asset_root(tmp_path, monkeypatch):
    (tmp_path / "home.png").write_bytes(b"fixture-rich-cover")
    monkeypatch.setattr(artwork, "ASSET_ROOT", tmp_path)
    return tmp_path


def screen(**overrides):
    return {
        "art_key": "home",
        "text": "<b>Каталог &amp; бюджет</b>\n" + "Полное описание.\n" * 100,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[{"text": "Далее", "callback_data": "next"}]]},
        **overrides,
    }


def transport(**overrides):
    return SimpleNamespace(
        **{
            "send_rich_message": AsyncMock(),
            "edit_message_text": AsyncMock(),
            "send_message": AsyncMock(),
            **overrides,
        }
    )


@pytest.mark.parametrize("editing", [False, True])
async def test_complete_screen_and_keyboard_use_rich_api(editing):
    # Even a manually constructed over-limit payload must not be cropped to a
    # photo caption or silently shortened. Application screens are bounded.
    payload = screen(text="<b>Начало</b>\n" + "Описание &amp; условия.\n" * 400 + "Конец")
    assert len(payload["text"]) > 4096
    if editing:
        payload["edit_message_id"] = 17
    bot = transport()
    await _deliver_text(bot, 100, payload)
    call = bot.edit_message_text if editing else bot.send_rich_message
    call.assert_awaited_once()
    kwargs = call.await_args.kwargs
    assert kwargs["chat_id"] == 100
    assert kwargs["reply_markup"] == payload["reply_markup"]
    assert "text" not in kwargs and "caption" not in kwargs
    assert kwargs["rich_message"].html == (
        '<img src="tg://photo?id=cover"/><p>' + payload["text"].replace("\n", "<br/>") + "</p>"
    )
    if editing:
        assert kwargs["message_id"] == 17 and kwargs["parse_mode"] is None
        bot.send_rich_message.assert_not_awaited()
    else:
        assert "parse_mode" not in kwargs
        bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("unavailable", ["missing_asset", "unknown_key", "not_html"])
async def test_unavailable_artwork_preserves_exact_text_fallback(asset_root, editing, unavailable):
    payload = screen()
    if editing:
        payload["edit_message_id"] = 17
    if unavailable == "missing_asset":
        (asset_root / "home.png").unlink()
    elif unavailable == "unknown_key":
        payload["art_key"] = "../private"
    else:
        payload["parse_mode"] = None
    bot = transport()
    await _deliver_text(bot, 100, payload)
    call = bot.edit_message_text if editing else bot.send_message
    call.assert_awaited_once()
    assert call.await_args.args[-1] == payload["text"]
    assert call.await_args.kwargs["reply_markup"] == payload["reply_markup"]
    assert call.await_args.kwargs["parse_mode"] == payload["parse_mode"]
    assert call.await_args.kwargs["link_preview_options"].is_disabled
    assert "rich_message" not in call.await_args.kwargs
    bot.send_rich_message.assert_not_awaited()
    if editing:
        bot.send_message.assert_not_awaited()


async def test_absent_local_rich_method_falls_back_before_any_rich_request():
    bot = transport()
    del bot.send_rich_message
    payload = screen()
    await _deliver_text(bot, 100, payload)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args == (100, payload["text"])


async def test_only_confirmed_missing_rich_method_uses_text_fallback():
    payload = screen()
    rich = artwork.build_rich_screen(payload)
    assert rich is not None
    method = SendRichMessage(chat_id=100, rich_message=rich)
    bot = transport(
        send_rich_message=AsyncMock(
            side_effect=TelegramNotFound(method=method, message="Not Found: method not found")
        )
    )
    await _deliver_text(bot, 100, payload)
    bot.send_rich_message.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args == (100, payload["text"])
    assert bot.send_message.await_args.kwargs["reply_markup"] == payload["reply_markup"]
    assert bot.send_message.await_args.kwargs["parse_mode"] == "HTML"


@pytest.mark.parametrize(
    "error_class,message",
    [
        (TelegramNotFound, "Not Found"),
        (TelegramNotFound, "Not Found: chat not found"),
        (TelegramBadRequest, "Bad Request: can't parse rich message"),
        (TelegramBadRequest, "Bad Request: message text is empty"),
        (TelegramForbiddenError, "Forbidden: media not allowed"),
        (TelegramNetworkError, "timeout"),
        (TelegramServerError, "Internal Server Error"),
        (TelegramRetryAfter, "Too Many Requests"),
    ],
)
async def test_rich_send_does_not_infer_unsupported_api_from_other_failures(error_class, message):
    payload = screen()
    rich = artwork.build_rich_screen(payload)
    assert rich is not None
    method = SendRichMessage(chat_id=100, rich_message=rich)
    params = {"retry_after": 10} if error_class is TelegramRetryAfter else {}
    bot = transport(
        send_rich_message=AsyncMock(
            side_effect=error_class(method=method, message=message, **params)
        )
    )
    with pytest.raises(error_class):
        await _deliver_text(bot, 100, payload)
    bot.send_message.assert_not_awaited()
    bot.edit_message_text.assert_not_awaited()


@pytest.mark.parametrize(
    "error_class,message",
    [
        (TelegramNetworkError, "timeout"),
        (TelegramServerError, "Internal Server Error"),
        (TelegramRetryAfter, "Too Many Requests"),
        (TelegramNotFound, "Not Found: method not found"),
        (TelegramBadRequest, "Bad Request: message text is empty"),
        (TelegramBadRequest, "Bad Request: can't parse rich message"),
        (TelegramBadRequest, "Bad Request: can't parse rich message: message to edit not found"),
        (TelegramBadRequest, "Bad Request: can't parse rich message: message is not modified"),
    ],
)
async def test_uncertain_or_unclassified_rich_edit_never_creates_a_new_screen(error_class, message):
    method = EditMessageText(chat_id=100, message_id=17)
    params = {"retry_after": 10} if error_class is TelegramRetryAfter else {}
    bot = transport(
        edit_message_text=AsyncMock(
            side_effect=error_class(method=method, message=message, **params)
        )
    )
    with pytest.raises(error_class):
        await _deliver_text(bot, 100, screen(edit_message_id=17))
    bot.edit_message_text.assert_awaited_once()
    bot.send_rich_message.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    "description",
    ["message to edit not found", "message can't be edited", "message can not be edited"],
)
async def test_definitive_rich_edit_rejection_creates_one_complete_replacement(description):
    payload = screen(edit_message_id=17)
    method = EditMessageText(chat_id=100, message_id=17)
    bot = transport(
        edit_message_text=AsyncMock(
            side_effect=TelegramBadRequest(method=method, message="Bad Request: " + description)
        )
    )
    await _deliver_text(bot, 100, payload)
    bot.edit_message_text.assert_awaited_once()
    bot.send_rich_message.assert_awaited_once()
    assert bot.send_rich_message.await_args.kwargs["reply_markup"] == payload["reply_markup"]
    assert "Полное описание." in bot.send_rich_message.await_args.kwargs["rich_message"].html
    bot.send_message.assert_not_awaited()


async def test_not_modified_rich_edit_is_success_without_replacement():
    method = EditMessageText(chat_id=100, message_id=17)
    bot = transport(
        edit_message_text=AsyncMock(
            side_effect=TelegramBadRequest(
                method=method, message="Bad Request: message is not modified"
            )
        )
    )
    await _deliver_text(bot, 100, screen(edit_message_id=17))
    bot.send_rich_message.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("message_id", [None, "17", True, False, 0, -17])
async def test_invalid_edit_identifier_is_not_delivered(message_id):
    bot = transport()
    with pytest.raises(ValueError):
        await _deliver_text(bot, 100, screen(edit_message_id=message_id))
    bot.edit_message_text.assert_not_awaited()
    bot.send_rich_message.assert_not_awaited()
    bot.send_message.assert_not_awaited()


class MultipartCapture(AiohttpSession):
    """Exercise real method validation, defaults, uploads and response parsing."""

    def __init__(self):
        super().__init__()
        self.calls = []

    async def make_request(self, bot, method, timeout=None):
        chunks = []

        class Sink:
            async def write(self, data):
                chunks.append(data)

        await self.build_form_data(bot, method)().write(cast(Any, Sink()))
        self.calls.append((method, b"".join(chunks)))
        response = {
            "ok": True,
            "result": {
                "message_id": 17,
                "date": 1,
                "from": {"id": 42, "is_bot": True, "first_name": "Fixture bot"},
                "chat": {"id": 100, "type": "private"},
                "rich_message": {
                    "blocks": [
                        {
                            "type": "photo",
                            "photo": [
                                {
                                    "file_id": "cover",
                                    "file_unique_id": "cover",
                                    "width": 1,
                                    "height": 1,
                                }
                            ],
                        }
                    ]
                },
            },
        }
        return self.check_response(bot, method, 200, json.dumps(response)).result


@pytest.mark.parametrize("editing", [False, True])
async def test_runtime_through_real_aiogram_multipart_upload(editing):
    session = MultipartCapture()
    bot = Bot("42:fixture-token", session=session)
    payload = screen(**({"edit_message_id": 17} if editing else {}))
    try:
        await _deliver_text(bot, 100, payload)
        assert len(session.calls) == 1
        method, body = session.calls[0]
        assert isinstance(method, EditMessageText if editing else SendRichMessage)
        assert method.rich_message is not None and method.rich_message.html is not None
        assert method.rich_message.html.count("Полное описание.") == 100
        assert method.reply_markup is not None
        assert method.reply_markup.model_dump(exclude_none=True) == payload["reply_markup"]
        assert b'name="rich_message"' in body
        assert b"attach://" in body
        assert b'filename="home.png"' in body and b"fixture-rich-cover" in body
        assert b'name="text"' not in body and b'name="caption"' not in body
        if editing:
            assert isinstance(method, EditMessageText)
            assert method.parse_mode is None and method.text is None
    finally:
        await bot.session.close()


@pytest.mark.parametrize("editing", [False, True])
async def test_screen_delivery_returns_actual_message_id(editing):
    bot = transport(
        send_rich_message=AsyncMock(return_value=SimpleNamespace(message_id=91)),
        edit_message_text=AsyncMock(return_value=SimpleNamespace(message_id=17)),
    )
    payload = screen(**({"edit_message_id": 17} if editing else {}))
    assert await _deliver_text(bot, 100, payload) == (17 if editing else 91)


async def test_not_modified_retains_known_message_id():
    method = EditMessageText(chat_id=100, message_id=17, text="test")
    bot = transport(
        edit_message_text=AsyncMock(
            side_effect=TelegramBadRequest(method=method, message="message is not modified")
        )
    )
    assert await _deliver_text(bot, 100, screen(edit_message_id=17)) == 17
