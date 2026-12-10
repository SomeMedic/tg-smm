"""Deterministic parsers for explicitly selected Mass Order formats."""

from __future__ import annotations

import csv
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from io import BytesIO, StringIO
from typing import Any

from app.domain.forms import (
    MAX_TEXT_BYTES,
    RESERVED_FIELDS,
    FormSchema,
    ValidationError,
    validate_order,
)
from app.infra.files import MAX_UPLOAD_BYTES, FileSafetyError, check_upload, inspect_xlsx

MAX_ITEMS = 1000
MAX_JSON_BYTES = 32 * 1024
HEADERS = ("service_id", "target", "quantity", "params_json")
# Keep a syntactically valid oversized value as a row diagnostic. The default
# csv ceiling (128 KiB) would reject that entire file before our 16 KiB check.
# Every input is independently bounded before the csv reader is constructed.
csv.field_size_limit(MAX_UPLOAD_BYTES)


class BulkError(ValueError):
    """The file cannot safely be split into deterministic order records."""


@dataclass(slots=True)
class BulkRow:
    item_no: int
    source_ref: str
    service_id: str
    target: str
    quantity: int | None
    params: dict[str, Any]
    client_row_id: str | None = None
    error: str | None = None


def _decode(data: bytes) -> str:
    try:
        check_upload(data)
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BulkError("Сохраните файл в UTF-8 или UTF-8 с BOM") from exc
    except FileSafetyError as exc:
        raise BulkError(str(exc)) from exc


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющийся JSON-ключ")
        result[key] = value
    return result


def _params(raw: Any) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, str):
        raise ValueError("params_json должен быть текстом")
    if len(raw.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError("params_json превышает 32 KiB")
    try:
        result = json.loads(
            raw,
            object_pairs_hook=_object,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Неконечное JSON-число")),
        )
    except (ValueError, RecursionError) as exc:
        raise ValueError("Некорректный JSON или повторяющиеся ключи") from exc
    if not isinstance(result, dict):
        raise ValueError("params_json должен быть плоским JSON-объектом")
    if set(result) & (RESERVED_FIELDS | {"link", "quantity"}):
        raise ValueError("params_json подменяет служебный или целевой параметр")
    for key, value in result.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key):
            raise ValueError("Недопустимое имя JSON-параметра")
        if value is not None and type(value) not in (str, int):
            raise ValueError(
                "JSON-параметры допускают только строку, целое или подтверждённый null"
            )
        if isinstance(value, str) and (
            len(value.encode("utf-8")) > MAX_TEXT_BYTES or "\x00" in value
        ):
            raise ValueError("JSON-параметр превышает 16 KiB или содержит NUL")
    return result


def _text(value: Any, name: str, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{name} должен быть текстом; числовой ID недопустим")
    if len(value.encode("utf-8")) > MAX_TEXT_BYTES or "\x00" in value:
        raise ValueError(f"{name}: превышен размер 16 KiB или недопустимый символ")
    if required and not value.strip():
        raise ValueError(f"{name}: обязательное поле")
    if name == "service_id" and re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[eE][+-]?[0-9]+", value
    ):
        raise ValueError("service_id в scientific notation недопустим")
    return value


def _row(
    cells: list[Any] | tuple[Any, ...], item_no: int, source_ref: str, columns: int
) -> BulkRow:
    values = list(cells[:5]) + [None] * max(0, 5 - len(cells))
    result = BulkRow(item_no, source_ref, "", "", None, {})
    errors = []
    if len(cells) != columns:
        errors.append("Количество ячеек не совпадает с заголовком")
    for index, name in ((0, "service_id"), (1, "target")):
        try:
            setattr(result, name, _text(values[index], name, required=name == "service_id"))
        except ValueError as exc:
            errors.append(str(exc))
    quantity = values[2]
    if quantity not in (None, ""):
        if type(quantity) is int and quantity > 0:
            result.quantity = quantity
        elif isinstance(quantity, str) and re.fullmatch(r"[0-9]+", quantity):
            try:
                parsed = int(quantity)
                if parsed <= 0:
                    raise ValueError
                result.quantity = parsed
            except ValueError:
                errors.append("quantity: требуется положительное целое")
        else:
            errors.append("quantity: требуется положительное целое")
    try:
        result.params = _params(values[3])
    except ValueError as exc:
        errors.append(str(exc))
    if columns == 5:
        try:
            row_id = _text(values[4], "client_row_id")
            if len(row_id) > 64:
                raise ValueError("client_row_id длиннее 64 символов")
            result.client_row_id = row_id or None
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        result.error = "; ".join(errors)
    return result


def _append(rows: list[BulkRow], row: BulkRow, ids: set[str]) -> None:
    if len(rows) >= MAX_ITEMS:
        raise BulkError("Пакет превышает 1000 позиций")
    if row.client_row_id:
        if row.client_row_id in ids:
            message = "Повторяющийся client_row_id внутри пакета"
            row.error = f"{row.error}; {message}" if row.error else message
        ids.add(row.client_row_id)
    rows.append(row)


def parse_text(text: str) -> list[BulkRow]:
    if not isinstance(text, str):
        raise BulkError("Ожидается текст")
    _decode(text.encode("utf-8"))
    rows: list[BulkRow] = []
    ids: set[str] = set()
    for line_no, line in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        if not line.strip():
            continue
        parts = [part.strip(" \t") for part in line.split("|")]
        if len(parts) != 3:
            row = BulkRow(
                len(rows) + 1,
                str(line_no),
                "",
                "",
                None,
                {},
                error="В быстром формате требуется ровно два разделителя |",
            )
        else:
            row = _row([*parts, ""], len(rows) + 1, str(line_no), 4)
        _append(rows, row, ids)
    return rows


def _check_csv_quotes(text: str) -> None:
    state = "start"
    index = 0
    while index < len(text):
        char = text[index]
        if state == "quoted":
            if char == '"':
                state = "closed"
        elif state == "closed":
            if char == '"':
                state = "quoted"
            elif char == ",":
                state = "start"
            elif char in "\r\n":
                state = "start"
            else:
                raise BulkError("Некорректные кавычки CSV")
        elif char == '"':
            if state != "start":
                raise BulkError(
                    "Кавычки внутри CSV-поля должны быть удвоены и поле заключено в кавычки"
                )
            state = "quoted"
        elif char == ",":
            state = "start"
        elif char in "\r\n":
            state = "start"
        else:
            state = "unquoted"
        if char == "\r" and state != "quoted":
            if index + 1 >= len(text) or text[index + 1] != "\n":
                raise BulkError("CSV принимает только LF или CRLF")
            index += 1
        index += 1
    if state == "quoted":
        raise BulkError("Незакрытые кавычки CSV")


def _header(values: list[Any] | tuple[Any, ...]) -> int:
    if tuple(values) not in (HEADERS, (*HEADERS, "client_row_id")):
        raise BulkError(
            "Нужен заголовок service_id,target,quantity,params_json[,client_row_id] в указанном порядке"
        )
    return len(values)


def parse_csv(data: bytes) -> list[BulkRow]:
    text = _decode(data)
    _check_csv_quotes(text)
    reader = csv.reader(StringIO(text, newline=""), delimiter=",", quotechar='"', strict=True)
    rows: list[BulkRow] = []
    ids: set[str] = set()
    try:
        columns = _header(next(reader))
        previous = reader.line_num
        for values in reader:
            start, end = previous + 1, reader.line_num
            previous = end
            if not values:  # Only an empty physical line, not a row of empty cells.
                continue
            source = str(start) if start == end else f"{start}-{end}"
            _append(rows, _row(values, len(rows) + 1, source, columns), ids)
    except StopIteration as exc:
        raise BulkError("CSV не содержит заголовка") from exc
    except csv.Error as exc:
        raise BulkError("Некорректная структура CSV") from exc
    return rows


def parse_xlsx(data: bytes) -> list[BulkRow]:
    from openpyxl import load_workbook

    try:
        inspect_xlsx(data)
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except FileSafetyError as exc:
        raise BulkError(str(exc)) from exc
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise BulkError("Повреждённый XLSX") from exc
    try:
        sheet = workbook["orders"]
        sheet.reset_dimensions()  # Do not let untrusted metadata hide actual rows.
        records = sheet.iter_rows()
        try:
            header = [cell.value for cell in next(records)]
        except StopIteration as exc:
            raise BulkError("XLSX не содержит заголовка") from exc
        columns = _header(header)
        rows: list[BulkRow] = []
        ids: set[str] = set()
        for line_no, cells in enumerate(records, 2):
            if line_no > 1100:
                raise BulkError("В XLSX больше 1100 физических строк")
            values = [cell.value for cell in cells]
            if all(value is None for value in values) and not any(
                hasattr(cell, "coordinate") for cell in cells
            ):
                continue
            # Missing optional trailing empty cells are normal XLSX storage.
            if len(values) < columns:
                values.extend([None] * (columns - len(values)))
            row = _row(values, len(rows) + 1, f"orders!{line_no}", columns)
            _append(rows, row, ids)
        return rows
    except BulkError:
        raise
    except (ValueError, OSError, KeyError, TypeError, ET.ParseError) as exc:
        raise BulkError("Повреждённый XLSX") from exc
    finally:
        workbook.close()


def parse_bulk(data: bytes, format: str) -> list[BulkRow]:
    selected = format.lower().removeprefix(".")
    if selected in {"text", "txt"}:
        return parse_text(_decode(data))
    if selected == "csv":
        return parse_csv(data)
    if selected == "xlsx":
        return parse_xlsx(data)
    raise BulkError("Выберите явный формат TXT, CSV или XLSX")


def validate_bulk_row(
    row: BulkRow, schema: FormSchema, minimum: int | None = None, maximum: int | None = None
) -> dict[str, Any]:
    if row.error:
        raise ValidationError(row.error)
    if schema.target_field in row.params or "quantity" in row.params:
        raise ValidationError("params_json дублирует целевой параметр или quantity")
    values = {schema.target_field: row.target, **row.params}
    if row.quantity is not None:
        values["quantity"] = row.quantity
    return validate_order(schema, values, minimum, maximum)
