from __future__ import annotations

import csv
import hashlib
import json
from decimal import Decimal, localcontext
from io import BytesIO, StringIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from app.domain.bulk import (
    BulkError,
    parse_bulk,
    parse_csv,
    parse_text,
    parse_xlsx,
    validate_bulk_row,
)
from app.domain.forms import (
    INTEGER_FIELDS,
    RESERVED_FIELDS,
    FieldSpec,
    FormSchema,
    ValidationError,
    estimate_cost,
    form_fields,
    form_values,
    schema_for,
    schema_from_snapshot,
    validate_order,
)
from app.infra.files import MAX_UPLOAD_BYTES, export_csv, export_xlsx

HEADER = ["service_id", "target", "quantity", "params_json"]


@pytest.mark.parametrize("provider", ["1xpanel", "soc-proof", "smmmain", "prm4u"])
def test_short_form_hides_optional_runs_without_changing_provider_contract(provider):
    schema = schema_for("Default", provider)
    original = list(schema.fields)
    assert [field.name for field in form_fields(schema)] == ["link", "quantity"]
    assert [field.name for field in form_fields(schema, advanced=True)] == [
        "link",
        "quantity",
        "runs",
        "interval",
    ]
    assert schema.fields == original
    advanced = {"link": "target", "quantity": 100, "runs": 2, "interval": 5}
    assert validate_order(schema, advanced) == advanced
    assert form_values(schema, advanced) == {"link": "target", "quantity": 100}
    assert form_values(schema, advanced, advanced=True) == advanced


@pytest.mark.parametrize(
    "family,provider,names",
    [
        ("package", "1xpanel", ["link"]),
        ("comments", "smmmain", ["link", "comments"]),
        ("custom_comments_package", "soc-proof", ["link", "comments"]),
        ("keywords", "1xpanel", ["link", "quantity", "keywords"]),
        ("hashtag", "soc-proof", ["link", "quantity", "hashtag"]),
        ("username", "1xpanel", ["link", "quantity", "username"]),
        ("usernames", "soc-proof", ["link", "quantity", "usernames"]),
        ("answers", "smmmain", ["link", "quantity", "answer_number"]),
        ("groups", "prm4u", ["link", "quantity", "groups"]),
        ("drip_feed", "smmmain", ["link", "quantity", "runs", "interval"]),
        ("subscriptions", "soc-proof", ["username", "min", "max", "delay"]),
    ],
)
def test_short_form_retains_service_specific_required_fields(family, provider, names):
    schema = schema_for(family, provider)
    assert [field.name for field in form_fields(schema)] == names
    assert all(field.required for field in form_fields(schema))


@pytest.mark.parametrize("provider", ["soc-proof", "prm4u"])
@pytest.mark.parametrize("advanced", [False, True])
@pytest.mark.parametrize(
    "source,dependent",
    [
        (None, None),
        (1, "google_keyword"),
        (2, "referring_url"),
        (3, None),
        ("01", "google_keyword"),
    ],
)
def test_traffic_questions_follow_current_source_and_promote_required_field(
    provider, advanced, source, dependent
):
    schema = schema_for("Traffic", provider)
    values = {} if source is None else {"type_of_traffic": source}
    fields = form_fields(schema, values, advanced=advanced)
    extras = [field for field in fields if field.name in {"google_keyword", "referring_url"}]
    assert [field.name for field in extras] == ([dependent] if dependent else [])
    assert all(field.required for field in extras)
    assert all(
        not field.required
        for field in schema.fields
        if field.name in {"google_keyword", "referring_url"}
    )
    assert {field.name for field in fields} >= {
        "link",
        "quantity",
        "country",
        "device",
        "type_of_traffic",
    }
    assert ("runs" in {field.name for field in fields}) is advanced


@pytest.mark.parametrize("advanced", [False, True])
def test_traffic_source_edit_drops_stale_branch_before_final_validation(advanced):
    schema = schema_for("Traffic", "soc-proof")
    values = {
        "link": "target",
        "quantity": 100,
        "country": "United States",
        "device": 5,
        "type_of_traffic": 2,
        "google_keyword": "old keyword",
        "referring_url": "https://example.org",
    }
    cleaned = form_values(schema, values, advanced=advanced)
    assert "google_keyword" not in cleaned
    assert validate_order(schema, cleaned) == {
        key: value for key, value in values.items() if key != "google_keyword"
    }
    with pytest.raises(ValidationError, match="не соответствует"):
        validate_order(schema, values)
    del cleaned["referring_url"]
    with pytest.raises(ValidationError, match="обязателен"):
        validate_order(schema, cleaned)


def test_short_form_keeps_confirmed_override_required_fields_and_target():
    schema = FormSchema(
        "custom",
        [
            FieldSpec("username", "Цель", required=False),
            FieldSpec("required_custom", "Обязательное поле"),
            FieldSpec("optional_custom", "Дополнительное поле", required=False),
        ],
        target_field="username",
    )
    assert [field.name for field in form_fields(schema)] == ["username", "required_custom"]
    assert [field.name for field in form_fields(schema, advanced=True)] == [
        "username",
        "required_custom",
        "optional_custom",
    ]


@pytest.mark.parametrize("source", [[], {}, True, "1" * 5000])
def test_invalid_traffic_selector_does_not_select_an_arbitrary_branch(source):
    schema = schema_for("Traffic", "soc-proof")
    names = {field.name for field in form_fields(schema, {"type_of_traffic": source})}
    assert not names & {"google_keyword", "referring_url"}


def csv_data(rows, header=HEADER):
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def xlsx_data(rows, header=HEADER, change=None):
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "orders"
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    if change:
        change(workbook, sheet)
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def rewrite_zip(data, replace=None, add=None):
    output = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(output, "w", ZIP_DEFLATED) as result:
        for item in original.infolist():
            value = original.read(item)
            if replace and item.filename in replace:
                value = replace[item.filename](value)
            result.writestr(item.filename, value)
        for name, value in (add or {}).items():
            result.writestr(name, value)
    return output.getvalue()


def normalized(rows):
    return [
        (r.item_no, r.service_id, r.target, r.quantity, r.params, r.client_row_id, r.error)
        for r in rows
    ]


@pytest.mark.parametrize(
    "provider", ["1xpanel", "soc-proof", "smmmain", "prm4u", "one_x_panel", "soc_proof", "smm_main"]
)
def test_common_documented_families(provider):
    normal = schema_for("Default", provider)
    assert [f.name for f in normal.fields] == ["link", "quantity", "runs", "interval"]
    assert validate_order(
        normal, {"link": "post", "quantity": "00100", "runs": "2", "interval": "5"}, 10, 200
    ) == {"link": "post", "quantity": 100, "runs": 2, "interval": 5}
    assert validate_order(schema_for("Package", provider), {"link": "post"}) == {"link": "post"}
    assert (
        validate_order(
            schema_for("Custom Comments", provider),
            {"link": "post", "comments": " first \r\nsecond\n"},
        )["comments"]
        == " first \r\nsecond\n"
    )
    assert "quantity" not in {f.name for f in schema_for("Custom Comments", provider).fields}
    assert "quantity" not in {f.name for f in schema_for("Subscriptions", provider).fields}


@pytest.mark.parametrize(
    "provider,family,extra",
    [
        ("1xpanel", "keywords", {"keywords": "Пример\nTwo"}),
        ("1xpanel", "Mentions with Hashtags", {"hashtag": "#MiXeD"}),
        ("1xpanel", "Comment Likes", {"username": "@Mixed_User"}),
        ("soc-proof", "Mentions Custom List", {"usernames": "One\n@Two"}),
        ("soc-proof", "hashtag", {"hashtag": "#тест"}),
        ("prm4u", "Invites from Groups", {"groups": "Group1\r\nGroup2"}),
        ("prm4u", "Groups Invites", {"groups": "Group1\r\nGroup2"}),
        ("prm4u", "keywords", {"keywords": "one\ntwo"}),
        ("smmmain", "Poll", {"answer_number": "3"}),
    ],
)
def test_documented_special_fields_preserved(provider, family, extra):
    values = {"link": "target", "quantity": "100", **extra}
    parsed = validate_order(schema_for(family, provider), values)
    for key, value in extra.items():
        assert parsed[key] == (int(value) if key == "answer_number" else value)


@pytest.mark.parametrize(
    "values",
    [
        {"link": "post", "quantity": True},
        {"link": "post", "quantity": "1e3"},
        {"link": "post", "quantity": 1.0},
        {"link": "post", "quantity": None},
        {"link": "post", "quantity": 0},
        {"link": "post", "quantity": 9},
        {"link": "post", "quantity": 201},
        {"link": "post", "quantity": 100, "action": "add"},
        {"link": "post", "quantity": 100, "unexpected": "x"},
        {"link": "post", "quantity": 100, "runs": 2},
    ],
)
def test_normal_rejects_bad_types_bounds_and_unknown_keys(values):
    with pytest.raises(ValidationError):
        validate_order(schema_for("Default"), values, 10, 200)


def test_unknown_type_and_cross_provider_family_are_blocked():
    with pytest.raises(ValidationError):
        schema_for("Future Undocumented Type", "1xpanel")
    with pytest.raises(ValidationError):
        schema_for("Traffic", "smmmain")


def test_subscription_contract_and_future_cost_stays_unknown():
    schema = schema_for("Subscriptions", "soc-proof")
    values = {
        "username": "@Mixed",
        "min": "10",
        "max": 20,
        "delay": "0",
        "posts": 2,
        "old_posts": 0,
        "expiry": "7/12/2026",
    }
    result = validate_order(schema, values, 5, 100)
    assert result == {**values, "min": 10, "delay": 0}
    assert estimate_cost(Decimal("1.234567"), None, result) is None
    for invalid in (
        {"delay": 6},
        {"expiry": "31/2/2026"},
        {"min": 30},
        {"quantity": 100},
        {"posts": None},
    ):
        with pytest.raises(ValidationError):
            validate_order(schema, {**values, **invalid})


@pytest.mark.parametrize("provider", ["soc-proof", "prm4u"])
def test_traffic_enums_and_conditions(provider):
    schema = schema_for("Web Traffic", provider)
    values = {
        "link": "target",
        "quantity": 100,
        "country": "United States",
        "device": "5",
        "type_of_traffic": "1",
        "google_keyword": "a keyword",
    }
    result = validate_order(schema, values)
    assert result["device"] == 5
    assert result["country"] == "United States"
    with pytest.raises(ValidationError):
        validate_order(schema, {**values, "device": 6})
    with pytest.raises(ValidationError):
        validate_order(schema, {**values, "google_keyword": ""})
    with pytest.raises(ValidationError):
        validate_order(schema, {**values, "referring_url": "https://example.org"})
    result = validate_order(
        schema,
        {
            k: v
            for k, v in {
                **values,
                "type_of_traffic": 2,
                "referring_url": "https://example.org",
            }.items()
            if k != "google_keyword"
        },
    )
    assert result["referring_url"] == "https://example.org"


def test_verified_custom_schema_requires_evidence_and_blocks_templates():
    override = {
        "verified": True,
        "evidence_ref": "provider-ticket-123",
        "target_field": "username",
        "version": 2,
        "fields": [
            {"name": "username", "label": "Пользователь", "kind": "text", "required": True},
            {"name": "extra", "label": "Параметр", "required": False, "nullable": True},
        ],
    }
    schema = schema_from_snapshot({"type": "Unlisted", "form_schema": override}, "1xpanel")
    assert schema.version == 2
    assert validate_order(schema, {"username": "@name", "extra": None})["extra"] is None
    assert "extra" not in validate_order(schema, {"username": "@name"})
    for invalid in (
        {"verified": False},
        {"evidence_ref": ""},
        {"endpoint": "https://other.invalid"},
        {"fields": [{"name": "key", "label": "key"}]},
    ):
        with pytest.raises(ValidationError):
            schema_from_snapshot({"form_schema": {**override, **invalid}})


@pytest.mark.parametrize("name", sorted(INTEGER_FIELDS))
@pytest.mark.parametrize("kind", ["text", "choice", "multiline"])
def test_custom_schema_cannot_retype_canonical_integer_params(name, kind):
    schema = {
        "verified": True,
        "evidence_ref": "provider:confirmed",
        "fields": [
            {"name": "link", "label": "Цель"},
            {"name": name, "label": "Число", "kind": kind},
        ],
    }
    with pytest.raises(ValidationError):
        schema_from_snapshot({"schema": schema})
    poisoned = FormSchema("custom", [FieldSpec("link", "Цель"), FieldSpec(name, "Число", kind)])
    with pytest.raises(ValidationError):
        validate_order(poisoned, {"link": "target", name: "10"}, 1, 100)


@pytest.mark.parametrize("name", sorted(RESERVED_FIELDS))
def test_reserved_parameter_cannot_be_authorized_by_direct_schema(name):
    schema = FormSchema("custom", [FieldSpec(name, "Служебное поле")])
    with pytest.raises(ValidationError):
        validate_order(schema, {name: "injected"})


def test_optional_or_explicitly_nullable_integer_bounds_have_safe_semantics():
    schema = FormSchema(
        "custom",
        [
            FieldSpec("link", "Цель"),
            FieldSpec("min", "Минимум", "integer", False, nullable=True),
            FieldSpec("max", "Максимум", "integer", False, nullable=True),
        ],
    )
    assert validate_order(schema, {"link": "target"}, 1, 100) == {"link": "target"}
    assert validate_order(schema, {"link": "target", "min": None, "max": 10}, 1, 100) == {
        "link": "target",
        "min": None,
        "max": 10,
    }
    with pytest.raises(ValidationError):
        validate_order(
            schema_for("Subscriptions"),
            {"username": "name", "min": None, "max": 10, "delay": 0},
            1,
            100,
        )


def test_cost_uses_only_proven_unit_and_keeps_decimal_precision():
    rate = Decimal("0.123456789012345678901234567890123456789")
    with localcontext() as context:
        context.prec = 100
        expected = rate * 1234567 / 1000
    assert estimate_cost(rate, 1234567, {}) == expected
    assert estimate_cost(rate, None, {}, "package") == rate
    assert estimate_cost(rate, 100, {}, "package") is None
    assert estimate_cost(rate, 100, {"runs": 3}) is None
    assert estimate_cost(Decimal("2.5"), 100, {"runs": 3}, "per_1000_per_run") == Decimal("0.75")
    assert estimate_cost(rate, None, {"comments": "one\ntwo"}) is None
    assert estimate_cost(rate, 100, {}, "unconfirmed") is None
    with pytest.raises(ValidationError):
        estimate_cost(Decimal("NaN"), 1, {})


def test_logical_golden_is_identical_in_all_formats():
    records = [["00100", "https://example.org/1", "100", "{}"], ["00100", "#target", "200", ""]]
    text = "\ufeff\n00100 | https://example.org/1 | 100\n\n00100 | #target | 200\n"
    rows = parse_text(text)
    assert (
        normalized(rows)
        == normalized(parse_csv(csv_data(records)))
        == normalized(parse_xlsx(xlsx_data(records)))
    )
    assert [row.source_ref for row in rows] == ["2", "4"]
    assert [row.source_ref for row in parse_xlsx(xlsx_data(records))] == ["orders!2", "orders!3"]


def test_extended_csv_xlsx_preserve_comments_quotes_commas_target_pipe_and_client_id():
    comments = 'Первый, "сложный"\r\nВторой\n'
    records = [
        [
            "00200",
            'target|comma,quote"',
            "",
            json.dumps({"comments": comments}, ensure_ascii=False),
            "row-01",
        ]
    ]
    header = [*HEADER, "client_row_id"]
    csv_rows = parse_csv(csv_data(records, header))
    assert normalized(csv_rows) == normalized(parse_xlsx(xlsx_data(records, header)))
    assert csv_rows[0].params == {"comments": comments}
    assert validate_bulk_row(csv_rows[0], schema_for("Custom Comments")) == {
        "link": records[0][1],
        "comments": comments,
    }


def test_csv_actual_multiline_field_preserves_source_range():
    rows = parse_csv(csv_data([["01", "first\nsecond", 10, "{}"], ["02", "next", 10, "{}"]]))
    assert [row.source_ref for row in rows] == ["2-3", "4"]
    assert rows[0].target == "first\nsecond"


def test_blank_positions_errors_and_intentional_duplicates_are_retained():
    rows = parse_csv(
        b"service_id,target,quantity,params_json\n\n,,,\n001,x,100,{}\n001,x,100,{}\n002,y,notinteger,{}\n"
    )
    assert [row.item_no for row in rows] == [1, 2, 3, 4]
    assert rows[0].source_ref == "3" and rows[0].error
    assert rows[1].error is None and rows[2].error is None
    assert rows[3].error and rows[3].source_ref == "6"
    text = parse_text("\n001|a|100\nwrong|too|many|fields\n001|a|100\n")
    assert len(text) == 3 and text[1].error
    rows = parse_xlsx(xlsx_data([["", "", "", ""], ["001", "x", 100, "{}"]]))
    assert len(rows) == 2 and rows[0].error


@pytest.mark.parametrize(
    "payload",
    [
        b"service_id;target;quantity;params_json\n1;x;1;{}\n",
        b"target,service_id,quantity,params_json\n",
        b"service_id,target,quantity,quantity\n",
        b'service_id,target,quantity,params_json\n1,"unterminated,100,{}',
        b'service_id,target,quantity,params_json\n1,x"y,100,{}',
        b'service_id,target,quantity,params_json\n1,"x"bad,100,{}',
        b"service_id,target,quantity,params_json\r1,x,100,{}",
        b"\xff\xfe\x00",
    ],
)
def test_malformed_csv_rejects_whole_file(payload):
    with pytest.raises(BulkError):
        parse_csv(payload)


def test_bad_row_column_counts_do_not_reject_other_records():
    rows = parse_csv(
        b"service_id,target,quantity,params_json\n1,x,100\n2,y,100,{},extra\n3,z,100,{}\n"
    )
    assert [row.error is None for row in rows] == [False, False, True]


@pytest.mark.parametrize(
    "raw",
    [
        '{"comments":"a","comments":"b"}',
        '{"key":"secret"}',
        '{"action":"add"}',
        '{"service":"1"}',
        '{"quantity":100}',
        '{"link":"override"}',
        '{"target":"override"}',
        '{"comments":["a"]}',
        '{"comments":{"url":"https://invalid"}}',
        '{"comments":true}',
        '{"answer_number":1.0}',
        '{"comments":NaN}',
        '["a"]',
        "NULL",
    ],
)
def test_unsafe_json_is_a_row_error(raw):
    row = parse_csv(csv_data([["001", "target", "100", raw]]))[0]
    assert row.error


def test_unknown_and_null_are_checked_against_specific_schema():
    for params in ({"unconfirmed_param": "value"}, {"hashtag": None}):
        row = parse_csv(csv_data([["001", "target", "100", json.dumps(params)]]))[0]
        with pytest.raises(ValidationError):
            validate_bulk_row(row, schema_for("hashtag", "soc-proof"))
    row = parse_csv(
        csv_data([["001", "name", "", '{"username":"override","min":10,"max":20,"delay":0}']])
    )[0]
    with pytest.raises(ValidationError):
        validate_bulk_row(row, schema_for("Subscriptions"))


def test_client_ids_are_unique_and_bounded():
    records = [
        ["001", "target", 100, "{}", "same"],
        ["001", "target", 100, "{}", "same"],
        ["001", "target", 100, "{}", "x" * 65],
    ]
    rows = parse_csv(csv_data(records, [*HEADER, "client_row_id"]))
    assert rows[0].error is None and rows[1].error and rows[2].error


@pytest.mark.parametrize("count", [100, 1000])
def test_bounded_large_golden_in_all_formats(count):
    records = [
        [f"00{i:04}", hashlib.sha256(str(i).encode()).hexdigest(), "100", "{}"]
        for i in range(count)
    ]
    text = "\n".join("|".join(record[:3]) for record in records)
    expected = normalized(parse_text(text))
    assert len(expected) == count
    assert (
        expected
        == normalized(parse_csv(csv_data(records)))
        == normalized(parse_xlsx(xlsx_data(records)))
    )


def test_row_file_and_text_field_limits():
    with pytest.raises(BulkError):
        parse_text("1|target|100\n" * 1001)
    with pytest.raises(BulkError):
        parse_csv(b"x" * (MAX_UPLOAD_BYTES + 1))
    rows = parse_csv(
        csv_data(
            [
                ["001", "x" * (16 * 1024 + 1), 100, "{}"],
                ["001", "x", 100, '{"comments":"' + "x" * (32 * 1024) + '"}'],
            ]
        )
    )
    assert all(row.error for row in rows)
    rows = parse_csv(
        csv_data([["001", "x" * (256 * 1024), 100, "{}"], ["002", "valid", 100, "{}"]])
    )
    assert rows[0].error and rows[1].error is None
    with pytest.raises(BulkError):
        parse_bulk(b"1|x|100", "guess")


@pytest.mark.parametrize("service_id", [100, 1.2e20, True])
def test_excel_numeric_ids_are_never_repaired(service_id):
    row = parse_xlsx(xlsx_data([[service_id, "target", 100, "{}"]]))[0]
    assert row.error


def test_scientific_string_id_and_fractional_quantity_are_errors():
    rows = parse_csv(csv_data([["1e3", "target", 100, "{}"], ["001", "target", "1.5", "{}"]]))
    assert all(row.error for row in rows)


@pytest.mark.parametrize(
    "change",
    [
        lambda wb, ws: setattr(ws["A2"], "value", "=1+1"),
        lambda wb, ws: ws.merge_cells("A2:B2"),
        lambda wb, ws: wb.create_sheet("hidden").__setattr__("sheet_state", "hidden"),
        lambda wb, ws: ws.cell(2, 6, "extra"),
        lambda wb, ws: ws.cell(1101, 1, "extra"),
        lambda wb, ws: setattr(ws["B2"], "hyperlink", "https://example.org"),
    ],
)
def test_unsafe_xlsx_structure_is_rejected(change):
    with pytest.raises(BulkError):
        parse_xlsx(xlsx_data([["001", "target", 100, "{}"]], change=change))


def test_raw_formula_cached_value_macros_entities_and_external_relations_rejected():
    clean = xlsx_data([["001", "target", 100, "{}"]])
    malicious = [
        rewrite_zip(
            clean,
            {
                "xl/worksheets/sheet1.xml": lambda data: data.replace(
                    b'<c r="C2" t="n"><v>100</v></c>', b'<c r="C2"><f>1+1</f><v>100</v></c>'
                )
            },
        ),
        rewrite_zip(clean, add={"xl/vbaProject.bin": b"macro"}),
        rewrite_zip(
            clean, {"xl/workbook.xml": lambda data: b'<!DOCTYPE x [<!ENTITY x "bad">]>' + data}
        ),
        rewrite_zip(
            clean,
            add={
                "xl/_rels/evil.rels": b'<Relationships><Relationship TargetMode="External" Target="https://invalid"/></Relationships>'
            },
        ),
        rewrite_zip(clean, add={"../evil.xml": b"<x/>"}),
    ]
    for payload in malicious:
        with pytest.raises(BulkError):
            parse_xlsx(payload)


def test_forged_dimensions_do_not_hide_data():
    clean = xlsx_data([["001", "target", 100, "{}"]])
    payload = rewrite_zip(
        clean,
        {"xl/worksheets/sheet1.xml": lambda data: data.replace(b'ref="A1:D2"', b'ref="A1:A1"')},
    )
    rows = parse_xlsx(payload)
    assert len(rows) == 1 and rows[0].service_id == "001"


def test_zip_bombs_entry_count_and_corrupt_files_are_rejected():
    clean = xlsx_data([["001", "target", 100, "{}"]])
    bomb = rewrite_zip(clean, add={"filler.txt": b"0" * 2_000_000})
    many = rewrite_zip(clean, add={f"extra/{i}.txt": b"" for i in range(2001)})
    for payload in (bomb, many, b"not a zip", b"PK\x03\x04truncated"):
        with pytest.raises(BulkError):
            parse_xlsx(payload)


def test_exports_escape_csv_formulas_and_keep_xlsx_literals_ids_and_money():
    values = [
        "=1+1",
        "+cmd",
        "-cmd",
        "@SUM(1)",
        "  =1",
        "\t=1",
        "\r=1",
        'plain,"quoted"\nline',
        "00123",
    ]
    money = Decimal("12345678901234567890.1234567890123456789")
    records = [{"id": "00001", "text": value, "amount": money} for value in values]
    parsed = list(csv.DictReader(StringIO(export_csv(records).decode("utf-8-sig"), newline="")))
    assert [row["text"] for row in parsed[:7]] == ["'" + value for value in values[:7]]
    assert parsed[-1]["id"] == "00001" and parsed[-1]["amount"] == str(money)
    workbook = load_workbook(BytesIO(export_xlsx(records)), data_only=False)
    try:
        sheet = workbook["orders"]
        assert [sheet.cell(i + 2, 2).value for i in range(len(values))] == values
        assert all(cell.data_type == "s" for row in sheet for cell in row)
        assert sheet["A2"].value == "00001"
        assert sheet["C2"].value == str(money)
        assert all(cell.hyperlink is None for row in sheet for cell in row)
    finally:
        workbook.close()
