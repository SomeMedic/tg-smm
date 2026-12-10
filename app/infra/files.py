"""Bounded in-memory spreadsheet inspection and literal-safe report exports."""

from __future__ import annotations

import csv
import json
import re
import xml.etree.ElementTree as ET
import zlib
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import PurePosixPath
from typing import Any
from zipfile import BadZipFile, ZipFile

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_RATIO = 50
MAX_XLSX_ROWS = 1100
MAX_COLUMNS = 5


class FileSafetyError(ValueError):
    pass


def check_upload(data: bytes) -> None:
    if not isinstance(data, bytes):
        raise FileSafetyError("Требуются байты файла")
    if len(data) > MAX_UPLOAD_BYTES:
        raise FileSafetyError("Файл превышает 10 MiB")


def _xml(data: bytes) -> ET.Element:
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.IGNORECASE):
        raise FileSafetyError("XML DTD и entities запрещены")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise FileSafetyError("Повреждённый XML в XLSX") from exc


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def inspect_xlsx(data: bytes) -> None:
    """Inspect the archive and raw formula XML before a library reads values.

    Nothing is extracted to disk. Both declared ZIP limits and actual decoded
    XML/cells are checked; a forged worksheet dimension cannot bypass bounds.
    """
    check_upload(data)
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                raise FileSafetyError("В XLSX слишком много ZIP-элементов")
            names = [entry.filename for entry in entries]
            if len(set(names)) != len(names):
                raise FileSafetyError("Повторяющиеся ZIP-элементы")
            expanded = sum(entry.file_size for entry in entries)
            compressed = sum(entry.compress_size for entry in entries)
            if expanded > MAX_UNCOMPRESSED_BYTES or expanded > MAX_ZIP_RATIO * max(compressed, 1):
                raise FileSafetyError("Превышен размер или коэффициент распаковки XLSX")
            for entry in entries:
                name = entry.filename
                if (
                    "\\" in name
                    or name.startswith("/")
                    or ".." in PurePosixPath(name).parts
                    or entry.flag_bits & 1
                ):
                    raise FileSafetyError("Небезопасный путь или зашифрованный ZIP-элемент")
                lower = name.lower()
                if "vba" in lower or "externallinks/" in lower or "embeddings/" in lower:
                    raise FileSafetyError("Макросы, внешние ссылки и вложенные объекты запрещены")
            if "xl/workbook.xml" not in names or "[Content_Types].xml" not in names:
                raise FileSafetyError("Это не XLSX workbook")
            sheet_count = 0
            for entry in entries:
                if not entry.filename.endswith((".xml", ".rels")):
                    continue
                raw = archive.read(entry)
                if len(raw) != entry.file_size:
                    raise FileSafetyError("Повреждённый ZIP-элемент")
                root = _xml(raw)
                if entry.filename == "[Content_Types].xml":
                    if any(
                        "macroenabled" in str(value).lower() or "vbaproject" in str(value).lower()
                        for node in root.iter()
                        for value in node.attrib.values()
                    ):
                        raise FileSafetyError("Макросы запрещены")
                if entry.filename.endswith(".rels"):
                    for node in root.iter():
                        if _local(node.tag) == "Relationship":
                            target = node.get("Target", "")
                            if (
                                node.get("TargetMode", "").lower() == "external"
                                or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target)
                                or target.startswith("//")
                            ):
                                raise FileSafetyError("Внешние отношения XLSX запрещены")
                if entry.filename == "xl/workbook.xml":
                    sheets = [node for node in root.iter() if _local(node.tag) == "sheet"]
                    if (
                        len(sheets) != 1
                        or sheets[0].get("name") != "orders"
                        or sheets[0].get("state", "visible") != "visible"
                    ):
                        raise FileSafetyError("Нужен один видимый лист orders")
                if entry.filename.startswith("xl/worksheets/") and entry.filename.endswith(".xml"):
                    sheet_count += 1
                    rows = 0
                    for node in root.iter():
                        kind = _local(node.tag)
                        if kind in {"f", "mergeCell", "mergeCells"}:
                            raise FileSafetyError("Формулы и объединённые ячейки запрещены")
                        if kind == "row":
                            rows += 1
                            try:
                                row_no = int(node.get("r", "0"))
                            except ValueError as exc:
                                raise FileSafetyError("Некорректный номер строки XLSX") from exc
                            if rows > MAX_XLSX_ROWS or not 1 <= row_no <= MAX_XLSX_ROWS:
                                raise FileSafetyError("В XLSX больше 1100 физических строк")
                            if (
                                len([child for child in node if _local(child.tag) == "c"])
                                > MAX_COLUMNS
                            ):
                                raise FileSafetyError("В XLSX больше пяти колонок")
                        if kind == "c":
                            ref = node.get("r", "")
                            if not re.fullmatch(r"[A-E][1-9][0-9]{0,3}", ref):
                                raise FileSafetyError(
                                    "Некорректный адрес или больше пяти колонок XLSX"
                                )
                            if int(ref[1:]) > MAX_XLSX_ROWS:
                                raise FileSafetyError("В XLSX больше 1100 физических строк")
            if sheet_count != 1:
                raise FileSafetyError("Нужен ровно один лист XLSX")
    except (
        BadZipFile,
        KeyError,
        OSError,
        RuntimeError,
        NotImplementedError,
        OverflowError,
        zlib.error,
    ) as exc:
        raise FileSafetyError("Повреждённый или неподдерживаемый XLSX") from exc


def _report_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise FileSafetyError("Нельзя экспортировать неконечную денежную сумму")
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    if isinstance(value, str):
        return value
    if type(value) in (bool, int, float):
        return value
    return str(value)


def _columns(rows: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(str(key) for row in rows for key in row))


def _csv_value(value: Any) -> Any:
    value = _report_value(value)
    # Leading whitespace/control characters can hide a formula prefix in Excel.
    if isinstance(value, str) and value.lstrip(" \t\r\n\v\f").startswith(("=", "+", "-", "@")):
        return "'" + value
    if isinstance(value, str) and value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def export_csv(rows: list[dict[str, Any]]) -> bytes:
    columns = _columns(rows)
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    if columns:
        writer.writerow([_csv_value(key) for key in columns])
        for row in rows:
            writer.writerow([_csv_value(row.get(key)) for key in columns])
    return stream.getvalue().encode("utf-8-sig")


def export_xlsx(rows: list[dict[str, Any]]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("orders")
    columns = _columns(rows)

    def cells(values: list[Any]) -> list[Any]:
        result = []
        for value in values:
            value = _report_value(value)
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"  # Never infer formulas, links, IDs or Decimal numbers.
                cell.number_format = "@"
            result.append(cell)
        return result

    if columns:
        sheet.append(cells(columns))
        for row in rows:
            sheet.append(cells([row.get(key) for key in columns]))
    output = BytesIO()
    workbook.save(output)
    # XML parsers normalize literal CR to LF. Encode CR as a character reference
    # so the exported user's text survives both Excel and library round-trips.
    preserved = BytesIO()
    with ZipFile(BytesIO(output.getvalue())) as original, ZipFile(preserved, "w") as archive:
        for entry in original.infolist():
            data = original.read(entry)
            if entry.filename.endswith(".xml"):
                data = data.replace(b"\r", b"&#13;")
            archive.writestr(entry, data)
    return preserved.getvalue()
