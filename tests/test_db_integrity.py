"""PostgreSQL enforces history and constraints for ORM and raw SQL writers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.infra.db.integrity import INTEGRITY_DDL, INTEGRITY_DOWN_DDL, set_audit_context
from app.infra.db.models import (
    Attempt,
    Audit,
    Base,
    Batch,
    CatalogService,
    Dialog,
    FinancialEntry,
    Operation,
    Order,
    OrderEvent,
    ProviderAccount,
    Reservation,
    User,
)


async def subject(session):
    user = User(telegram_id=401, role="ADMIN", active=True)
    account = ProviderAccount(provider="fake", display_name="Integrity account", currency="RUB")
    session.add_all([user, account])
    await session.flush()
    order = Order(
        owner_id=user.id,
        account_id=account.id,
        currency="RUB",
        estimate=Decimal(1),
        params={
            "target": "private-target-must-not-be-in-event",
            "key": "fake-secret-must-not-be-in-event",
        },
    )
    session.add(order)
    await session.flush()
    return user, account, order


async def history(session, order_id):
    return list(
        (
            await session.scalars(
                select(OrderEvent)
                .where(OrderEvent.order_id == order_id)
                .order_by(OrderEvent.created_at, OrderEvent.id)
            )
        ).all()
    )


async def test_order_insert_and_state_changes_have_minimal_atomic_history(pg_session):
    actor, _, order = await subject(pg_session)
    initial = (await history(pg_session, order.id))[0]
    assert (
        initial.event_type == "ORDER_CREATED"
        and initial.from_state is None
        and initial.to_state == "DRAFT"
    )
    assert initial.actor_id is None and initial.correlation_id == order.id
    await set_audit_context(
        pg_session,
        actor_id=actor.id,
        correlation_id="external-operation-id",
        reason="DISPATCH_AUTHORIZED",
    )
    order.state = "SENDING"
    await pg_session.flush()
    event = (await history(pg_session, order.id))[-1]
    assert (event.from_state, event.to_state) == ("DRAFT", "SENDING")
    assert event.actor_id == actor.id and event.correlation_id == "external-operation-id"
    assert event.reason == "DISPATCH_AUTHORIZED"
    assert "private-target" not in str(event.__dict__) and "fake-secret" not in str(event.__dict__)
    assert set(OrderEvent.__table__.columns.keys()) == {
        "id",
        "created_at",
        "order_id",
        "actor_id",
        "event_type",
        "from_state",
        "to_state",
        "reason",
        "correlation_id",
    }


async def test_raw_sql_insert_update_and_noop_cannot_bypass_history(pg_session):
    _, account, _ = await subject(pg_session)
    order_id = str(uuid4())
    await pg_session.execute(
        text(
            "INSERT INTO orders(id,created_at,public_number,account_id,origin,snapshot,params,state,money_state,currency,version) "
            "VALUES (:id,now(),:public,:account,'EXTERNAL','{}'::jsonb,'{}'::jsonb,'IMPORTED','UNCONFIRMED','RUB',1)"
        ),
        {"id": order_id, "public": uuid4().hex[:12], "account": account.id},
    )
    await pg_session.execute(
        text("UPDATE orders SET state='UNKNOWN' WHERE id=:id"), {"id": order_id}
    )
    await pg_session.execute(text("UPDATE orders SET state=state WHERE id=:id"), {"id": order_id})
    events = await history(pg_session, order_id)
    assert [(event.from_state, event.to_state) for event in events] == [
        (None, "IMPORTED"),
        ("IMPORTED", "UNKNOWN"),
    ]


async def test_rolled_back_state_change_has_no_orphan_event(pg_session):
    _, _, order = await subject(pg_session)
    savepoint = await pg_session.begin_nested()
    order.state = "READY"
    await pg_session.flush()
    assert len(await history(pg_session, order.id)) == 2
    await savepoint.rollback()
    await pg_session.refresh(order)
    assert order.state == "DRAFT" and len(await history(pg_session, order.id)) == 1


async def test_creation_rollback_removes_order_and_its_history(session_factory):
    async with session_factory() as session:
        async with session.begin():
            await subject(session)
            await session.rollback()
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(func.count()).select_from(OrderEvent)) == 0


async def test_context_none_clears_all_fields_and_does_not_copy_request_payload(pg_session):
    actor, _, order = await subject(pg_session)
    await set_audit_context(
        pg_session, actor_id=actor.id, correlation_id="operation-1", reason="SAFE_REASON"
    )
    await pg_session.execute(text("UPDATE orders SET state='READY' WHERE id=:id"), {"id": order.id})
    await set_audit_context(pg_session)
    await pg_session.execute(
        text("UPDATE orders SET state='SENDING' WHERE id=:id"), {"id": order.id}
    )
    event = (await history(pg_session, order.id))[-1]
    assert (
        event.actor_id is None
        and event.correlation_id == order.id
        and event.reason == "STATE_CHANGED"
    )


@pytest.mark.parametrize("table", ["order_events", "audit_events"])
@pytest.mark.parametrize("mutation", ["UPDATE", "DELETE", "TRUNCATE"])
async def test_history_is_append_only_even_for_noop_updates(pg_session, table, mutation):
    _, _, order = await subject(pg_session)
    audit = Audit(action="INTEGRITY_TEST", entity_id=order.id)
    pg_session.add(audit)
    await pg_session.flush()
    row_id = (await history(pg_session, order.id))[0].id if table == "order_events" else audit.id
    command = {
        "UPDATE": f"UPDATE {table} SET id=id WHERE id=:id",
        "DELETE": f"DELETE FROM {table} WHERE id=:id",
        "TRUNCATE": f"TRUNCATE {table}",
    }[mutation]
    with pytest.raises(IntegrityError) as error:
        async with pg_session.begin_nested():
            await pg_session.execute(
                text(command), {"id": row_id} if mutation != "TRUNCATE" else {}
            )
    assert error.value.orig.sqlstate == "23514"
    assert f"tg_smm append-only: {table}" in str(error.value.orig)
    assert (
        await pg_session.scalar(text(f"SELECT count(*) FROM {table} WHERE id=:id"), {"id": row_id})
        == 1
    )


async def test_audit_has_server_defaults_fallback_uuid_and_explicit_outcome(pg_session):
    actor, _, order = await subject(pg_session)
    await set_audit_context(pg_session)
    plain = Audit(action="PLAIN", entity_id=order.id)
    fallback = Audit(action="NO_ENTITY")
    explicit = Audit(
        action="EXPLICIT",
        entity_id=order.id,
        actor_id=actor.id,
        outcome="REJECTED",
        correlation_id="explicit-correlation",
    )
    pg_session.add_all([plain, fallback, explicit])
    await pg_session.flush()
    assert plain.outcome == "RECORDED" and plain.correlation_id == order.id
    assert UUID(fallback.correlation_id).version == 4
    assert explicit.outcome == "REJECTED" and explicit.correlation_id == "explicit-correlation"
    raw = (
        await pg_session.execute(
            text(
                "INSERT INTO audit_events(id,created_at,action,entity_id,details) "
                "VALUES (:id,now(),'RAW',:entity,'{}'::jsonb) RETURNING outcome,correlation_id"
            ),
            {"id": str(uuid4()), "entity": order.id},
        )
    ).one()
    assert tuple(raw) == ("RECORDED", order.id)


async def test_audit_inherits_transaction_context_without_copying_reason_or_payload(pg_session):
    actor, _, order = await subject(pg_session)
    await set_audit_context(
        pg_session, actor_id=actor.id, correlation_id="attempt-id", reason="ORDER_REASON"
    )
    audit = Audit(action="PROVIDER_RESULT", entity_id=order.id, outcome="UNKNOWN")
    pg_session.add(audit)
    await pg_session.flush()
    assert (
        audit.actor_id == actor.id
        and audit.correlation_id == "attempt-id"
        and audit.outcome == "UNKNOWN"
    )
    assert audit.details == {}


@pytest.mark.parametrize(
    ("table", "field", "invalid"),
    [
        ("users", "version", "0"),
        ("provider_accounts", "version", "0"),
        ("catalog_services", "version", "0"),
        ("batches", "version", "0"),
        ("orders", "version", "0"),
        ("provider_operations", "version", "0"),
        ("provider_operations", "fencing_token", "-1"),
        ("operation_attempts", "fencing_token", "-1"),
        ("dialog_states", "version", "0"),
        ("financial_entries", "kind", "'UNSUPPORTED'"),
        ("financial_entries", "allocation_state", "'UNKNOWN'"),
        ("budget_reservations", "state", "'EXPIRED'"),
        ("orders", "state", "'   '"),
    ],
)
async def test_database_rejects_invalid_versions_financial_literals_and_empty_state(
    pg_session, table, field, invalid
):
    user, account, order = await subject(pg_session)
    service = CatalogService(
        account_id=account.id, external_id="1", name="Integrity service", service_type="Default"
    )
    batch = Batch(owner_id=user.id, account_id=account.id)
    operation = Operation(
        order_id=order.id, idempotency_key="integrity-operation", fingerprint="a" * 64
    )
    pg_session.add_all([service, batch, operation])
    await pg_session.flush()
    pg_session.add_all(
        [
            Attempt(operation_id=operation.id, fencing_token=1),
            Dialog(user_id=user.id, step="TEST", expires_at=datetime.now(UTC) + timedelta(hours=1)),
            FinancialEntry(
                order_id=order.id,
                kind="CHARGE",
                amount=Decimal(1),
                currency="RUB",
                allocation_state="PENDING_PERIOD",
                dedup_key="integrity-charge",
            ),
            Reservation(
                owner_id=user.id,
                operation_id=operation.id,
                currency="RUB",
                authorization_month="2027-01",
                policy="ADMIN_EXEMPT",
                amount=Decimal(1),
                state="ACTIVE",
            ),
        ]
    )
    await pg_session.flush()
    with pytest.raises(IntegrityError) as error:
        async with pg_session.begin_nested():
            await pg_session.execute(text(f"UPDATE {table} SET {field}={invalid}"))
    assert error.value.orig.sqlstate == "23514"


@pytest.mark.parametrize("outcome", [None, "   "])
async def test_audit_outcome_cannot_be_null_or_empty(pg_session, outcome):
    with pytest.raises(IntegrityError) as error:
        async with pg_session.begin_nested():
            await pg_session.execute(
                text(
                    "INSERT INTO audit_events(id,created_at,action,outcome,details) "
                    "VALUES (:id,now(),'INVALID',:outcome,'{}'::jsonb)"
                ),
                {"id": str(uuid4()), "outcome": outcome},
            )
    assert error.value.orig.sqlstate == ("23502" if outcome is None else "23514")


async def test_exported_ddl_is_idempotent_schema_local_and_reversible(pg_session):
    _, _, order = await subject(pg_session)
    for statement in INTEGRITY_DDL:
        await pg_session.execute(text(statement))
    functions = (
        (
            await pg_session.execute(
                text(
                    "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                    "WHERE n.nspname=current_schema() AND p.proname LIKE 'tg_smm_%' ORDER BY p.proname"
                )
            )
        )
        .scalars()
        .all()
    )
    assert functions == [
        "tg_smm_audit_defaults",
        "tg_smm_capture_order_event",
        "tg_smm_reject_history_mutation",
    ]
    schema = await pg_session.scalar(text("SELECT current_schema()"))
    # Function lookup is bound to the trigger and the destination schema comes
    # from TG_TABLE_SCHEMA, even if the caller changes its search path.
    await pg_session.execute(text("SELECT set_config('search_path', 'pg_catalog', true)"))
    await pg_session.execute(
        text(f"UPDATE \"{schema}\".orders SET state='READY' WHERE id=:id"), {"id": order.id}
    )
    count = await pg_session.scalar(
        text(f'SELECT count(*) FROM "{schema}".order_events WHERE order_id=:id'), {"id": order.id}
    )
    assert count == 2
    await pg_session.execute(
        text("SELECT set_config('search_path', :schema, true)"), {"schema": schema}
    )
    for statement in INTEGRITY_DOWN_DDL:
        await pg_session.execute(text(statement))
    connection = await pg_session.connection()
    await connection.run_sync(Base.metadata.create_all)
    await pg_session.execute(
        text("UPDATE orders SET state='SENDING' WHERE id=:id"), {"id": order.id}
    )
    assert len(await history(pg_session, order.id)) == 3
