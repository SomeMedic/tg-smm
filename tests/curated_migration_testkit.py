"""Disposable PostgreSQL databases and frozen-0001 data for migration acceptance.

No current ORM model creates or seeds this schema: Alembic's real env.py builds
0001, and Core reflection supplies its precise historical columns.
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import MetaData, Table, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
HOLD_REASON = "CATALOG_SCOPE_REQUIRED"


@dataclass
class MigrationDatabase:
    url: str
    engine: AsyncEngine

    async def alembic(self, *arguments: str, succeeds: bool = True) -> str:
        environment = dict(os.environ, DATABASE_URL=self.url, ENVIRONMENT="test")
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "alembic.ini"),
            *arguments,
            cwd=ROOT,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=45)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        output = stdout.decode()
        assert (process.returncode == 0) is succeeds, output
        return output

    async def snapshot(self) -> dict[str, list[dict]]:
        async with self.engine.connect() as connection:
            tables = await reflected_tables(connection)
            return {
                name: sorted(
                    [dict(row) for row in (await connection.execute(select(table))).mappings()],
                    key=lambda row: repr(sorted(row.items())),
                )
                for name, table in sorted(tables.items())
            }


async def reflected_tables(connection: AsyncConnection) -> dict[str, Table]:
    metadata = MetaData()
    await connection.run_sync(metadata.reflect, schema="public")
    return {table.name: table for table in metadata.tables.values()}


async def row(connection: AsyncConnection, table: Table, **values) -> str:
    if "id" in table.c and "id" not in values:
        values["id"] = str(uuid4())
    if "created_at" in table.c:
        values.setdefault("created_at", NOW)
    await connection.execute(insert(table).values(**values))
    return values.get("id", "")


async def seed_legacy(database: MigrationDatabase) -> dict:
    """Include genuine unsent, inflight, terminal, and contradictory evidence.

    A READY row with Attempt/external_id deliberately tests conservative
    classification; its queue label cannot prove that a purchase was unsent.
    """
    async with database.engine.begin() as connection:
        tables = await reflected_tables(connection)
        admin = await row(
            connection,
            tables["users"],
            telegram_id=101,
            display_name="Legacy admin",
            role="ADMIN",
            active=True,
            protected_owner=True,
            version=7,
        )
        owner = await row(
            connection,
            tables["users"],
            telegram_id=102,
            display_name="Legacy employee",
            role="EMPLOYEE",
            active=True,
            protected_owner=False,
            version=3,
        )
        account = await row(
            connection,
            tables["provider_accounts"],
            provider="one_x_panel",
            account_ref="qa-migration-only",
            credential_fingerprint="7" * 64,
            display_name="Legacy panel",
            enabled=True,
            version=11,
            connection_state="CONNECTED",
            balance=Decimal("10000.123456789012"),
            currency="USD",
            capabilities={"cancel": True, "refill": True},
        )
        service = await row(
            connection,
            tables["catalog_services"],
            account_id=account,
            external_id="00017",
            name="Panel name",
            category="Historical category",
            service_type="Default",
            active=True,
            available=True,
            rate=Decimal("10.552700000000"),
            currency="USD",
            minimum=10,
            maximum=100000,
            pricing_model="per_1000",
            schema={"fields": ["link", "quantity"]},
            refill=True,
            cancel=True,
            raw={
                "service": "00017",
                "_tg_smm_local": {
                    "name": "Свое имя <>&",
                    "description": "Историческое описание | без потерь",
                },
            },
            version=5,
            observed_at=NOW,
        )
        periods = {}
        for currency in ("USD", "RUB"):
            periods[currency] = await row(
                connection,
                tables["budget_periods"],
                user_id=owner,
                currency=currency,
                month="2026-12",
                timezone="Europe/Moscow",
                base=Decimal("1000.000000000001"),
                increases=Decimal("10.5"),
            )
            await row(
                connection,
                tables["employee_limits"],
                user_id=owner,
                currency=currency,
                amount=Decimal("1000.000000000001"),
            )
        batch = await row(
            connection,
            tables["batches"],
            creation_key="legacy-partial-batch",
            owner_id=owner,
            account_id=account,
            state="RUNNING",
            fingerprint="b" * 64,
            consent={"rows": [1, 2, 3], "currency": "USD", "legacy": True},
            consent_expires_at=NOW + timedelta(days=1),
            version=4,
        )
        unknown_batch = await row(
            connection,
            tables["batches"],
            creation_key="legacy-unknown-paused-batch",
            owner_id=owner,
            account_id=account,
            state="PAUSED",
            pause_reason="UNKNOWN",
            fingerprint="c" * 64,
            consent={"legacy": True},
            version=2,
        )
        cases = {
            "draft": ("DRAFT", "DRAFT", "draft", False, None, False),
            "ready": ("READY", "READY", "add", False, None, False),
            "approval": ("AWAITING_APPROVAL", "AWAITING_APPROVAL", "add", False, None, False),
            "confirmation": (
                "AWAITING_CONFIRMATION",
                "AWAITING_CONFIRMATION",
                "add",
                False,
                None,
                False,
            ),
            "needs_confirmation": (
                "AWAITING_CONFIRMATION",
                "NEEDS_CONFIRMATION",
                "add",
                False,
                None,
                False,
            ),
            "sending": ("SENDING", "SENDING", "add", True, None, False),
            "unknown": ("UNKNOWN", "UNKNOWN", "add", True, None, False),
            "accepted": ("ACCEPTED", "ACCEPTED", "add", True, "panel-accepted", False),
            "awaiting_charge": (
                "ACCEPTED_AWAITING_CHARGE",
                "ACCEPTED",
                "add",
                True,
                "panel-no-charge",
                False,
            ),
            "terminal": ("REJECTED", "REJECTED", "add", False, None, False),
            "attempt_evidence": ("READY", "READY", "add", True, None, False),
            "external_evidence": ("READY", "READY", "add", False, "panel-contradiction", False),
            "scoped_control": ("READY", "READY", "add", False, None, True),
            "cancel_control": ("ACCEPTED", "READY", "cancel", False, "panel-cancel", False),
            "unknown_pause_remainder": ("READY", "READY", "add", False, None, False),
            "admin_ready": ("READY", "READY", "add", False, None, False),
            "sibling_attempt": ("READY", "READY", "add", False, None, False),
            "item_evidence": ("READY", "READY", "add", False, None, False),
        }
        identities = {}
        batch_cases = {"ready", "sending", "unknown", "accepted", "terminal", "item_evidence"}
        for item_no, (name, case) in enumerate(cases.items(), 1):
            order_state, operation_state, action, attempted, external_id, scoped = case
            currency = "USD" if item_no % 2 else "RUB"
            order_owner = admin if name == "admin_ready" else owner
            policy = "ADMIN_EXEMPT" if name == "admin_ready" else "EMPLOYEE_LIMITED"
            batch_id = (
                batch
                if name in batch_cases
                else unknown_batch
                if name == "unknown_pause_remainder"
                else None
            )
            snapshot: dict[str, object] = {
                "name": "Historical purchase",
                "external_id": "00017",
                "rate": "10.5527",
            }
            if scoped:
                snapshot.update(catalog_scope="FULL", catalog_policy_version=1)
            order_id = await row(
                connection,
                tables["orders"],
                public_number=f"LEGACY{item_no:06}",
                owner_id=order_owner,
                account_id=account,
                service_id=service,
                batch_id=batch_id,
                origin="BOT",
                external_id=external_id,
                snapshot=snapshot,
                params={"link": f"https://example.test/legacy/{item_no}", "quantity": 100},
                state=order_state,
                money_state="RESERVED" if action == "add" else "NONE",
                estimate=Decimal("1.055270000000"),
                currency=currency,
                authorization_month="2026-12",
                budget_policy=policy,
                version=6,
            )
            consent = {"actor": order_owner, "snapshot": dict(snapshot), "legacy": True}
            if scoped:
                consent.update(catalog_scope="FULL", catalog_policy_version=1)
            operation_id = await row(
                connection,
                tables["provider_operations"],
                order_id=order_id,
                action=action,
                state=operation_state,
                idempotency_key=f"legacy:{name}",
                fingerprint="f" * 64,
                consent=consent,
                consent_expires_at=NOW + timedelta(days=1),
                fencing_token=2 if attempted else 0,
                version=9,
                result={"legacy_evidence": name},
                next_run_at=NOW,
            )
            if action == "add" and name != "approval":
                await row(
                    connection,
                    tables["budget_reservations"],
                    owner_id=order_owner,
                    operation_id=operation_id,
                    period_id=None if policy == "ADMIN_EXEMPT" else periods[currency],
                    currency=currency,
                    authorization_month="2026-12",
                    policy=policy,
                    amount=Decimal("1.055270000001"),
                    state="SETTLED" if name in {"accepted", "terminal"} else "ACTIVE",
                    reason="historical reason",
                    risk_accepted=False,
                )
            if attempted:
                await row(
                    connection,
                    tables["operation_attempts"],
                    operation_id=operation_id,
                    fencing_token=2,
                    authorized_at=NOW,
                    finished_at=NOW if name == "accepted" else None,
                    outcome="ACCEPTED" if name == "accepted" else None,
                    evidence={"legacy_attempt": name},
                )
            if name == "sibling_attempt":
                previous_operation = await row(
                    connection,
                    tables["provider_operations"],
                    order_id=order_id,
                    action="add",
                    state="SUPERSEDED",
                    idempotency_key="legacy:previous-attempt",
                    fingerprint="d" * 64,
                    consent={"legacy": True},
                    fencing_token=1,
                    version=2,
                    result={},
                    next_run_at=NOW,
                )
                await row(
                    connection,
                    tables["operation_attempts"],
                    operation_id=previous_operation,
                    fencing_token=1,
                    authorized_at=NOW,
                    evidence={"previous_operation": True},
                )
            if batch_id:
                await row(
                    connection,
                    tables["batch_items"],
                    batch_id=batch_id,
                    item_no=item_no,
                    source_ref=f"legacy.csv:{item_no}",
                    payload={"service_id": "00017", "target": f"target-{item_no}", "quantity": 100},
                    order_id=order_id,
                    state="NEVER_SENT"
                    if name in {"ready", "unknown_pause_remainder"}
                    else "ACCEPTED"
                    if name == "item_evidence"
                    else operation_state,
                )
            identities[name] = {"order": order_id, "operation": operation_id}
        approval_order = identities["approval"]["order"]
        await row(
            connection,
            tables["approval_requests"],
            order_id=approval_order,
            fingerprint="a" * 64,
            kind="ONE_OFF",
            status="PENDING",
            currency="RUB",
            cap=Decimal("100"),
            consumed=Decimal("0"),
            period="2026-12",
            expires_at=NOW + timedelta(days=1),
        )
        charge_id = await row(
            connection,
            tables["financial_entries"],
            order_id=identities["accepted"]["order"],
            user_id=owner,
            period_id=periods["USD"],
            kind="CHARGE",
            amount=Decimal("1.012345678901"),
            currency="USD",
            economic_month="2026-12",
            economic_at=NOW,
            allocation_state="ALLOCATED",
            source={"legacy": "statement"},
            dedup_key="legacy-charge",
        )
        await row(
            connection,
            tables["financial_entries"],
            order_id=identities["accepted"]["order"],
            user_id=owner,
            period_id=periods["USD"],
            kind="REFUND",
            amount=Decimal("0.000000000001"),
            currency="USD",
            economic_month="2026-12",
            economic_at=NOW,
            allocation_state="ALLOCATED",
            source={"legacy": "partial refund"},
            dedup_key="legacy-refund",
            original_id=charge_id,
        )
        await row(
            connection,
            tables["audit_events"],
            actor_id=admin,
            action="LEGACY_AUDIT_SENTINEL",
            entity_id=service,
            outcome="RECORDED",
            correlation_id="legacy-audit-correlation",
            details={"local_text_changed": True},
        )
        await row(
            connection,
            tables["dialog_states"],
            user_id=owner,
            step="legacy_preview",
            payload={"order_id": identities["draft"]["order"]},
            version=2,
            expires_at=NOW + timedelta(hours=1),
        )
        return dict(
            admin=admin,
            owner=owner,
            account=account,
            service=service,
            batch=batch,
            unknown_batch=unknown_batch,
            **identities,
        )


def keyed(rows: list[dict]) -> dict[str, dict]:
    return {row["id"]: row for row in rows}
