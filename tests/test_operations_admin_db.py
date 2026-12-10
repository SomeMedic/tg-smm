"""Local support and explicit poison resolution against real PostgreSQL."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text

import app.application.operations as operations
import app.cli as cli
from app import __version__
from app.application.errors import AppError
from app.infra.db.models import Audit, Inbox, Operation, Order, Outbox, PollState, ProviderAccount
from app.infra.db.schema_head import expected_revision
from app.runtime import process_one

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(operations, "utcnow", lambda: NOW)


@pytest.fixture
def cli_database(monkeypatch, session_factory):
    class FixtureEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(cli, "create_database", lambda _: (FixtureEngine(), session_factory))


async def poison(sessions, *, state="NEEDS_REVIEW", update_id=1):
    async with sessions.begin() as session:
        row = Inbox(
            bot_identity="42",
            update_id=update_id,
            actor=918273645,
            payload={"update_id": update_id, "message": {"text": "private-original-input"}},
            state=state,
            attempts=3,
            error="ValueError",
            processed_at=NOW if state in ("PROCESSED", "SKIPPED_RECOVERY") else None,
        )
        session.add(row)
        await session.flush()
        return row.id


async def test_support_bundle_is_read_only_and_contains_only_safe_projection(
    session_factory, settings, cli_database, monkeypatch
):
    token = "123456789:private-bot-token"
    provider_key = "private-provider-credential"
    database_url = "postgresql+asyncpg://private:user@private.test/database"
    private_url = "https://private.test/target"
    settings = settings.model_copy(
        update={
            "bot_token": SecretStr(token),
            "one_x_panel_key": SecretStr(provider_key),
            "database_url": database_url,
            "recovery_mode": "read_only",
        }
    )
    inbox_id = await poison(session_factory)
    async with session_factory.begin() as session:
        await session.execute(text("CREATE TABLE alembic_version (version_num varchar(32))"))
        await session.execute(
            text("INSERT INTO alembic_version VALUES (:head)"), {"head": expected_revision()}
        )
        inbox = await session.get(Inbox, inbox_id)
        inbox.payload = {"text": token, "url": private_url, "key": provider_key}
        session.add_all(
            [
                Inbox(
                    bot_identity="private-other-bot",
                    update_id=2,
                    actor=918273645,
                    state="https://private.test",
                    payload={"secret": "private-original-input"},
                ),
                PollState(bot_identity="123456789", next_offset=987654321, committed_at=NOW),
                PollState(bot_identity="other-bot", next_offset=1, committed_at=NOW),
                Outbox(
                    recipient=918273645,
                    event_key="private-event-key",
                    payload={"text": private_url, "document_b64": "private-export-data"},
                    state="FAILED",
                ),
                ProviderAccount(
                    provider="one_x_panel",
                    display_name="private-account-name",
                    account_ref="private-account-ref",
                    error=private_url,
                    connection_state="RECONNECT_REQUIRED",
                ),
                Audit(action="PRIVATE_EVENT", details={"secret": token}),
            ]
        )

    async def read_only_projection(session, config):
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
        return await operations.support_bundle(session, config)

    monkeypatch.setattr(cli, "support_bundle", read_only_projection)
    result = await cli.collect_support_bundle(settings)
    assert result["release"] == __version__
    assert result["schema"] == {
        "migration_table_present": True,
        "revision": expected_revision(),
        "expected_revision": expected_revision(),
        "current": True,
    }
    assert result["recovery_mode"] == "read_only"
    assert result["polling_heartbeat"] == {
        "bot_configured": True,
        "present": True,
        "committed_at": NOW.isoformat(),
        "age_seconds": 0,
        "fresh": True,
    }
    assert result["state_counts"]["inbox"]["NEEDS_REVIEW"] == 1
    assert result["state_counts"]["inbox"]["OTHER"] == 1
    assert result["state_counts"]["outbox"]["FAILED"] == 1
    assert result["state_counts"]["provider_connections"]["RECONNECT_REQUIRED"] == 1
    assert result["backup"]["verified_by_bundle"] is False
    assert result["provider_http_performed"] is False
    serialized = json.dumps(result)
    for private in (
        token,
        provider_key,
        database_url,
        private_url,
        "https://private.test",
        "private-other-bot",
        "123456789",
        "987654321",
        "918273645",
        inbox_id,
        "private-event-key",
        "private-export-data",
        "private-account-ref",
        "private-account-name",
    ):
        assert private not in serialized
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Audit)) == 1
        row = await session.get(Inbox, inbox_id)
        assert row.state == "NEEDS_REVIEW" and row.payload["text"] == token


@pytest.mark.parametrize(
    "token,age", [("", None), ("42:private-token", None), ("42:private-token", 121)]
)
async def test_support_reports_missing_or_stale_current_heartbeat(
    session_factory, settings, token, age
):
    settings.bot_token = SecretStr(token)
    async with session_factory.begin() as session:
        session.add(PollState(bot_identity="unrelated", next_offset=1, committed_at=NOW))
        if age is not None:
            session.add(
                PollState(
                    bot_identity="42", next_offset=999, committed_at=NOW - timedelta(seconds=age)
                )
            )
    async with session_factory.begin() as session:
        result = await operations.support_bundle(session, settings)
    assert result["schema"]["current"] is False
    assert result["schema"]["migration_table_present"] is False
    assert result["polling_heartbeat"]["fresh"] is False
    assert result["polling_heartbeat"]["present"] is (age is not None)
    assert result["polling_heartbeat"]["bot_configured"] is bool(token)


async def test_retry_resets_only_poison_and_has_no_business_effects_until_runtime(
    session_factory, settings, cli_database
):
    inbox_id = await poison(session_factory)
    result = await cli.operate_inbox(
        settings, inbox_id, action="retry", reason=" Fixed input handling; reviewed rollback "
    )
    assert result == {"inbox_id": inbox_id, "action": "retry", "state": "PENDING", "attempts": 0}
    async with session_factory() as session:
        row = await session.get(Inbox, inbox_id)
        assert row.payload["message"]["text"] == "private-original-input"
        assert row.error is None and row.processed_at is None
        audit = await session.scalar(select(Audit))
        assert audit.actor_id is None and audit.entity_id == inbox_id
        assert audit.action == "INBOX_OPERATOR_RETRY"
        assert audit.details["reason"] == "Fixed input handling; reviewed rollback"
        assert audit.details["previous_attempts"] == 3
        for model in (Order, Operation, Outbox):
            assert await session.scalar(select(func.count()).select_from(model)) == 0

    handled = []

    async def handler(update, session, config):
        handled.append(update["update_id"])

    assert await process_one(session_factory, settings, handler)
    assert handled == [1]
    assert not await process_one(session_factory, settings, handler)


@pytest.mark.parametrize("recovery", ["off", "read_only"])
async def test_skip_is_terminal_preserves_dedup_and_unblocks_later_input(
    session_factory, settings, cli_database, recovery
):
    settings.recovery_mode = recovery
    inbox_id = await poison(session_factory)
    await poison(session_factory, state="PENDING", update_id=2)
    result = await cli.operate_inbox(
        settings, inbox_id, action="skip", reason="Reviewed malformed update; discard"
    )
    assert result["state"] == "PROCESSED"
    async with session_factory() as session:
        row = await session.get(Inbox, inbox_id)
        assert row.error == "OPERATOR_SKIPPED" and row.processed_at == NOW
        assert row.attempts == 3 and row.payload
        audit = await session.scalar(select(Audit))
        assert audit.action == "INBOX_OPERATOR_SKIPPED"
        assert audit.details["recovery_mode"] == recovery
    handled = []

    async def handler(update, session, config):
        handled.append(update["update_id"])

    assert await process_one(session_factory, settings, handler)
    assert handled == [2]
    assert not await process_one(session_factory, settings, handler)


@pytest.mark.parametrize("state", ["PENDING", "PROCESSED", "SKIPPED_RECOVERY"])
@pytest.mark.parametrize("action", ["retry", "skip"])
async def test_only_poison_can_be_resolved(session_factory, settings, cli_database, state, action):
    inbox_id = await poison(session_factory, state=state)
    with pytest.raises(AppError) as error:
        await cli.operate_inbox(settings, inbox_id, action=action, reason="Operator review")
    assert error.value.code == "INBOX_NOT_POISON"
    async with session_factory() as session:
        row = await session.get(Inbox, inbox_id)
        assert row.state == state and row.attempts == 3
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


async def test_recovery_mode_prohibits_retry(session_factory, settings, cli_database):
    settings.recovery_mode = "read_only"
    inbox_id = await poison(session_factory)
    with pytest.raises(AppError) as error:
        await cli.operate_inbox(settings, inbox_id, action="retry", reason="Operator review")
    assert error.value.code == "RECOVERY_READ_ONLY"
    async with session_factory() as session:
        assert (await session.get(Inbox, inbox_id)).state == "NEEDS_REVIEW"
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


@pytest.mark.parametrize("reason", ["", "   ", "x" * 501])
@pytest.mark.parametrize("action", ["retry", "skip"])
async def test_reason_is_required_and_bounded(
    session_factory, settings, cli_database, action, reason
):
    inbox_id = await poison(session_factory)
    with pytest.raises(AppError) as error:
        await cli.operate_inbox(settings, inbox_id, action=action, reason=reason)
    assert error.value.code == "INVALID_REASON"
    async with session_factory() as session:
        assert (await session.get(Inbox, inbox_id)).state == "NEEDS_REVIEW"
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


async def test_resolution_and_audit_roll_back_together(session_factory, settings):
    inbox_id = await poison(session_factory)
    with pytest.raises(RuntimeError):
        async with session_factory.begin() as session:
            await operations.resolve_inbox(
                session, settings, inbox_id, action="retry", reason="Reviewed"
            )
            await session.flush()
            raise RuntimeError("Abort operator transaction")
    async with session_factory() as session:
        assert (await session.get(Inbox, inbox_id)).state == "NEEDS_REVIEW"
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0


async def test_concurrent_resolution_has_one_winner(session_factory, settings, cli_database):
    inbox_id = await poison(session_factory)
    outcomes = await asyncio.gather(
        cli.operate_inbox(settings, inbox_id, action="retry", reason="Reviewed retry"),
        cli.operate_inbox(settings, inbox_id, action="skip", reason="Reviewed skip"),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, dict) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, AppError) for outcome in outcomes) == 1
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Audit)) == 1
        assert (await session.get(Inbox, inbox_id)).state in ("PENDING", "PROCESSED")


async def test_missing_inbox_is_safe_refusal(session_factory, settings, cli_database):
    with pytest.raises(AppError) as error:
        await cli.operate_inbox(settings, str(uuid4()), action="skip", reason="Reviewed")
    assert error.value.code == "INBOX_NOT_FOUND"


async def test_support_fails_closed_for_multiple_schema_heads(session_factory, settings):
    async with session_factory.begin() as session:
        await session.execute(text("CREATE TABLE alembic_version (version_num varchar(32))"))
        await session.execute(
            text("INSERT INTO alembic_version VALUES (:head), ('unexpected')"),
            {"head": expected_revision()},
        )
        result = await operations.support_bundle(session, settings)
        assert result["schema"]["current"] is False
        assert result["schema"]["expected_revision"] == expected_revision()
        assert result["catalog"] is None
