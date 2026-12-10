"""History scope and batched context are shared by rendering and refresh."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from app.application.history import (
    batch_summaries,
    batches_query,
    load_order_context,
    orders_query,
)
from app.domain.order_presentation import batch_status
from app.infra.db.models import (
    Batch,
    BatchItem,
    FinancialEntry,
    Order,
    OrderObservation,
    ProviderAccount,
    User,
)

NOW = datetime(2026, 12, 9, 15, tzinfo=UTC)


async def people(session):
    admin = User(telegram_id=101, role="ADMIN")
    employee = User(telegram_id=102, role="EMPLOYEE")
    other = User(telegram_id=103, role="EMPLOYEE")
    first = ProviderAccount(provider="one_x_panel", display_name="Первая")
    second = ProviderAccount(provider="soc_proof", display_name="Вторая")
    session.add_all([admin, employee, other, first, second])
    await session.flush()
    return admin, employee, other, first, second


async def order(session, owner, account, **values):
    item = Order(
        owner_id=owner.id if owner else None,
        account_id=account.id,
        currency="USD",
        created_at=NOW,
        **values,
    )
    session.add(item)
    await session.flush()
    return item


async def batch(session, owner, account, **values):
    item = Batch(owner_id=owner.id, account_id=account.id, created_at=NOW, **values)
    session.add(item)
    await session.flush()
    return item


async def identities(session, query):
    return {record.id for record in await session.scalars(query)}


@pytest.mark.parametrize("all_filter", [None, False, True, "true", 1])
@pytest.mark.parametrize("role", ["ADMIN", "EMPLOYEE"])
async def test_history_all_scope_requires_explicit_boolean_and_administrator(
    pg_session, all_filter, role
):
    admin, employee, other, account, _ = await people(pg_session)
    actor = admin if role == "ADMIN" else employee
    users = [admin, employee, other]
    standalone = [await order(pg_session, person, account) for person in users]
    packages = [await batch(pg_session, person, account) for person in users]
    children = [
        await order(pg_session, person, account, batch_id=package.id)
        for person, package in zip(users, packages, strict=True)
    ]
    external = await order(pg_session, None, account, origin="EXTERNAL")
    filters = {"all": all_filter, "user": other.id}
    all_allowed = all_filter is True and role == "ADMIN"
    expected_owner = other.id if all_allowed else actor.id
    assert await identities(pg_session, orders_query(actor, filters)) == {
        item.id for item in standalone if item.owner_id == expected_owner
    }
    assert await identities(pg_session, batches_query(actor, filters)) == {
        item.id for item in packages if item.owner_id == expected_owner
    }
    assert await identities(pg_session, orders_query(actor, filters, include_batch=True)) == {
        item.id for item in standalone + children if item.owner_id == expected_owner
    }
    if all_allowed:
        assert await identities(pg_session, orders_query(actor, {"all": True})) == {
            item.id for item in standalone + [external]
        }


async def test_order_filters_are_combined_and_keep_existing_accepted_semantics(
    pg_session, monkeypatch
):
    monkeypatch.setattr("app.application.history.utcnow", lambda: NOW)
    _, employee, other, first, second = await people(pg_session)
    accepted = await order(pg_session, employee, first, state="ACCEPTED", external_id="accepted")
    awaiting = await order(
        pg_session, employee, first, state="ACCEPTED_AWAITING_CHARGE", external_id="awaiting"
    )
    await order(pg_session, employee, first, state="ACCEPTED")
    external = await order(pg_session, employee, first, origin="EXTERNAL", state="UNKNOWN")
    await order(pg_session, other, first, state="UNKNOWN")
    await order(pg_session, employee, second, state="UNKNOWN")
    old = await order(pg_session, employee, first, state="UNKNOWN")
    old.created_at = NOW - timedelta(days=31)
    await pg_session.flush()
    assert await identities(
        pg_session, orders_query(employee, {"panel": first.id, "state": "ACCEPTED"})
    ) == {accepted.id, awaiting.id}
    assert await identities(
        pg_session,
        orders_query(employee, {"panel": first.id, "state": "UNKNOWN", "origin": "EXTERNAL"}),
    ) == {external.id}
    assert await identities(
        pg_session, orders_query(employee, {"panel": first.id, "state": "UNKNOWN", "days": "30"})
    ) == {external.id}
    assert await identities(
        pg_session, orders_query(employee, {"panel": first.id, "state": "UNKNOWN", "days": 0})
    ) == {external.id, old.id}
    assert await identities(
        pg_session,
        orders_query(employee, {"panel": first.id, "state": "UNKNOWN", "origin": "BOT"}),
    ) == {old.id}


async def test_batch_filters_use_matching_children_and_do_not_duplicate_packages(
    pg_session, monkeypatch
):
    monkeypatch.setattr("app.application.history.utcnow", lambda: NOW)
    admin, employee, other, first, second = await people(pg_session)
    matching = await batch(pg_session, employee, first, state="COMPLETED")
    for index in range(2):
        await order(
            pg_session,
            employee,
            first,
            batch_id=matching.id,
            state="ACCEPTED_AWAITING_CHARGE",
            external_id=f"match-{index}",
        )
    opposite_children = await batch(pg_session, employee, first, state="ACCEPTED")
    await order(
        pg_session, employee, first, batch_id=opposite_children.id, state="UNKNOWN", origin="BOT"
    )
    await order(
        pg_session,
        employee,
        first,
        batch_id=opposite_children.id,
        state="ACCEPTED",
        external_id="external-child",
        origin="EXTERNAL",
    )
    missing_id = await batch(pg_session, employee, first)
    await order(pg_session, employee, first, batch_id=missing_id.id, state="ACCEPTED")
    empty = await batch(pg_session, employee, first)
    old = await batch(pg_session, employee, first)
    old.created_at = NOW - timedelta(days=31)
    await batch(pg_session, other, first)
    await batch(pg_session, employee, second)
    await pg_session.flush()
    assert await identities(
        pg_session,
        batches_query(employee, {"panel": first.id, "state": "ACCEPTED", "origin": "BOT"}),
    ) == {matching.id}
    assert await identities(
        pg_session, batches_query(employee, {"panel": first.id, "days": 30})
    ) == {matching.id, opposite_children.id, missing_id.id, empty.id}
    assert await identities(
        pg_session, batches_query(employee, {"panel": first.id, "days": 0})
    ) == {matching.id, opposite_children.id, missing_id.id, empty.id, old.id}
    assert await identities(
        pg_session, batches_query(admin, {"all": True, "user": employee.id, "origin": "EXTERNAL"})
    ) == {opposite_children.id}


async def test_context_uses_latest_valid_observation_stable_tie_break_and_only_refunds(pg_session):
    _, employee, _, first, second = await people(pg_session)
    one = await order(pg_session, employee, first, state="ACCEPTED")
    two = await order(pg_session, employee, second, state="ACCEPTED")
    untouched = await order(pg_session, employee, first)
    observations = [
        (one, "older", NOW - timedelta(seconds=1), {"status": "Pending", "remains": "100"}),
        (one, "a", NOW, {"status": "Partial", "remains": "40"}),
        (one, "z", NOW, {"status": "Completed", "remains": "0"}),
        (one, "error", NOW + timedelta(seconds=1), {"error": "status timeout"}),
        (two, "two", NOW, {"status": "Processing", "remains": "15"}),
    ]
    for index, (item, identity, created, data) in enumerate(observations):
        pg_session.add(
            OrderObservation(
                id=identity,
                order_id=item.id,
                evidence_hash=f"evidence-{index}",
                created_at=created,
                data=data,
            )
        )
    for index, (item, kind, amount) in enumerate(
        [
            (one, "REFUND", "1.25"),
            (one, "REFUND", "2.5"),
            (one, "CHARGE", "10"),
            (two, "REFUND", "0.01"),
        ]
    ):
        pg_session.add(
            FinancialEntry(
                order_id=item.id,
                kind=kind,
                amount=Decimal(amount),
                currency="USD",
                allocation_state="NOT_APPLICABLE",
                dedup_key=f"history-entry-{index}",
            )
        )
    await pg_session.flush()
    statements = []

    def capture(*args):
        statements.append(args[2])

    engine = pg_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        contexts = await load_order_context(pg_session, iter([one, two, untouched]))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(statements) == 3
    assert contexts[one.id] == {
        "account": first,
        "observation": {"status": "Completed", "remains": "0"},
        "refunded": Decimal("3.75"),
    }
    assert contexts[two.id]["account"] is second
    assert contexts[two.id]["observation"] == {"status": "Processing", "remains": "15"}
    assert contexts[two.id]["refunded"] == Decimal("0.01")
    assert contexts[untouched.id] == {"account": first, "observation": None, "refunded": Decimal(0)}
    assert not pg_session.dirty and not pg_session.new


async def test_context_missing_account_and_no_successful_observation_are_explicit(pg_session):
    _, employee, _, account, _ = await people(pg_session)
    saved = await order(pg_session, employee, account)
    pg_session.add(
        OrderObservation(order_id=saved.id, evidence_hash="failed", data={"error": "unavailable"})
    )
    await pg_session.flush()
    detached = Order(id=saved.id, account_id="not-present")
    assert await load_order_context(pg_session, [detached]) == {
        saved.id: {"account": None, "observation": None, "refunded": Decimal(0)}
    }


async def test_batch_summary_keeps_invalid_and_unsent_items_with_full_package_counts(pg_session):
    _, employee, _, account, _ = await people(pg_session)
    package = await batch(pg_session, employee, account)
    empty = await batch(pg_session, employee, account)
    excluded = await batch(pg_session, employee, account)
    completed = await order(
        pg_session,
        employee,
        account,
        batch_id=package.id,
        state="ACCEPTED",
        fulfillment="Completed",
    )
    partial = await order(
        pg_session, employee, account, batch_id=package.id, state="UNKNOWN", fulfillment="Partial"
    )
    entries = [
        BatchItem(
            batch_id=package.id, item_no=1, source_ref="1", order_id=completed.id, state="SENT"
        ),
        BatchItem(
            batch_id=package.id, item_no=2, source_ref="2", error="Unknown service", state="INVALID"
        ),
        BatchItem(batch_id=package.id, item_no=3, source_ref="3", state="STOPPED"),
        BatchItem(
            batch_id=package.id, item_no=4, source_ref="4", order_id=partial.id, state="SENT"
        ),
        BatchItem(batch_id=excluded.id, item_no=1, source_ref="1", state="NEVER_SENT"),
    ]
    pg_session.add_all(entries)
    await pg_session.flush()
    statements = []

    def capture(*args):
        statements.append(args[2])

    engine = pg_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        summaries = await batch_summaries(pg_session, iter([package.id, empty.id]))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(statements) == 1
    assert set(summaries) == {package.id, empty.id}
    assert summaries[empty.id] == {"rows": [], "count": 0}
    assert summaries[package.id] == {
        "count": 4,
        "rows": [
            {"state": "ACCEPTED", "fulfillment": "Completed", "error": None},
            {"state": "INVALID", "fulfillment": None, "error": "Unknown service"},
            {"state": "STOPPED", "fulfillment": None, "error": None},
            {"state": "UNKNOWN", "fulfillment": "Partial", "error": None},
        ],
    }
    assert not pg_session.dirty and not pg_session.new


async def test_empty_context_requests_perform_no_queries():
    session = AsyncMock()
    assert await load_order_context(session, iter([])) == {}
    assert await batch_summaries(session, iter([])) == {}
    session.execute.assert_not_called()
    session.scalars.assert_not_called()


@pytest.mark.parametrize(
    "state,fulfillment,label",
    [("UNKNOWN", None, "Результат уточняется"), ("ACCEPTED", "Completed", "Выполнены")],
)
async def test_batch_summary_keeps_real_order_state_despite_runtime_item_error(
    pg_session, state, fulfillment, label
):
    """An add/status failure is not proof of exclusion before dispatch."""
    _, employee, _, account, _ = await people(pg_session)
    package = await batch(pg_session, employee, account, state="COMPLETED")
    existing_order = await order(
        pg_session, employee, account, batch_id=package.id, state=state, fulfillment=fulfillment
    )
    item = BatchItem(
        batch_id=package.id,
        order_id=existing_order.id,
        item_no=1,
        source_ref="1",
        state="UNKNOWN",
        error="Provider response timed out",
    )
    pg_session.add(item)
    await pg_session.flush()
    summaries = await batch_summaries(pg_session, [package.id])
    rows = summaries[package.id]["rows"]
    assert rows == [{"state": state, "fulfillment": fulfillment, "error": None}]
    status = batch_status(rows, state=package.state)
    assert label in status and "исключено" not in status
    assert item.error == "Provider response timed out"
    assert not pg_session.dirty and not pg_session.new
