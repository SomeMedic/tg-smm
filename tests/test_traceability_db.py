"""Correlate actual UI, SQL state history and persisted provider attempts."""

import json

from sqlalchemy import select
from test_conversations import callback, message, run, seed
from test_worker_db import FixtureAdapter, dispatcher, ready

from app.application.conversations import Conversation
from app.infra.db.models import Audit, Dialog, Operation, Order, OrderEvent, Outbox


async def test_denial_is_audited_without_raw_payload_and_shares_reply_trace(pg_session, settings):
    update = message(999, "/start private-target-and-secret-must-not-be-audit-data", 73)
    await run(pg_session, settings, update)
    audit = await pg_session.scalar(select(Audit).where(Audit.action == "ACCESS_DENIED"))
    reply = await pg_session.scalar(select(Outbox))
    assert audit.outcome == "REJECTED" and audit.actor_id is None
    assert audit.details == {"reason": "USER_UNKNOWN"}
    assert audit.correlation_id == reply.payload["correlation_id"]
    assert "private-target-and-secret" not in json.dumps(audit.details)


async def test_real_ui_confirmation_records_actor_and_update_trace_in_history(pg_session, settings):
    admin, _, _, _, service = await seed(pg_session)
    await run(pg_session, settings, callback(admin.telegram_id, f"n:{service.id}", 1))
    await run(pg_session, settings, message(admin.telegram_id, "https://example.test/target", 2))
    await run(pg_session, settings, message(admin.telegram_id, "100", 3))
    for update_id in (4, 5):
        dialog = await pg_session.get(Dialog, admin.id)
        await run(
            pg_session, settings, callback(admin.telegram_id, f"f:{dialog.version}:skip", update_id)
        )
    order = await pg_session.scalar(select(Order))
    update = callback(admin.telegram_id, f"y:{order.id}:{order.version}", 6)
    await run(pg_session, settings, update)
    event = await pg_session.scalar(
        select(OrderEvent).where(OrderEvent.order_id == order.id, OrderEvent.to_state == "READY")
    )
    assert event.from_state == "DRAFT" and event.actor_id == admin.id
    assert event.correlation_id == Conversation(pg_session, settings, update).correlation_id
    assert order.state == "READY"


async def test_provider_result_and_state_history_share_persisted_operation_trace(
    session_factory, settings
):
    _, actor_id, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    async with session_factory() as session:
        operation = await session.scalar(select(Operation).where(Operation.action == "add"))
        operation_id, order_id = operation.id, operation.order_id
    assert await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        events = (
            await session.scalars(select(OrderEvent).where(OrderEvent.order_id == order_id))
        ).all()
        sent = next(event for event in events if event.to_state == "SENDING")
        accepted = next(event for event in events if event.to_state == "ACCEPTED_AWAITING_CHARGE")
        result = await session.scalar(select(Audit).where(Audit.action == "PROVIDER_RESULT"))
        assert sent.actor_id == actor_id
        assert accepted.actor_id is None
        assert (
            sent.correlation_id == accepted.correlation_id == result.correlation_id == operation_id
        )
        assert result.outcome == "ACCEPTED"
        assert len(adapter.adds) == 1
