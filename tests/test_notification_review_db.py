"""Explicit classification changes Telegram delivery only, with live DB locks."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.cli as cli
from app.application.errors import AppError
from app.application.notification_review import requeue_classified, review_pending
from app.infra.db.models import Audit, FinancialEntry, Operation, Order, Outbox, Reservation, User
from app.runtime import send_one

ORIGINAL = {
    "text": "private-original-text",
    "private_field": "private-value",
    "parse_mode": "HTML",
    "correlation_id": "qa-classify",
    "skip_reason": "classification_required",
}


async def queued(sessions, *, state="SKIPPED", reason="classification_required"):
    async with sessions.begin() as session:
        admin = User(telegram_id=101, role="ADMIN")
        owner = User(telegram_id=102, role="EMPLOYEE")
        session.add_all([admin, owner])
        await session.flush()
        entry = Outbox(
            recipient=102,
            event_key="mystery:private-event-secret",
            state=state,
            attempts=3,
            payload={**ORIGINAL, "skip_reason": reason},
        )
        session.add(entry)
        await session.flush()
        return admin.id, owner.id, entry.id


@pytest_asyncio.fixture
async def local_cli(monkeypatch, session_factory, settings):
    # CLI main owns a fresh event loop/engine in its thread; reuse only the
    # isolated schema, never an asyncpg connection created by another loop.
    async with session_factory() as session:
        schema = await session.scalar(text("SELECT current_schema()"))

    def database(_):
        engine = create_async_engine(
            os.environ["TEST_DATABASE_URL"],
            connect_args={"server_settings": {"search_path": schema}},
        )
        return engine, async_sessionmaker(engine, expire_on_commit=False)

    monkeypatch.setattr(cli, "create_database", database)
    monkeypatch.setattr(cli, "Settings", lambda: settings)


@pytest.mark.parametrize("category", ["important", "response", "ordinary"])
async def test_explicit_classification_preserves_event_and_payload_and_no_business_effects(
    session_factory, category
):
    admin_id, _, event_id = await queued(session_factory)
    async with session_factory.begin() as session:
        result = await requeue_classified(
            session,
            await session.get(User, admin_id),
            event_id,
            category,
            " Reviewed original event ",
        )
    requeued = category != "ordinary"
    async with session_factory() as session:
        row = await session.get(Outbox, event_id)
        assert row.event_key == "mystery:private-event-secret" and row.recipient == 102
        expected = {k: v for k, v in ORIGINAL.items() if k != "skip_reason"}
        expected["notification_category"] = category
        if not requeued:
            expected["skip_reason"] = "notification_policy"
        assert row.payload == expected
        assert (
            (row.state, row.attempts) == ("PENDING", 0)
            if requeued
            else (row.state, row.attempts) == ("SKIPPED", 3)
        )
        assert result["requeued"] is requeued and result["provider_http_performed"] is False
        audit = await session.scalar(select(Audit))
        assert audit.actor_id == admin_id and audit.action == "NOTIFICATION_OPERATOR_CLASSIFIED"
        assert audit.details == {
            "category": category,
            "reason": "Reviewed original event",
            "previous_state": "SKIPPED",
            "previous_attempts": 3,
            "state": row.state,
            "requeued": requeued,
        }
        for model in (Order, Operation, FinancialEntry, Reservation):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
    bot = SimpleNamespace(send_message=AsyncMock())
    assert await send_one(session_factory, bot) is requeued
    assert bot.send_message.await_count == int(requeued)


@pytest.mark.parametrize("change", ["inactive", "employee", "missing"])
@pytest.mark.parametrize("operation", ["review", "classify"])
async def test_review_and_classification_require_current_persisted_admin(
    session_factory, change, operation
):
    admin_id, owner_id, event_id = await queued(session_factory)
    async with session_factory() as session:
        actor = await session.get(User, admin_id)
    async with session_factory.begin() as session:
        current = await session.get(User, admin_id)
        if change == "inactive":
            current.active = False
        elif change == "employee":
            current.role = "EMPLOYEE"
        else:
            # Missing actor has no authority even if a detached object claims ADMIN.
            actor.id = str(uuid4())
    with pytest.raises(AppError) as error:
        async with session_factory.begin() as session:
            if operation == "review":
                await review_pending(session, actor)
            else:
                await requeue_classified(session, actor, event_id, "important", "review")
    assert error.value.code == "ADMIN_REQUIRED"
    async with session_factory() as session:
        assert (await session.get(Outbox, event_id)).payload == ORIGINAL
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


@pytest.mark.parametrize(
    "arguments,code",
    [
        ({"category": "unknown"}, "INVALID_NOTIFICATION_CATEGORY"),
        ({"category": "invalid"}, "INVALID_NOTIFICATION_CATEGORY"),
        ({"reason": " "}, "INVALID_REASON"),
        ({"reason": "x" * 501}, "INVALID_REASON"),
        ({"event_id": "bad-id"}, "INVALID_OUTBOX_ID"),
        ({"event_id": str(uuid4())}, "OUTBOX_NOT_FOUND"),
    ],
)
async def test_invalid_manual_decisions_do_not_change_queue(session_factory, arguments, code):
    admin_id, _, event_id = await queued(session_factory)
    values = {"event_id": event_id, "category": "important", "reason": "review", **arguments}
    with pytest.raises(AppError) as error:
        async with session_factory.begin() as session:
            await requeue_classified(session, await session.get(User, admin_id), **values)
    assert error.value.code == code
    async with session_factory() as session:
        assert (await session.get(Outbox, event_id)).payload == ORIGINAL
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


@pytest.mark.parametrize(
    "state,reason",
    [
        ("PENDING", "classification_required"),
        ("SENDING", "classification_required"),
        ("SENT", "classification_required"),
        ("FAILED", "classification_required"),
        ("SKIPPED", "notification_policy"),
        ("SKIPPED", "stale_screen_or_access"),
    ],
)
async def test_only_quarantined_rows_can_be_classified(session_factory, state, reason):
    admin_id, _, event_id = await queued(session_factory, state=state, reason=reason)
    with pytest.raises(AppError) as error:
        async with session_factory.begin() as session:
            await requeue_classified(
                session, await session.get(User, admin_id), event_id, "important", "review"
            )
    assert error.value.code == "NOTIFICATION_NOT_QUARANTINED"
    async with session_factory() as session:
        row = await session.get(Outbox, event_id)
        assert row.state == state and row.payload["skip_reason"] == reason
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


async def test_competing_operators_have_one_decision_and_one_delivery(session_factory):
    admin_id, _, event_id = await queued(session_factory)
    async with session_factory.begin() as session:
        other = User(telegram_id=103, role="ADMIN")
        session.add(other)
        await session.flush()
        other_id = other.id

    async def decide(actor_id):
        async with session_factory.begin() as session:
            return await requeue_classified(
                session, await session.get(User, actor_id), event_id, "important", "Reviewed"
            )

    outcomes = await asyncio.gather(decide(admin_id), decide(other_id), return_exceptions=True)
    assert sum(isinstance(value, dict) for value in outcomes) == 1
    assert sum(isinstance(value, AppError) for value in outcomes) == 1
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Audit)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 1


async def test_classification_and_audit_roll_back_together(session_factory):
    admin_id, _, event_id = await queued(session_factory)
    with pytest.raises(RuntimeError):
        async with session_factory.begin() as session:
            await requeue_classified(
                session, await session.get(User, admin_id), event_id, "important", "review"
            )
            raise RuntimeError("abort decision")
    async with session_factory() as session:
        row = await session.get(Outbox, event_id)
        assert (row.state, row.attempts, row.payload) == ("SKIPPED", 3, ORIGINAL)
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


async def test_queued_classification_still_checks_recipient_access(session_factory):
    admin_id, owner_id, event_id = await queued(session_factory)
    async with session_factory.begin() as session:
        await requeue_classified(
            session, await session.get(User, admin_id), event_id, "important", "review"
        )
        (await session.get(User, owner_id)).active = False
    bot = SimpleNamespace(send_message=AsyncMock())
    assert await send_one(session_factory, bot)
    bot.send_message.assert_not_awaited()
    async with session_factory() as session:
        assert (await session.get(Outbox, event_id)).state == "SKIPPED"


async def test_real_cli_review_is_safe_bounded_and_classification_is_explicit(
    session_factory, local_cli, capsys
):
    _, _, event_id = await queued(session_factory)
    await asyncio.to_thread(cli.main, ["notification-review", "--admin-id", "101", "--limit", "1"])
    report = json.loads(capsys.readouterr().out)
    assert report["items"][0]["id"] == event_id and report["has_more"] is False
    assert report["provider_http_performed"] is False
    assert not any(
        private in json.dumps(report)
        for private in ["private-original-text", "private-value", "private-event-secret"]
    )
    await asyncio.to_thread(
        cli.main,
        [
            "notification-classify",
            "--admin-id",
            "101",
            "--id",
            event_id,
            "--category",
            "important",
            "--reason",
            "Reviewed source observation",
        ],
    )
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "PENDING" and result["requeued"] is True
    with pytest.raises(SystemExit) as error:
        await asyncio.to_thread(
            cli.main,
            [
                "notification-classify",
                "--admin-id",
                "101",
                "--id",
                event_id,
                "--category",
                "important",
                "--reason",
                "Repeated click",
            ],
        )
    assert error.value.code == 1
    assert "classification_required" in capsys.readouterr().err


@pytest.mark.parametrize("actor", [102, 999])
async def test_real_cli_rejects_employee_and_unknown_admin(
    session_factory, local_cli, capsys, actor
):
    await queued(session_factory)
    with pytest.raises(SystemExit) as error:
        await asyncio.to_thread(cli.main, ["notification-review", "--admin-id", str(actor)])
    assert error.value.code == 1 and "администратор" in capsys.readouterr().err


@pytest.mark.parametrize("limit", [0, 101, -1])
async def test_review_limit_is_bounded(session_factory, limit):
    admin_id, _, _ = await queued(session_factory)
    with pytest.raises(AppError) as error:
        async with session_factory.begin() as session:
            await review_pending(session, await session.get(User, admin_id), limit=limit)
    assert error.value.code == "INVALID_REVIEW_LIMIT"
