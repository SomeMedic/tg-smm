"""Text-only catalog/history formatting; stored amounts and payloads stay exact."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.domain.forms import ValidationError, schema_from_snapshot


def history_cell(value: Any, *, limit: int = 100) -> str:
    text = " ".join(str(value).split()).replace("|", "¦") if value is not None else "—"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def history_values(snapshot: Mapping, params: Mapping, provider: str) -> tuple[str, str, str]:
    """Use the historical form contract, never today's service or guessed links."""
    target: Any = None
    quantity: Any = None
    try:
        contract = dict(snapshot)
        for key in ("schema", "form_schema"):
            if not contract.get(key):
                contract.pop(key, None)
        schema = schema_from_snapshot(contract, provider)
    except ValidationError, ValueError, KeyError, TypeError:
        pass
    else:
        target = params.get(schema.target_field)
        if any(field.name == "quantity" for field in schema.fields):
            quantity = params.get("quantity")
    return (
        history_cell(snapshot.get("external_service_id")),
        history_cell(target),
        history_cell(quantity),
    )


def publication_input(text: str) -> tuple[str, str, str]:
    """Preserve service IDs as text, including leading zeroes."""
    keys = {"id": "id", "название": "name", "описание": "description"}
    labeled: dict[str, str] = {}
    lines = text.splitlines()
    if lines and lines[0].partition(":")[0].strip().lower() in keys:
        current = ""
        for line in lines:
            key, separator, value = line.partition(":")
            normalized = keys.get(key.strip().lower()) if separator else None
            if normalized:
                if normalized in labeled:
                    raise ValueError("Каждое поле ID, Название и Описание укажите ровно один раз")
                current = normalized
                labeled[current] = value.strip()
            elif current == "description":
                labeled[current] += "\n" + line
            else:
                raise ValueError("Укажите поля ID, Название и Описание")
        parts = [labeled.get(key, "") for key in ("id", "name", "description")]
    else:
        parts = text.split("|", 2) if "|" in text else text.split("\n", 2)
    if len(parts) != 3:
        raise ValueError("Формат: ID | Название | Описание, либо три строки в том же порядке")
    external_id, name, description = (part.strip() for part in parts)
    if not external_id or not name or not description:
        raise ValueError("Заполните ID, название и описание")
    return external_id, name, description
