"""Offline rich-screen contracts through actual aiogram multipart serialization."""

import json
from datetime import UTC, datetime
from html import escape

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import EditMessageText, SendRichMessage
from aiogram.types import FSInputFile, Message

from app.bot import artwork


@pytest.fixture
def asset_root(tmp_path, monkeypatch):
    # Opaque upload bytes verify the SDK boundary, not image decoding/rendering.
    (tmp_path / "home.png").write_bytes(b"fixture-cover-upload")
    monkeypatch.setattr(artwork, "ASSET_ROOT", tmp_path)
    return tmp_path


def screen(text="<b>Рабочее пространство</b>\nВыберите раздел", **overrides):
    return {"art_key": "home", "text": text, "parse_mode": "HTML", **overrides}


def test_rich_screen_contains_bundled_cover_and_full_text(asset_root):
    text = "<b>Список услуг</b>\n" + "Полное описание услуги &amp; условия.\n" * 80
    assert len(text) > 1024
    rich = artwork.build_rich_screen(screen(text))
    assert rich is not None
    assert rich.html == '<img src="tg://photo?id=cover"/><p>' + text.replace("\n", "<br/>") + "</p>"
    assert rich.markdown is None and rich.blocks is None
    assert len(rich.media) == 1 and rich.media[0].id == "cover"
    photo = rich.media[0].media
    assert isinstance(photo.media, FSInputFile)
    assert photo.media.path == asset_root / "home.png"
    assert photo.caption is None


def test_escaped_user_input_is_not_unescaped_or_double_escaped(asset_root):
    user_text = '<img src="https://untrusted.invalid/private.png"/> & <b>пользователь</b>'
    trusted = f"<b>Поиск</b>\n{escape(user_text)}\n&#x1F4D6; &apos; &quot;"
    rich = artwork.build_rich_screen(screen(trusted))
    assert rich is not None
    assert escape(user_text) in rich.html
    assert "&amp;lt;" not in rich.html
    assert rich.html.count("<img ") == 1
    assert "&#x1F4D6; &apos; &quot;" in rich.html


def test_preformatted_examples_keep_exact_whitespace_and_stay_outside_paragraphs(asset_root):
    pre = '<pre><code class="language-csv">id,link\n  17,&lt;target&gt;\n\n</code></pre>'
    rich = artwork.build_rich_screen(
        screen("<b>Шаблон</b>\n" + pre + "\nПродолжение\nНовая строка")
    )
    assert rich is not None
    assert pre in rich.html
    assert "<p><pre>" not in rich.html
    assert "</p>" + pre + "<p>" in rich.html
    assert "Продолжение<br/>Новая строка" in rich.html


def test_quote_is_a_block_and_retains_formatting_and_breaks(asset_root):
    rich = artwork.build_rich_screen(
        screen(
            "<b>Важно</b>\n<blockquote expandable>Первая\n<i>Вторая &amp; третья</i></blockquote>\nДалее"
        )
    )
    assert rich is not None
    assert "<blockquote expandable>Первая<br/><i>Вторая &amp; третья</i></blockquote>" in rich.html
    assert "<p><blockquote" not in rich.html


@pytest.mark.parametrize(
    "key", [None, "unknown", "../home", "../../.env", "/etc/passwd", "home.png", [], 1]
)
def test_only_whitelisted_asset_keys_are_resolved(asset_root, key):
    assert artwork.build_rich_screen(screen(art_key=key)) is None


def test_missing_asset_is_explicitly_unavailable(asset_root):
    assert artwork.build_rich_screen(screen(art_key="catalog")) is None


def test_symlink_cannot_escape_asset_directory(asset_root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "catalog.png"
    outside.write_bytes(b"private-file")
    (asset_root / "catalog.png").symlink_to(outside)
    assert artwork.build_rich_screen(screen(art_key="catalog")) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"art_key": "home"},
        screen(""),
        screen(None),
        screen(123),
        screen(parse_mode="MarkdownV2"),
        screen(parse_mode=None),
    ],
)
def test_unrenderable_payload_keeps_the_runtime_fallback_path(asset_root, payload):
    assert artwork.build_rich_screen(payload) is None


@pytest.mark.parametrize("method_kind", ["send", "edit"])
async def test_real_aiogram_method_serializes_nested_upload_and_complete_document(
    asset_root, method_kind
):
    rich = artwork.build_rich_screen(screen("<b>Каталог</b>\n" + "Описание.\n" * 200))
    session = AiohttpSession()
    bot = Bot("42:fixture-token", session=session)
    method = (
        SendRichMessage(chat_id=100, rich_message=rich)
        if method_kind == "send"
        else EditMessageText(chat_id=100, message_id=17, rich_message=rich, parse_mode=None)
    )
    try:
        files = {}
        value = session.prepare_value(method.rich_message, bot=bot, files=files)
        data = json.loads(value)
        attachment = data["media"][0]["media"]["media"]
        assert attachment.startswith("attach://") and attachment.removeprefix("attach://") in files
        assert "<b>Каталог</b>" in data["html"]
        assert data["html"].count("Описание.") == 200
        assert "caption" not in data["media"][0]["media"]
        form = session.build_form_data(bot, method)

        class Sink:
            def __init__(self):
                self.chunks = []

            async def write(self, data):
                self.chunks.append(data)

        sink = Sink()
        await form().write(sink)
        body = b"".join(sink.chunks)
        assert b'name="rich_message"' in body
        assert b'filename="home.png"' in body
        assert b"fixture-cover-upload" in body
        assert b"attach://" in body
    finally:
        await bot.session.close()


def response(blocks):
    return Message.model_validate(
        {
            "message_id": 17,
            "date": datetime.now(UTC),
            "from": {"id": 42, "is_bot": True, "first_name": "Fixture bot"},
            "chat": {"id": 100, "type": "private"},
            "rich_message": {"blocks": blocks},
        }
    )


def test_cover_id_is_extracted_from_largest_public_cover_variant():
    message = response(
        [
            {
                "type": "photo",
                "photo": [
                    {
                        "file_id": "small-cover",
                        "file_unique_id": "small",
                        "width": 100,
                        "height": 50,
                    },
                    {
                        "file_id": "large-cover",
                        "file_unique_id": "large",
                        "width": 1500,
                        "height": 750,
                    },
                ],
            }
        ]
    )
    assert artwork.cover_file_id(message) == "large-cover"


def test_cover_cache_helper_does_not_pick_a_later_or_unrelated_photo():
    assert (
        artwork.cover_file_id(
            response(
                [
                    {"type": "paragraph", "text": "Private text"},
                    {
                        "type": "photo",
                        "photo": [
                            {
                                "file_id": "user-upload",
                                "file_unique_id": "user",
                                "width": 1500,
                                "height": 750,
                            }
                        ],
                    },
                ]
            )
        )
        is None
    )
    assert artwork.cover_file_id(response([])) is None
    assert artwork.cover_file_id(response([{"type": "photo", "photo": []}])) is None


def test_inbound_user_media_is_never_an_artwork_cache_source():
    message = response(
        [
            {
                "type": "photo",
                "photo": [
                    {"file_id": "user-upload", "file_unique_id": "user", "width": 100, "height": 50}
                ],
            }
        ]
    )
    message = message.model_copy(
        update={"from_user": message.from_user.model_copy(update={"is_bot": False})}
    )
    assert artwork.cover_file_id(message) is None
