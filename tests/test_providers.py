"""Offline contracts: every request uses a fake session, never a live key."""

import asyncio
import json
import traceback
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from app.infra.providers import (
    OneXPanelAdapter,
    Prm4uAdapter,
    ProviderError,
    ProviderRegistry,
    SmmMainAdapter,
    SocProofAdapter,
    build_registry,
)
from app.infra.providers.transport import ENDPOINTS, AccountLimiter, AiohttpTransport

# Independent provider fixtures. Values are synthetic; their wire fields were
# checked against each named source, not captured from an authenticated account.
PROVIDERS = [
    pytest.param(
        OneXPanelAdapter,
        "one_x_panel",
        {
            "service": 11,
            "name": "1x test comments",
            "category": "1x category",
            "type": "Custom Comments",
            "rate": "0.123456789",
            "min": "10",
            "max": "1000",
            "refill": True,
            "cancel": False,
        },
        id="one-x-panel",
    ),
    pytest.param(
        SocProofAdapter,
        "soc_proof",
        {
            "service": "0017",
            "name": "SOC test traffic",
            "category": "SOC category",
            "type": "Web Traffic",
            "rate": "1.234567890",
            "min": "50",
            "max": "5000",
            "refill": False,
            "cancel": True,
        },
        id="soc-proof",
    ),
    pytest.param(
        SmmMainAdapter,
        "smm_main",
        {
            "service": 23,
            "name": "SMM test package",
            "category": "SMM category",
            "type": "Package",
            "rate": "2.345678901",
            "min": "1",
            "max": "1",
            "refill": False,
            "cancel": True,
        },
        id="smm-main",
    ),
    pytest.param(
        Prm4uAdapter,
        "prm4u",
        {
            "service": 31,
            "name": "PRM test groups",
            "category": "PRM category",
            "type": "Groups Invites",
            "rate": "3.456789012",
            "min": "100",
            "max": "10000",
            "refill": True,
            "cancel": True,
        },
        id="prm4u",
    ),
]
FAKE_KEY = "fixture_secret_0a71+not_live"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        await asyncio.sleep(0)


class Response:
    def __init__(
        self, value: Any = None, *, status: int = 200, raw: bytes | None = None, headers=None
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.body = json.dumps(value).encode() if raw is None else raw
        self.content = self

    async def iter_chunked(self, size: int):
        for offset in range(0, len(self.body), size):
            yield self.body[offset : offset + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FailedResponse:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, *args):
        return False


class Session:
    def __init__(self, *responses: Response | Exception, clock: Clock | None = None) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.clock = clock
        self.closed = False

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs, "started_at": self.clock.now if self.clock else 0})
        assert self.responses, "Unexpected extra HTTP call or automatic retry"
        response = self.responses.pop(0)
        return FailedResponse(response) if isinstance(response, Exception) else response

    async def close(self):
        self.closed = True


def adapter_for(adapter_type, key, *responses):
    clock = Clock()
    session = Session(*responses, clock=clock)
    transport = AiohttpTransport(
        ENDPOINTS[key],
        FAKE_KEY,
        session=session,
        limiter=AccountLimiter(monotonic=lambda: clock.now, sleep=clock.sleep),
    )
    return adapter_type(transport=transport), session, clock


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type,key,service", PROVIDERS)
async def test_each_provider_catalog_balance_add_wire_contract(adapter_type, key, service):
    adapter, session, _ = adapter_for(
        adapter_type,
        key,
        Response([service]),
        Response(raw=b'{"balance":123.456789012345678901,"currency":"RUB"}'),
        Response({"order": "00023501"}),
    )
    catalog = await adapter.services()
    assert catalog[0].id == str(service["service"])
    assert catalog[0].type == service["type"]
    assert catalog[0].rate == Decimal(service["rate"])
    assert catalog[0].min == int(service["min"])
    assert catalog[0].refill is service["refill"]
    balance = await adapter.balance()
    assert balance.amount == Decimal("123.456789012345678901")
    assert balance.currency == "RUB"  # Never take USD from a public example.
    params = {"service": service["service"], "comments": "первая\nвторая", "hashtag": "#точно"}
    submission = await adapter.create_order(params)
    assert submission.order_id == "00023501"
    assert params == {
        "service": service["service"],
        "comments": "первая\nвторая",
        "hashtag": "#точно",
    }
    assert [call["data"]["action"] for call in session.calls] == ["services", "balance", "add"]
    assert session.calls[-1]["data"] == {
        **{k: str(v) for k, v in params.items()},
        "key": FAKE_KEY,
        "action": "add",
    }
    for call in session.calls:
        assert call["url"] == ENDPOINTS[key]
        assert call["allow_redirects"] is False and call["ssl"] is True
        assert call["timeout"].total == 30
        assert call["timeout"].connect == 5
        assert call["timeout"].sock_read == 20
    await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type,key,service", PROVIDERS)
async def test_each_provider_single_and_group_status_refill_cancel(adapter_type, key, service):
    adapter, session, _ = adapter_for(
        adapter_type,
        key,
        Response({"status": "New vendor state", "charge": "0.123456789"}),
        Response({"1": {"status": "Partial"}, "2": {"error": "Incorrect order ID"}}),
        Response({"refill": "007"}),
        Response(
            [{"order": 1, "refill": 7}, {"order": 2, "refill": {"error": "Incorrect order ID"}}]
        ),
        Response({"status": "Completed"}),
        Response(
            [
                {"refill": 7, "status": "Completed"},
                {"refill": 8, "status": {"error": "Refill not found"}},
            ]
        ),
        Response([{"order": 1, "cancel": 1}]),
        Response(
            [{"order": 1, "cancel": 1}, {"order": 2, "cancel": {"error": "Incorrect order ID"}}]
        ),
    )
    assert (await adapter.status(["1"]))["1"]["status"] == "New vendor state"
    statuses = await adapter.status(["1", "2"])
    assert statuses["1"]["status"] == "Partial"
    assert statuses["2"]["error_kind"] == "rejected"
    assert (await adapter.refill(["1"]))["1"]["refill"] == "007"
    refills = await adapter.refill(["1", "2"])
    assert refills["1"]["refill"] == 7
    assert refills["2"]["ambiguous"] is False
    assert (await adapter.refill_status(["7"]))["7"]["status"] == "Completed"
    refill_status = await adapter.refill_status(["7", "8"])
    assert refill_status["8"]["error_kind"] == "rejected"
    assert (await adapter.cancel(["1"]))["1"]["cancel"] == 1
    assert (await adapter.cancel(["1", "2"]))["2"]["error_kind"] == "rejected"
    assert [{k: v for k, v in c["data"].items() if k != "key"} for c in session.calls] == [
        {"action": "status", "order": "1"},
        {"action": "status", "orders": "1,2"},
        {"action": "refill", "order": "1"},
        {"action": "refill", "orders": "1,2"},
        {"action": "refill_status", "refill": "7"},
        {"action": "refill_status", "refills": "7,8"},
        {"action": "cancel", "orders": "1"},
        {"action": "cancel", "orders": "1,2"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,id_field,result_field",
    [
        ("status", "order", "status"),
        ("refill", "order", "refill"),
        ("refill_status", "refill", "status"),
        ("cancel", "order", "cancel"),
    ],
)
async def test_chunking_101_ids_and_partial_results(action, id_field, result_field):
    ids = [str(n) for n in range(1, 102)]
    value = "Pending" if result_field == "status" else 1
    first = (
        {identifier: {result_field: value} for identifier in ids[:100]}
        if action == "status"
        else [{id_field: identifier, result_field: value} for identifier in ids[:100]]
    )
    last = [{"order": "101", "cancel": 1}] if action == "cancel" else {result_field: value}
    adapter, session, _ = adapter_for(
        OneXPanelAdapter, "one_x_panel", Response(first), Response(last)
    )
    results = await getattr(adapter, action)(ids)
    assert len(results) == 101
    assert results["101"][result_field] == value
    assert (
        len(
            next(
                v for k, v in session.calls[0]["data"].items() if k not in {"key", "action"}
            ).split(",")
        )
        == 100
    )
    assert len(session.calls) == 2


@pytest.mark.asyncio
async def test_missing_and_unrequested_group_rows_do_not_invent_status():
    adapter, _, _ = adapter_for(
        OneXPanelAdapter,
        "one_x_panel",
        Response({"1": {"status": "Pending"}, "999": {"status": "Completed"}}),
    )
    rows = await adapter.status(["1", "2"])
    assert set(rows) == {"1", "2"}
    assert "status" not in rows["2"]
    assert rows["2"]["error_kind"] == "unknown"


@pytest.mark.asyncio
async def test_uncertain_group_write_preserves_success_and_stops_unsent_chunks():
    ids = [str(n) for n in range(101)]
    first = [{"order": n, "refill": n + 100} for n in range(99)]  # ID 99 absent.
    adapter, session, _ = adapter_for(OneXPanelAdapter, "one_x_panel", Response(first))
    rows = await adapter.refill(ids)
    assert rows["0"]["refill"] == 100
    assert rows["99"]["ambiguous"] is True
    assert rows["100"]["error_kind"] == "not_sent"
    assert rows["100"]["ambiguous"] is False
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_timeout_keeps_completed_chunks_and_unknown_effect_separate():
    ids = [str(n) for n in range(201)]
    adapter, session, _ = adapter_for(
        OneXPanelAdapter,
        "one_x_panel",
        Response([{"order": n, "cancel": 1} for n in range(100)]),
        TimeoutError(FAKE_KEY),
    )
    rows = await adapter.cancel(ids)
    assert rows["0"]["cancel"] == 1
    assert rows["100"]["ambiguous"] is True
    assert rows["100"]["error_kind"] == "transport"
    assert "status" not in rows["100"]
    assert rows["200"]["error_kind"] == "not_sent"
    assert len(session.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(FAKE_KEY), aiohttp.ClientConnectionError(FAKE_KEY)])
async def test_write_transport_error_is_ambiguous_never_retried_and_safe(error):
    adapter, session, _ = adapter_for(OneXPanelAdapter, "one_x_panel", error)
    with pytest.raises(ProviderError) as caught:
        await adapter.add({"service": "1", "link": "https://example.test/", "quantity": 10})
    assert caught.value.kind == "transport" and caught.value.ambiguous is True
    assert FAKE_KEY not in "".join(traceback.format_exception(caught.value))
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,kind,ambiguous",
    [
        ("Invalid API key", "auth", False),
        ("Not enough funds", "balance", False),
        ("Quantity below minimum", "rejected", False),
        ("Internal error", "unknown", True),
    ],
)
async def test_api_error_classification(message, kind, ambiguous):
    adapter, session, _ = adapter_for(Prm4uAdapter, "prm4u", Response({"error": message}))
    with pytest.raises(ProviderError) as caught:
        await adapter.add({"service": "1"})
    assert (caught.value.kind, caught.value.ambiguous) == (kind, ambiguous)
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        Response(raw=b"<html>bad gateway</html>"),
        Response(raw=b'{"order":NaN}'),
        Response({"unknown": "field"}),
        Response({"order": "1"}, status=503),
        Response(status=302, headers={"Location": "https://attacker.invalid/"}),
    ],
)
async def test_invalid_or_unsuccessful_write_response_remains_unknown(response):
    adapter, session, _ = adapter_for(OneXPanelAdapter, "one_x_panel", response)
    with pytest.raises(ProviderError) as caught:
        await adapter.add({"service": "1"})
    assert caught.value.ambiguous is True
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_account_limiter_shared_by_reads_and_writes_and_retry_after():
    clock = Clock()
    session = Session(
        Response({"balance": "1", "currency": "USD"}),
        Response({"order": "1"}),
        Response(status=429, headers={"Retry-After": "7"}),
        Response({"balance": "2", "currency": "USD"}),
        clock=clock,
    )
    adapter = OneXPanelAdapter(
        transport=AiohttpTransport(
            ENDPOINTS["one_x_panel"],
            FAKE_KEY,
            session=session,
            limiter=AccountLimiter(monotonic=lambda: clock.now, sleep=clock.sleep),
        )
    )
    await adapter.balance()
    await adapter.add({"service": "1"})
    failed = await adapter.status(["1"])
    assert failed["1"]["retry_after"] == 7
    assert failed["1"]["ambiguous"] is False
    await adapter.balance()
    assert [c["started_at"] for c in session.calls] == [0, 1, 2, 9]
    assert clock.sleeps == [1, 1, 7]


@pytest.mark.asyncio
async def test_429_mutation_is_not_assumed_rejected_or_retried():
    adapter, session, _ = adapter_for(Prm4uAdapter, "prm4u", Response(status=429))
    with pytest.raises(ProviderError) as caught:
        await adapter.add({"service": "1"})
    assert caught.value.ambiguous is True
    assert caught.value.retry_after == 5
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_redacted_decimal_raw_unknown_type_and_boolean_strings():
    raw = (
        b'[{"service":1,"name":"fixture_secret_0a71+not_live",'
        b'"type":"Future Type", "rate":0.123456789012345678901,"min":"bad",'
        b'"refill":"false","cancel":"1","extra":{"key":"do-not-store",'
        b'"echo":"fixture_secret_0a71%2Bnot_live"}}]'
    )
    adapter, _, _ = adapter_for(OneXPanelAdapter, "one_x_panel", Response(raw=raw))
    service = (await adapter.services())[0]
    assert service.type == "Future Type"
    assert service.rate == Decimal("0.123456789012345678901")
    assert service.min is None and service.max is None
    assert service.refill is False and service.cancel is True
    encoded = json.dumps(service.raw)
    assert FAKE_KEY not in encoded and "do-not-store" not in encoded
    assert "%2Bnot_live" not in encoded
    assert service.raw["rate"] == "0.123456789012345678901"
    assert service.name == "[REDACTED]"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"balance": "3"}, {"balance": "NaN", "currency": "USD"}])
async def test_balance_needs_exact_amount_and_account_currency(payload):
    adapter, _, _ = adapter_for(OneXPanelAdapter, "one_x_panel", Response(payload))
    with pytest.raises(ProviderError):
        await adapter.balance()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://1xpanel.com/api/v2",
        "https://1xpanel.com.evil.invalid/api/v2",
        "https://user@1xpanel.com/api/v2",
        "https://1xpanel.com:444/api/v2",
        "https://1xpanel.com/api/v2?key=x",
        "https://127.0.0.1/api/v2",
    ],
)
def test_fixed_https_endpoint_allowlist(endpoint):
    with pytest.raises(ValueError):
        AiohttpTransport(endpoint, FAKE_KEY)


@pytest.mark.asyncio
async def test_reserved_parameters_invalid_identifiers_and_float_rejected_before_io():
    adapter, session, _ = adapter_for(OneXPanelAdapter, "one_x_panel")
    for params in (
        {"service": "1", "key": "bad"},
        {"action": "balance"},
        {"service": 1, "quantity": 0.1},
    ):
        with pytest.raises(ProviderError):
            await adapter.add(params)
    with pytest.raises(ProviderError):
        await adapter.status(["1,2"])
    assert await adapter.status([]) == {}
    assert session.calls == []


@pytest.mark.asyncio
async def test_registry_four_adapters_unconfigured_keys_and_unconfirmed_history():
    registry = build_registry(
        SimpleNamespace(provider_keys={}, provider_rps=1, provider_timeout=30)
    )
    assert set(registry.keys()) == set(ENDPOINTS)
    for key in registry.keys():
        adapter = registry.get(key)
        assert adapter.capabilities["add"].state == "documented"
        assert adapter.capabilities["history"].state == "unconfirmed"
        with pytest.raises(ProviderError, match="unconfirmed"):
            await adapter.history()
        with pytest.raises(ProviderError) as caught:
            await adapter.balance()
        assert caught.value.kind == "auth"
    await registry.close()


@pytest.mark.asyncio
async def test_registry_closes_all_even_if_one_close_fails():
    class Closing:
        def __init__(self, fail=False):
            self.closed = False
            self.fail = fail

        async def close(self):
            self.closed = True
            if self.fail:
                raise OSError(FAKE_KEY)

    first, second = Closing(True), Closing()
    registry = ProviderRegistry({"one_x_panel": first, "prm4u": second})
    with pytest.raises(ProviderError) as caught:
        await registry.close()
    assert first.closed and second.closed
    assert FAKE_KEY not in str(caught.value)


@pytest.mark.asyncio
async def test_owned_session_is_created_safely_and_closed(monkeypatch):
    session = Session(Response({"balance": "1", "currency": "USD"}))
    creation = {}

    def create(**kwargs):
        creation.update(kwargs)
        return session

    monkeypatch.setattr(aiohttp, "ClientSession", create)
    transport = AiohttpTransport(ENDPOINTS["one_x_panel"], FAKE_KEY)
    await transport.request("balance", {}, mutation=False)
    await transport.close()
    assert creation["trust_env"] is False
    assert creation["raise_for_status"] is False
    assert session.closed


@pytest.mark.asyncio
async def test_oversize_response_is_bounded_and_write_ambiguous():
    session = Session(Response({"order": "123456789"}))
    transport = AiohttpTransport(
        ENDPOINTS["one_x_panel"], FAKE_KEY, session=session, max_response_bytes=4
    )
    with pytest.raises(ProviderError) as caught:
        await transport.request("add", {"service": "1"}, mutation=True)
    assert caught.value.ambiguous is True


@pytest.mark.asyncio
async def test_cancellation_is_propagated_without_automatic_resubmission():
    class CancelledResponse(Response):
        async def __aenter__(self):
            raise asyncio.CancelledError

    adapter, session, _ = adapter_for(OneXPanelAdapter, "one_x_panel", CancelledResponse())
    with pytest.raises(asyncio.CancelledError):
        await adapter.add({"service": "1"})
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type,key,service", PROVIDERS)
async def test_storage_boundaries_preserve_exact_values_and_unbounded_catalog_text(
    adapter_type, key, service
):
    identifier, status, currency = "я" * 100, "С" * 64, "В" * 12
    catalog_row = {
        **service,
        "service": identifier,
        "type": "Т" * 150,
        "name": "Название " * 1000,
        "category": "Категория " * 1000,
    }
    adapter, _, _ = adapter_for(
        adapter_type,
        key,
        Response([catalog_row]),
        Response({"balance": "1", "currency": currency}),
        Response({"order": identifier}),
        Response({"status": status}),
    )
    observed = (await adapter.services())[0]
    assert (observed.id, observed.type, observed.name, observed.category) == (
        identifier,
        catalog_row["type"],
        catalog_row["name"],
        catalog_row["category"],
    )
    assert (await adapter.balance()).currency == currency
    assert (await adapter.add({"service": identifier})).order_id == identifier
    assert (await adapter.status([identifier]))[identifier] == {"status": status}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("service", "1" * 101),
        ("type", "T" * 151),
        ("name", "name\0suffix"),
        ("category", "category\ud800"),
        ("evidence", {"nested": {"bad\0key": "value"}}),
    ],
)
async def test_malformed_catalog_response_fails_before_returning_any_dto(field, value):
    valid = {"service": "1", "name": "Valid", "type": "Default"}
    adapter, session, _ = adapter_for(
        OneXPanelAdapter,
        "one_x_panel",
        Response([valid, {**valid, "service": "2", field: value}]),
    )
    with pytest.raises(ProviderError) as caught:
        await adapter.services()
    assert (caught.value.kind, caught.value.ambiguous) == ("unknown", False)
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["C" * 13, "USD\0", "US\udfff"])
async def test_malformed_balance_currency_is_an_account_read_error(currency):
    adapter, session, _ = adapter_for(
        OneXPanelAdapter,
        "one_x_panel",
        Response({"balance": "1", "currency": currency}),
    )
    with pytest.raises(ProviderError) as caught:
        await adapter.balance()
    assert (caught.value.kind, caught.value.ambiguous) == ("unknown", False)
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"order": "1" * 101},
        {"order": "1\ud800"},
        {"order": "1", "evidence": ["bad\0value"]},
    ],
)
async def test_malformed_submission_keeps_outcome_ambiguous_without_retry_or_truncation(payload):
    adapter, session, _ = adapter_for(OneXPanelAdapter, "one_x_panel", Response(payload))
    with pytest.raises(ProviderError) as caught:
        await adapter.add({"service": "1"})
    assert (caught.value.kind, caught.value.ambiguous) == ("unknown", True)
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed",
    [
        {"status": "S" * 65},
        {"status": "Pending\0"},
        {"status": "Pending\ud800"},
        {"status": "Pending", "evidence": {"bad": "\0"}},
    ],
)
async def test_malformed_order_status_is_only_a_per_id_read_error(malformed):
    adapter, session, _ = adapter_for(
        OneXPanelAdapter,
        "one_x_panel",
        Response({"1": malformed, "2": {"status": "Pending"}}),
    )
    rows = await adapter.status(["1", "2"])
    assert rows["1"]["error_kind"] == "unknown" and rows["1"]["ambiguous"] is False
    assert rows["2"] == {"status": "Pending"}
    # Even rejected evidence may be audited as JSONB by the caller.
    json.dumps(rows, ensure_ascii=False).encode("utf-8")
    assert "\\u0000" not in json.dumps(rows)
    if len(malformed["status"]) == 65:
        assert rows["1"]["status"] == malformed["status"]
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_refill_jsonb_values_keep_their_existing_identifier_and_status_limits():
    identifier, status = "r" * 128, "Future refill state " * 100
    adapter, session, _ = adapter_for(
        OneXPanelAdapter,
        "one_x_panel",
        Response({"refill": identifier}),
        Response({"status": status}),
        Response([{"refill": identifier, "status": status}, {"refill": "2", "status": "Pending"}]),
    )
    assert (await adapter.refill(["1"]))["1"]["refill"] == identifier
    assert (await adapter.refill_status([identifier]))[identifier] == {"status": status}
    assert (await adapter.refill_status([identifier, "2"]))[identifier]["status"] == status
    assert session.calls[1]["data"]["refill"] == identifier


@pytest.mark.asyncio
async def test_redaction_cannot_expand_persisted_text_past_storage_boundaries():
    clock = Clock()
    session = Session(
        Response([{"service": "1", "type": "x" * 16}]),
        Response({"balance": "1", "currency": "xxx"}),
        Response({"status": "x" * 7}),
    )
    adapter = OneXPanelAdapter(
        transport=AiohttpTransport(
            ENDPOINTS["one_x_panel"],
            "x",
            session=session,
            limiter=AccountLimiter(monotonic=lambda: clock.now, sleep=clock.sleep),
        )
    )
    for read in (adapter.services, adapter.balance):
        with pytest.raises(ProviderError) as caught:
            await read()
        assert caught.value.ambiguous is False
    assert (await adapter.status(["1"]))["1"]["error_kind"] == "unknown"
    assert len(session.calls) == 3
