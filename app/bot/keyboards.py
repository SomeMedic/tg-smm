"""Compact server-side callback references; order parameters never enter callbacks."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def button_style(label: str, data: str) -> str | None:
    """Use native colors only where the visible action already explains intent."""
    action = data.partition(":")[0]
    if action in {"bstopok", "intentno", "riskok"} or (action == "ad" and data.endswith(":REJECT")):
        return "danger"
    if action in {"aptoggle", "astoggle", "uactive"}:
        return "danger" if label.startswith(("Выключить", "Отозвать")) else "success"
    if action == "pubok":
        return "danger" if label.startswith("Снять") else "success"
    if action in {"y", "by", "do", "gdo", "moneyok", "rebindok"} or (
        action == "ad" and data.endswith(":ONE_OFF")
    ):
        return "success"
    if action in {"n", "resume", "uadd"} or (action == "panels" and label.startswith("＋")):
        return "primary"
    return None


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    if sum(len(row) for row in rows) > 100:
        raise ValueError("Telegram keyboard exceeds button limits")
    for row in rows:
        for label, data in row:
            if not isinstance(label, str) or not label.strip():
                raise ValueError("Telegram button needs a visible label")
            if not 1 <= len(data.encode("utf-8")) <= 64:
                raise ValueError("Telegram callback must fit 64 bytes")
    inline_rows = []
    primary_used = False
    for row in rows:
        buttons = []
        for label, data in row:
            style = button_style(label, data)
            if style == "primary":
                style = None if primary_used else style
                primary_used = True
            buttons.append(InlineKeyboardButton(text=label, callback_data=data, style=style))
        if buttons:
            inline_rows.append(buttons)
    return InlineKeyboardMarkup(inline_keyboard=inline_rows)


def navigation(back: str = "home") -> list[list[tuple[str, str]]]:
    if back == "home":
        return [[("⌂ Главная", "home")]]
    return [[("‹ Назад", back), ("⌂ Главная", "home")]]
