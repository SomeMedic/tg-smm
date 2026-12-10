"""Native rich screens with bundled artwork and the complete HTML screen text.

Telegram rich HTML is a document format, rather than sendMessage's entity
format. Explicit paragraphs and line breaks keep ordinary screen newlines
visible, while preformatted examples retain their original whitespace.
"""

from html.parser import HTMLParser
from pathlib import Path

from aiogram.types import (
    FSInputFile,
    InputMediaPhoto,
    InputRichMessage,
    InputRichMessageMedia,
    Message,
    RichBlockPhoto,
)

ASSET_ROOT = Path(__file__).with_name("assets")
ART_KEYS = frozenset(
    {
        "home",
        "catalog",
        "service",
        "form",
        "preview",
        "orders",
        "batches",
        "budget",
        "approvals",
        "admin",
        "reports",
        "help",
        "success",
        "error",
        "pending",
        "reconcile",
        "users",
    }
)


class _ScreenHTML(HTMLParser):
    """Preserve trusted app markup and entities; adapt only document structure."""

    BLOCKS = {"pre", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self.blocks: list[str] = []
        self.paragraph = False

    def _open_paragraph(self) -> None:
        if not self.blocks and not self.paragraph:
            self.parts.append("<p>")
            self.paragraph = True

    def _close_paragraph(self) -> None:
        if self.paragraph:
            self.parts.append("</p>")
            self.paragraph = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.BLOCKS:
            self._close_paragraph()
            self.blocks.append(tag)
        else:
            self._open_paragraph()
        source = self.get_starttag_text()
        assert source is not None
        self.parts.append(source)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open_paragraph()
        source = self.get_starttag_text()
        assert source is not None
        self.parts.append(source)

    def handle_endtag(self, tag: str) -> None:
        self.parts.append(f"</{tag}>")
        if tag in self.BLOCKS and self.blocks and self.blocks[-1] == tag:
            self.blocks.pop()

    def handle_data(self, data: str) -> None:
        self._open_paragraph()
        self.parts.append(data if "pre" in self.blocks else data.replace("\n", "<br/>"))

    def handle_entityref(self, name: str) -> None:
        self._open_paragraph()
        self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._open_paragraph()
        self.parts.append(f"&#{name};")

    def render(self, text: str) -> str:
        self.feed(text)
        self.close()
        self._close_paragraph()
        return "".join(self.parts)


def build_rich_screen(payload: dict) -> InputRichMessage | None:
    """Build only a whitelisted bundled cover; leave fallback delivery to runtime.

    Text comes from the application's HTML builders, which already escape user
    input. Neither an asset path nor additional markup is taken from payload.
    """
    key, text = payload.get("art_key"), payload.get("text")
    if (
        not isinstance(key, str)
        or key not in ART_KEYS
        or not isinstance(text, str)
        or not text
        or payload.get("parse_mode") != "HTML"
    ):
        return None
    try:
        root = ASSET_ROOT.resolve()
        path = (root / f"{key}.png").resolve()
        if path.parent != root or not path.is_file():
            return None
    except OSError:
        return None
    return InputRichMessage(
        html='<img src="tg://photo?id=cover"/>' + _ScreenHTML().render(text),
        media=[InputRichMessageMedia(id="cover", media=InputMediaPhoto(media=FSInputFile(path)))],
    )


def cover_file_id(message: Message) -> str | None:
    """Extract a reusable cover ID; callers must scope any cache to this bot.

    Our renderer puts the cover first. Do not select another photo or cache
    private text, user uploads, or the rest of the response alongside artwork.
    """
    if message.from_user is None or not message.from_user.is_bot:
        return None
    rich = message.rich_message
    if rich is None or not rich.blocks or not isinstance(rich.blocks[0], RichBlockPhoto):
        return None
    photos = rich.blocks[0].photo
    if not photos:
        return None
    return max(photos, key=lambda photo: (photo.width * photo.height, photo.file_size or 0)).file_id
