"""A network-free Telegram transport that exercises aiogram's real wire boundary.

This is deliberately a small protocol fixture, not a second bot implementation.
It checks the Telegram limits used by the journeys and decodes responses through
aiogram itself. It cannot establish compatibility with a live Telegram client.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Any

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import TelegramMethod
from aiogram.types import Update
from sqlalchemy import select

from app.infra.db.models import Inbox, Outbox
from app.runtime import persist_updates, process_one, send_one


class _TextContent(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"p", "pre", "blockquote"}:
            self.parts.append("\n")


def visible_text(text: str, parse_mode: str | None = None) -> str:
    if parse_mode != "HTML":
        return text
    parser = _TextContent()
    parser.feed(text)
    return "".join(parser.parts)


class TelegramWireSession(AiohttpSession):
    """Use actual aiogram methods, multipart preparation and response decoding."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.messages: dict[tuple[int, int], dict[str, Any]] = {}
        self.active: dict[int, dict[str, Any]] = {}
        self.uploads: dict[str, bytes] = {}
        self.documents: list[tuple[int, str, bytes]] = []
        self.artwork_uploads: list[tuple[int, int, str, bytes]] = []
        self.rich_html: dict[tuple[int, int], str] = {}
        self.multipart: list[tuple[str, bytes]] = []
        self.downloads: list[str] = []
        self.next_message_id = 1000

    async def close(self) -> None:
        await super().close()

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes]:
        file_id = url.rsplit("/", 1)[-1]
        self.downloads.append(file_id)
        data = self.uploads[file_id]
        for offset in range(0, len(data), chunk_size):
            yield data[offset : offset + chunk_size]

    def _validate_message(self, body: dict[str, Any]) -> None:
        if "rich_message" not in body:
            text = body.get("text", body.get("caption", ""))
            limit = 4096 if "text" in body else 1024
            content = visible_text(text, body.get("parse_mode"))
            assert len(content.encode("utf-16-le")) // 2 <= limit, "Telegram text limit exceeded"
            if "text" in body:
                assert content, "Telegram does not accept an empty text message"
        markup = body.get("reply_markup")
        if isinstance(markup, str):
            markup = json.loads(markup)
        if markup:
            rows = markup["inline_keyboard"]
            assert sum(map(len, rows)) <= 100, "Telegram keyboard exceeds 100 buttons"
            for row in rows:
                for button in row:
                    assert button["text"].strip(), "Telegram button label is empty"
                    if "callback_data" in button:
                        assert 1 <= len(button["callback_data"].encode()) <= 64

    async def _rich_response(
        self,
        bot: Bot,
        method: TelegramMethod,
        wire: dict[str, Any],
        attachments: dict[str, Any],
        chat_id: int,
        message_id: int,
    ) -> dict[str, Any]:
        """Consume actual multipart uploads and return SDK-valid rich blocks.

        The fixture models Telegram's parsed response, not an HTML renderer. The
        complete input HTML and multipart bytes remain available for independent
        assertions; the photo and plain paragraph are valid real response models.
        """
        assert "text" not in wire and "caption" not in wire
        assert "parse_mode" not in wire, "Rich edits must clear the ordinary parse mode"
        rich = json.loads(wire["rich_message"])
        html = rich["html"]
        assert isinstance(html, str) and visible_text(html, "HTML").strip()
        assert not rich.get("markdown") and not rich.get("blocks")
        assert html.startswith('<img src="tg://photo?id=cover"/>')
        assert len(rich["media"]) == 1 and rich["media"][0]["id"] == "cover"
        media = rich["media"][0]["media"]
        assert media["type"] == "photo" and "caption" not in media
        reference = media["media"]
        assert reference.startswith("attach://"), "Journeys must upload their actual artwork"
        attachment = attachments[reference.removeprefix("attach://")]
        content = b"".join([part async for part in attachment.read(bot)])
        assert content, "An empty artwork upload is not an illustrated screen"
        self.artwork_uploads.append((chat_id, message_id, attachment.filename, content))

        class Sink:
            def __init__(self) -> None:
                self.chunks: list[bytes] = []

            async def write(self, data: bytes) -> None:
                self.chunks.append(data)

        # Exercise aiogram/aiohttp's actual multipart builder as well as the
        # JSON preparation above. Neither operation creates an HTTP session.
        sink = Sink()
        writer = self.build_form_data(bot, method)()
        await writer.write(sink)
        multipart = b"".join(sink.chunks)
        assert b'name="rich_message"' in multipart
        assert attachment.filename.encode() in multipart and content in multipart
        envelope = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: "
            + writer.headers["Content-Type"].encode()
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + multipart
        )
        rich_parts = [
            part
            for part in envelope.iter_parts()
            if part.get_param("name", header="Content-Disposition") == "rich_message"
        ]
        assert len(rich_parts) == 1
        assert json.loads(rich_parts[0].get_payload(decode=True))["html"] == html, (
            "The full HTML document must survive multipart"
        )
        self.multipart.append((method.__api_method__, multipart))
        self.rich_html[(chat_id, message_id)] = html
        return {
            "blocks": [
                {
                    "type": "photo",
                    "photo": [
                        {
                            "file_id": f"artwork-{message_id}",
                            "file_unique_id": f"unique-artwork-{message_id}",
                            "width": 1200,
                            "height": 600,
                            "file_size": len(content),
                        }
                    ],
                },
                {"type": "paragraph", "text": visible_text(html, "HTML")},
            ]
        }

    async def make_request(
        self, bot: Bot, method: TelegramMethod, timeout: int | None = None
    ) -> Any:
        attachments: dict[str, Any] = {}
        # This is the same preparation path as the real aiohttp session: nested
        # models become JSON and InputFile becomes a multipart attach reference.
        wire = {
            key: value
            for key, raw in method.model_dump(warnings=False).items()
            if (value := self.prepare_value(raw, bot=bot, files=attachments)) is not None
        }
        json.dumps(wire)
        api = method.__api_method__
        self.requests.append((api, wire))
        if api in {"answerCallbackQuery", "sendChatAction", "deleteMessage"}:
            result: Any = True
        elif api == "getFile":
            file_id = wire["file_id"]
            result = {
                "file_id": file_id,
                "file_unique_id": f"unique-{file_id}",
                "file_path": f"fixture/{file_id}",
                "file_size": len(self.uploads[file_id]),
            }
        elif api in {
            "sendMessage",
            "sendRichMessage",
            "editMessageText",
            "editMessageReplyMarkup",
            "sendDocument",
        }:
            chat_id = int(wire["chat_id"])
            if api.startswith("edit"):
                message_id = int(wire["message_id"])
                previous = self.messages[(chat_id, message_id)]
                body = {**previous, **wire}
                if api == "editMessageText":
                    for field in ("text", "caption", "rich_message", "parse_mode"):
                        body.pop(field, None)
                    body.update(wire)
            else:
                self.next_message_id += 1
                message_id = self.next_message_id
                body = dict(wire)
            self._validate_message(body)
            if "rich_message" in wire:
                body["rich_message"] = await self._rich_response(
                    bot, method, wire, attachments, chat_id, message_id
                )
            if api == "sendDocument":
                attachment = attachments[wire["document"].removeprefix("attach://")]
                data = b"".join([part async for part in attachment.read(bot)])
                self.documents.append((chat_id, attachment.filename, data))
                body["document"] = {
                    "file_id": f"sent-{message_id}",
                    "file_unique_id": f"unique-sent-{message_id}",
                    "file_name": attachment.filename,
                    "file_size": len(data),
                }
            markup = body.get("reply_markup")
            if isinstance(markup, str):
                markup = json.loads(markup)
            result = {
                "message_id": message_id,
                "date": int(datetime.now(UTC).timestamp()),
                "from": {"id": 42, "is_bot": True, "first_name": "Fixture bot"},
                "chat": {"id": chat_id, "type": "private"},
                **{
                    key: body[key]
                    for key in ("text", "caption", "document", "rich_message")
                    if key in body
                },
                **({"reply_markup": markup} if markup else {}),
            }
            self.messages[(chat_id, message_id)] = result
            if api != "sendDocument":
                self.active[chat_id] = result
        else:
            raise AssertionError(f"Unexpected Telegram API method in journey: {api}")
        return self.check_response(
            bot, method, 200, json.dumps({"ok": True, "result": result})
        ).result


class TelegramJourney:
    """Every action crosses durable inbox, handler and durable outbox boundaries."""

    def __init__(self, sessions, settings) -> None:
        self.sessions, self.settings = sessions, settings
        self.transport = TelegramWireSession()
        self.bot = Bot(token="42:fixture-token", session=self.transport)
        self.update_id = 0

    def screen(self, actor: int) -> dict[str, Any]:
        return self.transport.active[actor]

    def text(self, actor: int) -> str:
        screen = self.screen(actor)
        if "rich_message" in screen:
            return "".join(
                block["text"]
                for block in screen["rich_message"]["blocks"]
                if block["type"] == "paragraph"
            )
        return visible_text(screen["text"], "HTML")

    def buttons(self, actor: int) -> list[dict[str, Any]]:
        return [
            button
            for row in self.screen(actor).get("reply_markup", {}).get("inline_keyboard", [])
            for button in row
        ]

    def action(self, actor: int, prefix: str) -> str:
        return next(
            button["callback_data"]
            for button in self.buttons(actor)
            if button.get("callback_data", "").startswith(prefix)
        )

    async def flush_delivery(self) -> None:
        for _ in range(100):
            if not await send_one(self.sessions, self.bot):
                break
        else:
            raise AssertionError("Unexpected outbox loop")
        async with self.sessions() as session:
            rows = list((await session.scalars(select(Outbox))).all())
            assert all(row.state == "SENT" for row in rows), [
                (row.event_key, row.state) for row in rows if row.state != "SENT"
            ]

    async def submit(
        self,
        actor: int,
        *,
        text: str | None = None,
        data: str | None = None,
        document: tuple[str, bytes] | None = None,
    ) -> None:
        request_start = len(self.transport.requests)
        self.update_id += 1
        sender = {"id": actor, "is_bot": False, "first_name": "Fixture user"}
        message = {
            "message_id": self.update_id,
            "date": int(datetime.now(UTC).timestamp()),
            "from": sender,
            "chat": {"id": actor, "type": "private"},
        }
        if data is not None:
            original = self.screen(actor)
            payload = {
                "callback_query": {
                    "id": f"callback-{self.update_id}",
                    "from": sender,
                    "chat_instance": f"private-{actor}",
                    "data": data,
                    "message": original,
                }
            }
        else:
            if document:
                filename, content = document
                file_id = f"upload-{self.update_id}"
                self.transport.uploads[file_id] = content
                message["document"] = {
                    "file_id": file_id,
                    "file_unique_id": f"unique-{file_id}",
                    "file_name": filename,
                    "file_size": len(content),
                }
            else:
                message["text"] = text
            payload = {"message": message}
        model = Update.model_validate({"update_id": self.update_id, **payload})
        assert await persist_updates(self.sessions, "42", [model]) == self.update_id + 1
        assert await persist_updates(self.sessions, "42", [model]) == self.update_id + 1
        assert await process_one(self.sessions, self.settings, bot=self.bot)
        # Reopening a transaction/handler for the next action models a restart;
        # there is no request-local conversation state carried between steps.
        assert not await process_one(self.sessions, self.settings, bot=self.bot)
        async with self.sessions() as session:
            row = await session.scalar(select(Inbox).where(Inbox.update_id == self.update_id))
            assert row.state == "PROCESSED" and row.actor == actor, (row.state, row.error)
            assert "_document_data" not in row.payload
        await self.flush_delivery()
        if data is not None:
            answers = [
                wire
                for name, wire in self.transport.requests
                if name == "answerCallbackQuery"
                and wire["callback_query_id"] == f"callback-{self.update_id}"
            ]
            assert len(answers) == 1, "Every actual callback must finish its spinner once"
            assert self.transport.requests[request_start] == ("answerCallbackQuery", answers[0]), (
                "A callback must be acknowledged before delivering a screen or receipt"
            )

    async def click(self, actor: int, prefix: str) -> None:
        await self.submit(actor, data=self.action(actor, prefix))
