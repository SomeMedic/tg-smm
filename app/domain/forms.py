"""Versionable, data-only order forms. No schema can define an HTTP operation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any


class ValidationError(ValueError):
    """The supplied order is outside its confirmed form contract."""


MAX_TEXT_BYTES = 16 * 1024
RESERVED_FIELDS = frozenset(
    {
        "key",
        "action",
        "service",
        "service_id",
        "target",
        "params",
        "params_json",
        "client_row_id",
        "item_no",
        "source_ref",
        "url",
        "endpoint",
        "method",
        "headers",
    }
)
INTEGER_FIELDS = frozenset(
    {
        "quantity",
        "min",
        "max",
        "runs",
        "interval",
        "delay",
        "posts",
        "old_posts",
        "answer_number",
        "device",
        "type_of_traffic",
    }
)
DELAY_VALUES = (
    0,
    5,
    10,
    15,
    20,
    30,
    40,
    50,
    60,
    90,
    120,
    150,
    180,
    210,
    240,
    270,
    300,
    360,
    420,
    480,
    540,
    600,
)


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    label: str
    kind: str = "text"
    required: bool = True
    choices: tuple[str | int, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    nullable: bool = False
    allow_blank: bool = False


@dataclass(frozen=True, slots=True)
class FormSchema:
    service_type: str
    fields: list[FieldSpec] = field(default_factory=list)
    target_field: str = "link"
    provider: str = ""
    version: int = 1
    pricing_model: str = "unconfirmed"
    evidence_ref: str | None = None


def form_fields(
    schema: FormSchema,
    values: Mapping[str, Any] | None = None,
    *,
    advanced: bool = False,
) -> tuple[FieldSpec, ...]:
    """Select UI questions without changing the complete provider contract.

    Traffic's extra field becomes required only after selecting its source.
    The unused branch must not appear even in the advanced form: sending both
    branches is invalid under the provider contract. Recompute after each input
    so editing an earlier answer changes the remaining questions safely.
    """
    values = values or {}
    traffic = any(spec.name == "type_of_traffic" for spec in schema.fields)
    source = values.get("type_of_traffic")
    if isinstance(source, str) and len(source) <= 30 and source.isdecimal():
        source = int(source)
    extra = {1: "google_keyword", 2: "referring_url"}.get(source) if type(source) is int else None
    selected: list[FieldSpec] = []
    for spec in schema.fields:
        if traffic and spec.name in {"google_keyword", "referring_url"}:
            if spec.name != extra:
                continue
            spec = replace(spec, required=True)
        if advanced or spec.required or spec.name == schema.target_field:
            selected.append(spec)
    return tuple(selected)


def form_values(
    schema: FormSchema,
    values: Mapping[str, Any],
    *,
    advanced: bool = False,
) -> dict[str, Any]:
    """Keep only this wizard's fields, including the currently selected branch.

    This is a UI transition helper, not a substitute for ``validate_order``.
    It prevents values from a previous traffic source or an advanced draft
    from silently entering a new short order.
    """
    names = {spec.name for spec in form_fields(schema, values, advanced=advanced)}
    return {name: value for name, value in values.items() if name in names}


def _integer(
    name: str, label: str, *, required: bool = True, minimum: int = 1, choices: tuple[int, ...] = ()
) -> FieldSpec:
    return FieldSpec(name, label, "integer", required, choices, minimum)


LINK = FieldSpec("link", "Ссылка", "link")
QUANTITY = _integer("quantity", "Количество")
RUNS = _integer("runs", "Число запусков", required=False)
INTERVAL = _integer("interval", "Интервал в минутах", required=False)
_NORMAL = [LINK, QUANTITY, RUNS, INTERVAL]
_FIELDS: dict[str, list[FieldSpec]] = {
    "default": _NORMAL,
    "package": [LINK],
    "comments": [LINK, FieldSpec("comments", "Комментарии, каждый с новой строки", "multiline")],
    "custom_comments_package": [
        LINK,
        FieldSpec("comments", "Комментарии, каждый с новой строки", "multiline"),
    ],
    "keywords": [
        LINK,
        QUANTITY,
        FieldSpec("keywords", "Ключевые слова, каждое с новой строки", "multiline"),
    ],
    "hashtag": [LINK, QUANTITY, FieldSpec("hashtag", "Хештег")],
    "username": [LINK, QUANTITY, FieldSpec("username", "Имя пользователя")],
    "usernames": [
        LINK,
        QUANTITY,
        FieldSpec("usernames", "Имена пользователей, каждое с новой строки", "multiline"),
    ],
    "answers": [LINK, QUANTITY, _integer("answer_number", "Номер ответа")],
    "groups": [LINK, QUANTITY, FieldSpec("groups", "Группы, каждая с новой строки", "multiline")],
    "drip_feed": [
        LINK,
        QUANTITY,
        _integer("runs", "Число запусков"),
        _integer("interval", "Интервал в минутах"),
    ],
    "subscriptions": [
        FieldSpec("username", "Имя пользователя"),
        _integer("min", "Минимальное количество"),
        _integer("max", "Максимальное количество"),
        _integer("delay", "Задержка в минутах", minimum=0, choices=DELAY_VALUES),
        _integer("posts", "Число будущих публикаций", required=False),
        _integer("old_posts", "Число существующих публикаций", required=False, minimum=0),
        FieldSpec("expiry", "Дата завершения (д/м/гггг)", "date", False),
    ],
    "traffic": [
        *_NORMAL,
        FieldSpec("country", "Код или название страны"),
        _integer("device", "Устройство", choices=(1, 2, 3, 4, 5)),
        _integer("type_of_traffic", "Источник трафика", choices=(1, 2, 3)),
        FieldSpec("google_keyword", "Поисковый запрос Google", required=False),
        FieldSpec("referring_url", "Адрес источника", "link", False),
    ],
}
_COMMON = {
    "default",
    "package",
    "comments",
    "custom_comments_package",
    "answers",
    "subscriptions",
    "drip_feed",
}
_PROVIDER_TYPES = {
    "1xpanel": _COMMON | {"keywords", "hashtag", "username"},
    "soc-proof": _COMMON | {"hashtag", "username", "usernames", "traffic"},
    "smmmain": _COMMON,
    "prm4u": _COMMON | {"keywords", "traffic", "groups"},
}
_ALIASES = {
    "normal": "default",
    "default": "default",
    "package": "package",
    "comments": "comments",
    "custom comments": "comments",
    "customcomments": "comments",
    "custom comments package": "custom_comments_package",
    "keywords": "keywords",
    "seo": "keywords",
    "hashtag": "hashtag",
    "mentions with hashtags": "hashtag",
    "mentions hashtag": "hashtag",
    "username": "username",
    "mentions user followers": "username",
    "comment likes": "username",
    "usernames": "usernames",
    "mentions": "usernames",
    "mentions custom list": "usernames",
    "answer": "answers",
    "answers": "answers",
    "poll": "answers",
    "poll votes": "answers",
    "subscription": "subscriptions",
    "subscriptions": "subscriptions",
    "drip feed": "drip_feed",
    "drip-feed": "drip_feed",
    "traffic": "traffic",
    "website traffic": "traffic",
    "web traffic": "traffic",
    "groups": "groups",
    "invites from groups": "groups",
    "groups invites": "groups",
}


def _provider_name(provider: str) -> str:
    name = provider.strip().lower().replace("_", "-")
    return {
        "socproof": "soc-proof",
        "soc proof": "soc-proof",
        "1xpanel.com": "1xpanel",
        "one-x-panel": "1xpanel",
        "smm-main": "smmmain",
        "smmmain.com": "smmmain",
        "prm4u.com": "prm4u",
        "soc-proof.su": "soc-proof",
    }.get(name, name)


def schema_for(service_type: str, provider: str = "") -> FormSchema:
    """Return a documented family; this does not verify a particular service ID."""
    if not isinstance(service_type, str):
        raise ValidationError("Тип услуги должен быть строкой")
    family = _ALIASES.get(service_type.strip().lower().replace("_", " "))
    provider = _provider_name(provider)
    if family is None:
        raise ValidationError("Неизвестный тип услуги: требуется подтверждённая схема")
    if provider and (provider not in _PROVIDER_TYPES or family not in _PROVIDER_TYPES[provider]):
        raise ValidationError("Для этой панели тип услуги не подтверждён")
    return FormSchema(
        family, list(_FIELDS[family]), "username" if family == "subscriptions" else "link", provider
    )


def schema_from_snapshot(snapshot: Mapping[str, Any], provider: str = "") -> FormSchema:
    """Load a confirmed service override, otherwise use its documented family.

    Overrides are data, not templates. The caller must persist verification/evidence;
    an unchecked administrator JSON cannot enable an unknown API contract.
    """
    raw = snapshot.get("form_schema") or snapshot.get("schema")
    if raw is None:
        return schema_for(str(snapshot.get("service_type", snapshot.get("type", ""))), provider)
    if (
        not isinstance(raw, Mapping)
        or raw.get("verified") is not True
        or not raw.get("evidence_ref")
    ):
        raise ValidationError("Индивидуальная схема не подтверждена источником")
    allowed = {
        "fields",
        "target_field",
        "version",
        "pricing_model",
        "evidence_ref",
        "verified",
        "service_type",
    }
    if set(raw) - allowed:
        raise ValidationError("Схема содержит неподдерживаемые настройки")
    fields: list[FieldSpec] = []
    if not isinstance(raw.get("fields"), list) or not 1 <= len(raw["fields"]) <= 32:
        raise ValidationError("Некорректный список полей схемы")
    for spec in raw["fields"]:
        if not isinstance(spec, Mapping) or set(spec) - set(FieldSpec.__dataclass_fields__):
            raise ValidationError("Некорректное поле схемы")
        name = spec.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name)
            or name in RESERVED_FIELDS
        ):
            raise ValidationError("Запрещённое имя параметра схемы")
        if name in {f.name for f in fields}:
            raise ValidationError("Повторяющийся параметр схемы")
        kind = spec.get("kind", "text")
        if kind not in {"text", "link", "integer", "multiline", "date", "choice"}:
            raise ValidationError("Неподдерживаемый тип поля схемы")
        if name in INTEGER_FIELDS and kind != "integer":
            raise ValidationError("Числовой параметр API требует целочисленного поля")
        for flag in ("required", "nullable", "allow_blank"):
            if flag in spec and not isinstance(spec[flag], bool):
                raise ValidationError("Флаг поля должен быть логическим")
        for bound in ("minimum", "maximum"):
            if spec.get(bound) is not None and type(spec[bound]) is not int:
                raise ValidationError("Граница поля должна быть целой")
        label = spec.get("label", name)
        if not isinstance(label, str) or not label or len(label) > 200:
            raise ValidationError("Некорректная подпись поля")
        choices = spec.get("choices", ())
        if not isinstance(choices, (list, tuple)) or any(
            type(c) not in (str, int) for c in choices
        ):
            raise ValidationError("Некорректные варианты поля")
        if any(isinstance(choice, str) and not choice.strip() for choice in choices):
            raise ValidationError("Варианты поля не могут быть пустыми")
        fields.append(FieldSpec(**{**spec, "label": label, "choices": tuple(choices)}))
    target = raw.get("target_field", "link")
    if (
        target not in {f.name for f in fields}
        or next(f for f in fields if f.name == target).kind == "integer"
    ):
        raise ValidationError("Целевое поле схемы не определено")
    version = raw.get("version", 1)
    if type(version) is not int or version < 1:
        raise ValidationError("Некорректная версия схемы")
    model = raw.get("pricing_model", "unconfirmed")
    if not isinstance(model, str):
        raise ValidationError("Некорректная единица цены")
    return FormSchema(
        str(raw.get("service_type", snapshot.get("type", "custom"))),
        fields,
        target,
        _provider_name(provider),
        version,
        model,
        str(raw["evidence_ref"]),
    )


def _value(field: FieldSpec, value: Any) -> Any:
    if value is None:
        if field.nullable:
            return None
        raise ValidationError(f"{field.label}: null недопустим")
    parsed: str | int
    if field.kind == "integer":
        if type(value) is int:
            parsed = value
        elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
            try:
                parsed = int(value)
            except ValueError as exc:
                raise ValidationError(f"{field.label}: слишком большое число") from exc
        else:
            raise ValidationError(f"{field.label}: требуется целое число")
        if field.minimum is not None and parsed < field.minimum:
            raise ValidationError(f"{field.label}: меньше допустимого минимума")
        if field.maximum is not None and parsed > field.maximum:
            raise ValidationError(f"{field.label}: больше допустимого максимума")
    else:
        if not isinstance(value, str):
            raise ValidationError(f"{field.label}: требуется строка")
        if len(value.encode("utf-8")) > MAX_TEXT_BYTES or "\x00" in value:
            raise ValidationError(f"{field.label}: недопустимый размер или символ")
        if not field.allow_blank and not value.strip():
            raise ValidationError(f"{field.label}: пустое значение недопустимо")
        if field.kind != "multiline" and any(c in value for c in "\r\n"):
            raise ValidationError(f"{field.label}: перенос строки недопустим")
        if field.kind == "date":
            if not re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", value):
                raise ValidationError(f"{field.label}: требуется дата д/м/гггг")
            try:
                datetime.strptime(value, "%d/%m/%Y")
            except ValueError as exc:
                raise ValidationError(f"{field.label}: недопустимая дата") from exc
        parsed = value
    if field.choices and parsed not in field.choices:
        raise ValidationError(f"{field.label}: неподдерживаемое значение")
    return parsed


def validate_order(
    schema: FormSchema,
    values: dict[str, Any],
    minimum: int | None = None,
    maximum: int | None = None,
) -> dict[str, Any]:
    """Validate API field names, preserving text exactly and returning typed ints."""
    if not isinstance(values, dict):
        raise ValidationError("Параметры должны быть объектом")
    for spec in schema.fields:
        if spec.name in RESERVED_FIELDS:
            raise ValidationError("Запрещённое имя параметра схемы")
        if spec.name in INTEGER_FIELDS and spec.kind != "integer":
            raise ValidationError("Числовой параметр API требует целочисленного поля")
    names = {f.name for f in schema.fields}
    if set(values) - names:
        raise ValidationError(
            "Неизвестные параметры: " + ", ".join(sorted(str(k) for k in set(values) - names))
        )
    result: dict[str, Any] = {}
    for spec in schema.fields:
        if spec.name not in values:
            if spec.required:
                raise ValidationError(f"{spec.label}: обязательное поле")
            continue
        result[spec.name] = _value(spec, values[spec.name])
    for name in ("quantity", "min", "max"):
        value = result.get(name)
        if value is not None:
            if minimum is not None and value < minimum:
                raise ValidationError(f"{name}: меньше минимума услуги {minimum}")
            if maximum is not None and value > maximum:
                raise ValidationError(f"{name}: больше максимума услуги {maximum}")
    if (
        result.get("min") is not None
        and result.get("max") is not None
        and result["min"] > result["max"]
    ):
        raise ValidationError("Минимум подписки превышает максимум")
    if ("runs" in result) != ("interval" in result):
        raise ValidationError("Для drip-feed одновременно нужны runs и interval")
    if "type_of_traffic" in result:
        required = {1: "google_keyword", 2: "referring_url"}.get(result["type_of_traffic"])
        if required and not result.get(required):
            raise ValidationError(f"{required}: обязателен для выбранного источника трафика")
        if any(name in result and name != required for name in ("google_keyword", "referring_url")):
            raise ValidationError("Дополнительное поле не соответствует источнику трафика")
    return result


def estimate_cost(
    rate: Decimal, quantity: int | None, params: dict[str, Any], pricing_model: str = "per_1000"
) -> Decimal | None:
    """Apply only an explicitly established unit; never infer comments/subscription cost."""
    if not isinstance(rate, Decimal) or not rate.is_finite() or rate < 0:
        raise ValidationError("Ставка должна быть конечным неотрицательным Decimal")
    if pricing_model in {"package", "fixed"}:
        return rate if quantity is None and not params.get("runs") else None
    if pricing_model in {"per_1000_comments", "per_comment"}:
        comments = params.get("comments")
        if quantity is not None or not isinstance(comments, str) or not comments.strip():
            return None
        quantity = len([line for line in comments.splitlines() if line.strip()])
        pricing_model = "per_1000" if pricing_model == "per_1000_comments" else "per_unit"
    if quantity is None or type(quantity) is not int or quantity <= 0:
        return None
    if pricing_model not in {
        "per_1000",
        "per_unit",
        "per_1000_total",
        "per_1000_per_run",
        "per_unit_per_run",
    }:
        return None
    runs = params.get("runs", 1)
    if type(runs) is not int or runs <= 0:
        return None
    if runs != 1 and pricing_model in {"per_1000", "per_unit"}:
        return None  # The meaning of quantity across runs has not been established.
    multiplier = runs if pricing_model.endswith("_per_run") else 1
    with localcontext() as ctx:
        ctx.prec = max(
            28, len(rate.as_tuple().digits) + len(str(quantity)) + len(str(multiplier)) + 8
        )
        amount = rate * quantity * multiplier
        return amount / 1000 if pricing_model.startswith("per_1000") else amount
