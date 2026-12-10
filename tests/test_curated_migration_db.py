"""Real legacy-to-head migrations, immutable history, and atomic downgrade guard."""

import os
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.catalog_publication import CatalogPublication
from app.application.errors import AppError
from app.application.finance import Finance
from app.application.operations import support_bundle
from app.application.orders import OrderService
from app.cli import inspect_database
from app.infra.db.models import (
    Approval,
    Attempt,
    BudgetPeriod,
    CatalogService,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    Reservation,
    User,
)
from app.infra.db.schema_head import expected_revision
from tests.curated_migration_testkit import (
    HOLD_REASON,
    NOW,
    ROOT,
    MigrationDatabase,
    keyed,
    reflected_tables,
    row,
    seed_legacy,
)


@pytest_asyncio.fixture
async def migration_database():
    """Never migrate TEST_DATABASE_URL itself: create/drop only our minted DB."""
    source_url = os.getenv("TEST_DATABASE_URL")
    if not source_url:
        pytest.skip("TEST_DATABASE_URL required for real Alembic PostgreSQL tests")
    database_name = "curated_migration_" + uuid4().hex
    admin = create_async_engine(source_url, isolation_level="AUTOCOMMIT")
    url = make_url(source_url).set(database=database_name).render_as_string(hide_password=False)
    engine = create_async_engine(url)
    created = False
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{database_name}"'))
            created = True
        yield MigrationDatabase(url, engine)
    finally:
        await engine.dispose()
        if created:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
        await admin.dispose()


def without(data: dict, *fields: str) -> dict:
    return {key: value for key, value in data.items() if key not in fields}


async def test_real_empty_upgrade_defaults_constraints_and_repeat(migration_database):
    database = migration_database
    await database.alembic("upgrade", "0001")
    initial = await database.snapshot()
    assert initial["alembic_version"] == [{"version_num": "0001"}]
    assert all(not rows for name, rows in initial.items() if name != "alembic_version")

    await database.alembic("upgrade", "head")
    pristine = await database.snapshot()
    assert pristine["alembic_version"] == [{"version_num": expected_revision()}]
    assert all(not rows for name, rows in pristine.items() if name != "alembic_version")
    await database.alembic("upgrade", "head")
    assert await database.snapshot() == pristine
    await database.alembic("check")

    # Defaults are exercised by old-shape INSERTs which omit every new column.
    ids = await seed_legacy(database)
    state = await database.snapshot()
    assert {user["catalog_mode"] for user in state["users"]} == {"CURATED"}
    service = keyed(state["catalog_services"])[ids["service"]]
    assert service["published"] is False and service["publication_revision"] == 1
    for sql in (
        "UPDATE users SET catalog_mode='UNKNOWN'",
        "UPDATE catalog_services SET publication_revision=0",
    ):
        async with database.engine.begin() as connection:
            with pytest.raises(IntegrityError, match="CheckViolation|check constraint"):
                async with connection.begin_nested():
                    await connection.execute(text(sql))


async def test_seeded_0001_preserves_identity_money_audit_text_and_holds(migration_database):
    database = migration_database
    await database.alembic("upgrade", "0001")
    ids = await seed_legacy(database)
    before = await database.snapshot()
    assert "published" not in before["catalog_services"][0]
    assert "catalog_mode" not in before["users"][0]
    await database.alembic("upgrade", "head")
    after = await database.snapshot()
    assert after["alembic_version"] == [{"version_num": expected_revision()}]
    changed = {
        "alembic_version",
        "users",
        "catalog_services",
        "orders",
        "provider_operations",
        "batches",
        "audit_events",
        "order_events",
        "approval_requests",
    }
    for table in set(before) - changed:
        assert after[table] == before[table], table
    for table, new_columns in (
        ("users", ("catalog_mode",)),
        ("catalog_services", ("published", "publication_revision")),
    ):
        assert [without(value, *new_columns) for value in after[table]] == before[table]
    assert {user["catalog_mode"] for user in after["users"]} == {"CURATED"}
    assert all(
        not value["published"] and value["publication_revision"] == 1
        for value in after["catalog_services"]
    )

    orders_before, orders_after = keyed(before["orders"]), keyed(after["orders"])
    ops_before, ops_after = (
        keyed(before["provider_operations"]),
        keyed(after["provider_operations"]),
    )
    assert orders_before.keys() == orders_after.keys()
    assert ops_before.keys() == ops_after.keys()
    held = {
        "ready",
        "approval",
        "confirmation",
        "needs_confirmation",
        "unknown_pause_remainder",
        "admin_ready",
    }
    untouched = {
        "sending",
        "unknown",
        "accepted",
        "awaiting_charge",
        "terminal",
        "attempt_evidence",
        "external_evidence",
        "scoped_control",
        "cancel_control",
        "sibling_attempt",
        "item_evidence",
    }
    for name in held:
        order_id, operation_id = ids[name]["order"], ids[name]["operation"]
        old_order, new_order = orders_before[order_id], orders_after[order_id]
        old_op, new_op = ops_before[operation_id], ops_after[operation_id]
        assert new_order["state"] == "AWAITING_CONFIRMATION", name
        assert new_op["state"] == "NEEDS_CONFIRMATION", name
        assert new_op["result"]["catalog_hold_reason"] == HOLD_REASON, name
        assert without(new_order, "state", "version", "snapshot") == without(
            old_order, "state", "version", "snapshot"
        )
        assert without(new_op, "state", "version", "result") == without(
            old_op, "state", "version", "result"
        )
        assert all(
            new_order["snapshot"][key] == value for key, value in old_order["snapshot"].items()
        )
        assert "catalog_scope" not in new_order["snapshot"]
        assert "catalog_scope" not in new_op["consent"]
        assert all(new_op["result"][key] == value for key, value in old_op["result"].items())
    for name in untouched:
        assert orders_after[ids[name]["order"]] == orders_before[ids[name]["order"]], name
        assert ops_after[ids[name]["operation"]] == ops_before[ids[name]["operation"]], name
    held_op_ids = {ids[name]["operation"] for name in held | {"draft"}}
    assert all(
        value == ops_after[operation_id]
        for operation_id, value in ops_before.items()
        if operation_id not in held_op_ids
    )
    draft = orders_after[ids["draft"]["order"]]
    assert draft["state"] == "DRAFT"
    assert draft["snapshot"]["catalog_hold_reason"] == HOLD_REASON
    assert "catalog_scope" not in draft["snapshot"]
    old_draft_op = ops_before[ids["draft"]["operation"]]
    new_draft_op = ops_after[ids["draft"]["operation"]]
    assert without(new_draft_op, "result") == without(old_draft_op, "result")
    assert new_draft_op["result"] == dict(old_draft_op["result"], catalog_hold_reason=HOLD_REASON)
    assert after["approval_requests"] == [dict(before["approval_requests"][0], status="SUPERSEDED")]
    old_batch, new_batch = (
        keyed(before["batches"])[ids["batch"]],
        keyed(after["batches"])[ids["batch"]],
    )
    assert (new_batch["state"], new_batch["pause_reason"]) == ("PAUSED", HOLD_REASON)
    assert without(new_batch, "state", "pause_reason", "version") == without(
        old_batch, "state", "pause_reason", "version"
    )
    assert (
        keyed(after["batches"])[ids["unknown_batch"]]
        == keyed(before["batches"])[ids["unknown_batch"]]
    )

    # Equality above covers exact decimals, ownership, period, reserve state,
    # original_id/dedup keys, Attempt fencing, item_no and historical metadata.
    assert {reservation["currency"] for reservation in after["budget_reservations"]} == {
        "RUB",
        "USD",
    }
    assert len(after["financial_entries"]) == 2  # no invented release/refund/charge
    old_audit, new_audit = keyed(before["audit_events"]), keyed(after["audit_events"])
    old_events, new_events = keyed(before["order_events"]), keyed(after["order_events"])
    assert all(new_audit[key] == value for key, value in old_audit.items())
    assert all(new_events[key] == value for key, value in old_events.items())
    manifest = [
        value for value in after["audit_events"] if value["action"] == "CATALOG_LEGACY_CLASSIFIED"
    ]
    assert {value["entity_id"] for value in manifest} == {
        value["id"]
        for value in before["provider_operations"]
        if value["action"] in {"add", "draft"} and "catalog_scope" not in value["consent"]
    }
    held_manifest = {
        value["entity_id"]: value
        for value in manifest
        if value["entity_id"] in {ids[name]["operation"] for name in held | {"draft"}}
    }
    assert all(value["details"]["reason"] == HOLD_REASON for value in held_manifest.values())
    reservations = keyed(before["budget_reservations"])
    for event in manifest:
        details = event["details"]
        order_id, operation_id = details["order_id"], details["operation_id"]
        assert details["old_order_state"] == orders_before[order_id]["state"]
        assert details["new_order_state"] == orders_after[order_id]["state"]
        assert details["old_operation_state"] == ops_before[operation_id]["state"]
        assert details["new_operation_state"] == ops_after[operation_id]["state"]
        assert details["account_id"] == ids["account"]
        assert details["catalog_policy_version"] == 1
        order_operation_ids = {
            value["id"] for value in ops_before.values() if value["order_id"] == order_id
        }
        assert details["attempt_count"] == sum(
            value["operation_id"] == operation_id for value in before["operation_attempts"]
        )
        assert details["order_attempt_count"] == sum(
            value["operation_id"] in order_operation_ids for value in before["operation_attempts"]
        )
        assert details["external_id_present"] is (
            orders_before[order_id]["external_id"] is not None
        )
        assert {reserve["id"] for reserve in details["reservations"]} == {
            reserve["id"]
            for reserve in reservations.values()
            if reserve["operation_id"] == operation_id
        }
        for reserve in details["reservations"]:
            original = reservations[reserve["id"]]
            assert reserve == {
                key: str(original[key]) if key == "amount" else original[key]
                for key in (
                    "id",
                    "state",
                    "amount",
                    "currency",
                    "period_id",
                    "authorization_month",
                    "policy",
                )
            }
    assert all(value["correlation_id"] for value in manifest)
    summaries = [
        value for value in after["audit_events"] if value["action"] == "CATALOG_MIGRATION_SUMMARY"
    ]
    assert len(summaries) == 1
    summary = summaries[0]["details"]
    assert summary["counts"]["HOLD"] == len(held)
    assert summary["counts"]["DRAFT_SCOPE_REQUIRED"] == 1
    assert summary["before"]["reservations"] == summary["after"]["reservations"]
    assert summary["before"]["financial_entries"] == summary["after"]["financial_entries"]
    assert "https://example.test/legacy/" not in repr(summary)
    assert "_tg_smm_local" not in repr(summary)
    assert "legacy_evidence" not in repr(summary)

    await database.alembic("upgrade", "head")
    assert await database.snapshot() == after
    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    classify = script.get_revision("0002").module.classify_legacy
    async with database.engine.begin() as connection:
        await connection.run_sync(classify)
    assert await database.snapshot() == after


@pytest.mark.parametrize("needs_approval", [False, True])
async def test_actual_migrated_legacy_hold_repreview_rollback_and_fresh_reconsent(
    migration_database, settings, monkeypatch, needs_approval
):
    """Use the real migrated unscoped intent, not a new publication-hold proxy."""
    database = migration_database
    await database.alembic("upgrade", "0001")
    ids = await seed_legacy(database)
    order_id, old_operation_id = ids["confirmation"]["order"], ids["confirmation"]["operation"]
    async with database.engine.begin() as connection:
        tables = await reflected_tables(connection)
        old_approval_id = await row(
            connection,
            tables["approval_requests"],
            order_id=order_id,
            fingerprint="f" * 64,
            kind="LIMIT",
            status="APPROVED",
            currency="RUB",
            cap=Decimal("100"),
            consumed=Decimal("0"),
            period="2026-12",
            expires_at=NOW + timedelta(days=100),
        )
    await database.alembic("upgrade", "head")
    sessions = async_sessionmaker(database.engine, expire_on_commit=False)
    future = NOW + timedelta(days=32)
    monkeypatch.setattr("app.application.orders.utcnow", lambda: future)
    monkeypatch.setattr("app.application.finance.utcnow", lambda: future)
    async with sessions.begin() as session:
        old_order = await session.get_one(Order, order_id)
        old_operation = await session.get_one(Operation, old_operation_id)
        old_reserve = await session.scalar(
            select(Reservation).where(Reservation.operation_id == old_operation_id)
        )
        assert old_reserve is not None
        assert old_order.state == "AWAITING_CONFIRMATION"
        assert old_operation.state == "NEEDS_CONFIRMATION"
        assert old_order.snapshot["catalog_hold_reason"] == HOLD_REASON
        assert (
            "catalog_scope" not in old_order.snapshot
            and "catalog_scope" not in old_operation.consent
        )
        assert (await session.get_one(Approval, old_approval_id)).status == "SUPERSEDED"
        old_version = old_order.version
        old_reserve_id, old_period_id = old_reserve.id, old_reserve.period_id
        old_fingerprint, old_dedup = old_operation.fingerprint, old_operation.idempotency_key
        assert (old_reserve.state, old_reserve.currency, old_reserve.authorization_month) == (
            "ACTIVE",
            "RUB",
            "2026-12",
        )
        assert old_reserve.amount == Decimal("1.055270000001")
        assert not await session.scalar(
            select(Attempt.id).where(Attempt.operation_id == old_operation_id)
        )

        # A fresh quote deliberately crosses price, currency and period boundaries.
        catalog_service = await session.get_one(CatalogService, ids["service"])
        catalog_service.schema, catalog_service.rate = {}, Decimal("25")
        catalog_service.version += 1
        manager = CatalogPublication(session, settings)
        admin = await session.get_one(User, ids["admin"])
        preview = await manager.preview(
            admin,
            ids["account"],
            catalog_service.external_id,
            "Fresh local title",
            "Fresh conditions",
        )
        await manager.publish(admin, preview)
        limit = await session.scalar(
            select(EmployeeLimit).where(
                EmployeeLimit.user_id == ids["owner"], EmployeeLimit.currency == "USD"
            )
        )
        assert limit is not None
        limit.amount = Decimal(0) if needs_approval else Decimal(1000)
    before_abort = await database.snapshot()
    original_release = Finance.release

    async def fail_after_actual_release(finance, *args, **kwargs):
        await original_release(finance, *args, **kwargs)
        raise AppError("Simulated legacy preview abort after release")

    with monkeypatch.context() as patch:
        patch.setattr(Finance, "release", fail_after_actual_release)
        with pytest.raises(AppError, match="legacy preview abort"):
            async with sessions.begin() as session:
                await OrderService(session, settings).refresh_draft(
                    await session.get_one(User, ids["owner"]), order_id
                )
    assert await database.snapshot() == before_abort

    async with sessions.begin() as session:
        refreshed = await OrderService(session, settings).refresh_draft(
            await session.get_one(User, ids["owner"]), order_id
        )
        fresh_version = refreshed.version
        assert fresh_version == old_version + 1 and refreshed.state == "DRAFT"
        assert refreshed.currency == "USD" and refreshed.estimate == Decimal("2.5")
        assert refreshed.snapshot["catalog_scope"] == "CURATED"
        assert refreshed.snapshot["catalog_policy_version"] == 1
        assert refreshed.snapshot["publication_revision"] == 2
        assert "catalog_hold_reason" not in refreshed.snapshot
        assert (await session.get_one(Operation, old_operation_id)).state == "SUPERSEDED"
        assert (await session.get_one(Reservation, old_reserve_id)).state == "RELEASED"
        assert not await session.scalar(
            select(Reservation.id)
            .join(Operation)
            .where(Operation.order_id == order_id, Reservation.state == "ACTIVE")
        )
    async with sessions.begin() as session:
        service = OrderService(session, settings)
        actor = await session.get_one(User, ids["owner"])
        repeated_preview = await service.refresh_draft(actor, order_id)
        assert repeated_preview.version == fresh_version and repeated_preview.state == "DRAFT"
        # An old approved fingerprint cannot create READY or reserve the new quote.
        await service.decide_approval(
            await session.get_one(User, ids["admin"]), old_approval_id, "ONEOFF"
        )
        assert (await session.get_one(Approval, old_approval_id)).status == "SUPERSEDED"
        assert (await session.get_one(Order, order_id)).state == "DRAFT"
        assert not await session.scalar(
            select(Reservation.id)
            .join(Operation)
            .where(Operation.order_id == order_id, Reservation.state == "ACTIVE")
        )
        confirmed = await service.confirm(
            actor, order_id, fresh_version, allow_after_approval=False
        )
        assert confirmed.state == ("AWAITING_APPROVAL" if needs_approval else "READY")
        await service.confirm(actor, order_id, fresh_version, allow_after_approval=False)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Operation)
                .where(Operation.order_id == order_id, Operation.action == "add")
            )
            == 2
        )
        if needs_approval:
            new_approval = await session.scalar(
                select(Approval).where(Approval.order_id == order_id, Approval.status == "PENDING")
            )
            assert new_approval is not None
            assert (
                new_approval.id != old_approval_id and new_approval.fingerprint != old_fingerprint
            )
            assert (new_approval.currency, new_approval.period, new_approval.cap) == (
                "USD",
                "2027-01",
                Decimal("2.5"),
            )
            assert not await session.scalar(
                select(Reservation.id)
                .join(Operation)
                .where(Operation.order_id == order_id, Reservation.state == "ACTIVE")
            )
            new_approval_id = new_approval.id
    if needs_approval:
        async with sessions.begin() as session:
            service = OrderService(session, settings)
            admin = await session.get_one(User, ids["admin"])
            await service.decide_approval(
                admin, new_approval_id, "ONEOFF", "Fresh legacy quote only"
            )
            await service.decide_approval(admin, new_approval_id, "ONEOFF", "Duplicate decision")
            assert (await session.get_one(Order, order_id)).state == "AWAITING_CONFIRMATION"
            assert not await session.scalar(
                select(Reservation.id)
                .join(Operation)
                .where(Operation.order_id == order_id, Reservation.state == "ACTIVE")
            )
        async with sessions.begin() as session:
            service = OrderService(session, settings)
            actor = await session.get_one(User, ids["owner"])
            assert (await service.confirm(actor, order_id, fresh_version)).state == "READY"
            assert (await service.confirm(actor, order_id, fresh_version)).state == "READY"
            approval = await session.get_one(Approval, new_approval_id)
            assert approval.consumed == Decimal("2.5")
    async with sessions() as session:
        old_operation = await session.get_one(Operation, old_operation_id)
        assert old_operation.state == "SUPERSEDED"
        assert (old_operation.fingerprint, old_operation.idempotency_key) == (
            old_fingerprint,
            old_dedup,
        )
        assert "catalog_scope" not in old_operation.consent
        new_operation = await session.scalar(
            select(Operation).where(
                Operation.order_id == order_id,
                Operation.action == "add",
                Operation.id != old_operation_id,
            )
        )
        assert new_operation is not None
        assert new_operation.state == "READY" and new_operation.fingerprint != old_fingerprint
        assert new_operation.consent["catalog_scope"] == "CURATED"
        assert new_operation.consent["owner_id"] == ids["owner"]
        assert new_operation.consent["month"] == "2027-01"
        assert new_operation.consent["currency"] == "USD"
        reserves = (
            await session.scalars(
                select(Reservation).join(Operation).where(Operation.order_id == order_id)
            )
        ).all()
        assert len(reserves) == 2
        assert (await session.get_one(Reservation, old_reserve_id)).period_id == old_period_id
        fresh_reserve = next(value for value in reserves if value.operation_id == new_operation.id)
        assert (
            fresh_reserve.state,
            fresh_reserve.currency,
            fresh_reserve.authorization_month,
            fresh_reserve.amount,
        ) == ("ACTIVE", "USD", "2027-01", Decimal("2.5"))
        assert (await session.get_one(BudgetPeriod, fresh_reserve.period_id)).month == "2027-01"
        assert (await session.get_one(BudgetPeriod, fresh_reserve.period_id)).currency == "USD"
        releases = (
            await session.scalars(
                select(FinancialEntry).where(
                    FinancialEntry.order_id == order_id, FinancialEntry.kind == "RESERVE_RELEASED"
                )
            )
        ).all()
        assert len(releases) == 1 and releases[0].currency == "RUB"
        assert releases[0].amount == Decimal("1.055270000001")
        assert releases[0].period_id == old_period_id
        assert not await session.scalar(
            select(Attempt.id).join(Operation).where(Operation.order_id == order_id)
        )
        assert (await session.get_one(Order, order_id)).external_id is None


async def test_empty_only_downgrade_then_upgrade_keeps_schema_valid(migration_database):
    database = migration_database
    await database.alembic("upgrade", "head")
    await database.alembic("downgrade", "0001")
    async with database.engine.connect() as connection:
        tables = await reflected_tables(connection)
        assert "catalog_mode" not in tables["users"].c
        assert "published" not in tables["catalog_services"].c
        assert "publication_revision" not in tables["catalog_services"].c
        assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
    await database.alembic("upgrade", "head")
    await database.alembic("check")
    snapshot = await database.snapshot()
    assert snapshot["alembic_version"] == [{"version_num": expected_revision()}]
    assert all(not rows for name, rows in snapshot.items() if name != "alembic_version")


@pytest.mark.parametrize(
    "population", ["audit", "outbox", "inbox", "poll_state", "flags_reset", "legacy"]
)
async def test_downgrade_refuses_any_populated_database_atomically(migration_database, population):
    database = migration_database
    await database.alembic("upgrade", "0001" if population == "legacy" else "head")
    if population in {"flags_reset", "legacy"}:
        await seed_legacy(database)
        if population == "legacy":
            await database.alembic("upgrade", "head")
        else:
            # A catalog/mode reset is not a pristine database, even if its
            # present flags look exactly like initial 0002 defaults.
            async with database.engine.begin() as connection:
                await connection.execute(
                    text("UPDATE catalog_services SET published=true, publication_revision=2")
                )
                await connection.execute(
                    text("UPDATE catalog_services SET published=false, publication_revision=3")
                )
                await connection.execute(
                    text("UPDATE users SET catalog_mode='FULL' WHERE role='ADMIN'")
                )
                await connection.execute(text("UPDATE users SET catalog_mode='CURATED'"))
    else:
        async with database.engine.begin() as connection:
            tables = await reflected_tables(connection)
            if population == "audit":
                await row(
                    connection,
                    tables["audit_events"],
                    action="QA_AUDIT_ONLY",
                    details={},
                    correlation_id="qa-audit",
                    outcome="RECORDED",
                )
            elif population == "outbox":
                await row(
                    connection,
                    tables["notification_outbox"],
                    recipient=123,
                    event_key="qa-outbox",
                    payload={},
                    state="PENDING",
                    attempts=0,
                    next_run_at=NOW,
                )
            elif population == "inbox":
                await row(
                    connection,
                    tables["telegram_update_inbox"],
                    bot_identity="qa",
                    update_id=1,
                    actor=123,
                    payload={},
                    state="PENDING",
                    attempts=0,
                )
            else:
                await row(
                    connection,
                    tables["telegram_poll_state"],
                    bot_identity="qa",
                    next_offset=1,
                    committed_at=NOW,
                )
    before = await database.snapshot()
    output = await database.alembic("downgrade", "0001", succeeds=False)
    assert "pristine" in output.lower() or "populated" in output.lower()
    assert await database.snapshot() == before
    await database.alembic("check")


@pytest.mark.parametrize("revision", ["0001", "0002", "head", "unexpected", None])
async def test_cli_and_admin_health_require_the_new_real_head(
    migration_database, revision, settings
):
    database = migration_database
    await database.alembic("upgrade", revision if revision in {"0001", "0002"} else "head")
    actual_revision = expected_revision() if revision == "head" else revision
    current = actual_revision == expected_revision()
    if revision in {None, "unexpected"}:
        async with database.engine.begin() as connection:
            if revision is None:
                await connection.execute(text("DROP TABLE alembic_version"))
            else:
                await connection.execute(
                    text("UPDATE alembic_version SET version_num='unexpected'")
                )
    settings = settings.model_copy(update={"database_url": database.url})
    health = await inspect_database(settings)
    assert health["healthy"] is current
    assert health["checks"]["schema_current"] is current
    sessions = async_sessionmaker(database.engine)
    async with sessions() as session:
        bundle = await support_bundle(session, settings)
    assert bundle["schema"] == {
        "migration_table_present": revision is not None,
        "revision": actual_revision if current else "unrecognized" if actual_revision else None,
        "expected_revision": expected_revision(),
        "current": current,
    }
    assert bundle["provider_http_performed"] is False
