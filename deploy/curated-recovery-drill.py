#!/usr/bin/env python3
"""Fresh synthetic recovery drill. Never reads the working bot's env or database.

Host requirements: Python >=3.11, Docker CLI and Compose >=2.24.4.
Only new projects are created. All resources are retained; nothing is deleted.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

DUMMY_TOKEN = "123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
DATABASE = "tg_smm_qa"
SEED = r"""
import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlparse
from sqlalchemy import select, func
from app.config import Settings
from app.infra.db.session import create_database
from app.infra.db.integrity import set_audit_context
from app.infra.db.models import (
    Approval, Audit, Batch, BatchItem, BudgetPeriod, CatalogService, Dialog,
    EmployeeLimit, FinancialEntry, Inbox, Operation, Order, Outbox,
    PollState, ProviderAccount, Reservation, User, utcnow,
)

async def main():
    settings = Settings()
    url = urlparse(settings.database_url)
    if settings.environment != "test" or not settings.read_only:
        raise RuntimeError("Synthetic seed requires test/read_only")
    if url.hostname != "db" or url.path != "/tg_smm_qa" or settings.provider_keys:
        raise RuntimeError("Synthetic seed refused unsafe database or credentials")
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as s:
            if await s.scalar(select(func.count()).select_from(User)):
                raise RuntimeError("Synthetic seed refuses a populated database")
            owner = User(telegram_id=10001, display_name="Synthetic QA owner", role="ADMIN", protected_owner=True, catalog_mode="FULL")
            employee = User(telegram_id=10002, display_name="Synthetic QA employee", role="EMPLOYEE")
            primary = ProviderAccount(provider="one_x_panel", account_ref="qa-primary", credential_fingerprint="a"*64, display_name="Synthetic primary", currency="USD", balance=Decimal("1000"))
            retired = ProviderAccount(provider="one_x_panel", account_ref="qa-retired", credential_fingerprint="b"*64, display_name="Synthetic retired", enabled=False, currency="RUB")
            s.add_all([owner, employee, primary, retired])
            await s.flush()
            await set_audit_context(s, actor_id=owner.id, correlation_id="qa-recovery-synthetic-seed", reason="Synthetic recovery drill only")
            s.add(Audit(action="QA_RECOVERY_BASELINE", details={"synthetic": True}))
            period = BudgetPeriod(user_id=employee.id, currency="USD", month="2026-12", timezone="Europe/Moscow", base=Decimal("100"))
            service = CatalogService(account_id=primary.id, external_id="17", name="Synthetic local name", service_type="Default", active=True, published=True, publication_revision=3, rate=Decimal("10"), currency="USD", minimum=1, maximum=100000, pricing_model="per_1000", raw={"name":"Synthetic panel name", "description":"Synthetic description", "_tg_smm_local":{"name":"Synthetic local name","description":"Synthetic custom description"}})
            batch = Batch(owner_id=employee.id, account_id=primary.id, creation_key="qa-recovery-batch", state="READY", consent={"synthetic":True})
            s.add_all([period, service, batch, EmployeeLimit(user_id=employee.id, currency="USD", amount=Decimal("100"))])
            await s.flush()
            states = ["DRAFT", "AWAITING_APPROVAL", "AWAITING_CONFIRMATION", "NEEDS_CONFIRMATION", "READY", "SENDING", "ACCEPTED"]
            orders = []
            for number, state in enumerate(states, 1):
                order = Order(owner_id=employee.id, account_id=primary.id, service_id=service.id, batch_id=batch.id, state=state, external_id="qa-accepted-7" if state=="ACCEPTED" else None, currency="USD", estimate=Decimal("5"), charge=Decimal("12.34") if state=="ACCEPTED" else None, snapshot={"synthetic":True,"name":"Original quote","account_version":1}, params={"link":"https://example.test/qa/"+str(number),"quantity":500})
                s.add(order)
                await s.flush()
                orders.append(order)
                operation = Operation(order_id=order.id, state=state, action="draft" if state=="DRAFT" else "add", idempotency_key="qa-recovery-"+str(number), fingerprint="c"*64, consent={"synthetic":True}, claim_owner="synthetic-old-worker" if state=="SENDING" else None, lease_until=utcnow()+timedelta(days=1) if state=="SENDING" else None)
                s.add(operation)
                await s.flush()
                s.add(BatchItem(batch_id=batch.id, item_no=number, source_ref="synthetic:"+str(number), order_id=order.id, state="SENT" if state in {"SENDING","ACCEPTED"} else "NEVER_SENT"))
                if state in {"READY","SENDING"}:
                    s.add(Reservation(owner_id=employee.id, operation_id=operation.id, period_id=period.id, currency="USD", amount=Decimal("5"), authorization_month="2026-12", policy="EMPLOYEE_LIMITED"))
            # Immutable history must preserve prior transitions, not only current rows.
            orders[0].state = "AWAITING_CONFIRMATION"
            await s.flush()
            orders[0].state = "DRAFT"
            await s.flush()
            charge = FinancialEntry(order_id=orders[-1].id, user_id=employee.id, period_id=period.id, kind="CHARGE", currency="USD", amount=Decimal("12.34"), economic_month="2026-12", dedup_key="qa-charge-usd", source={"synthetic":True})
            external = Order(account_id=retired.id, origin="EXTERNAL", state="ACCEPTED", external_id="qa-external-88", currency="RUB", charge=Decimal("100.09"), snapshot={"synthetic":True,"unassigned":True})
            s.add_all([charge, external])
            await s.flush()
            external_charge = FinancialEntry(order_id=external.id, kind="CHARGE", currency="RUB", amount=Decimal("100.09"), economic_month="2026-12", allocation_state="NOT_APPLICABLE", dedup_key="qa-charge-rub", source={"synthetic":True})
            s.add_all([external_charge, FinancialEntry(order_id=orders[-1].id, user_id=employee.id, period_id=period.id, kind="REFUND", currency="USD", amount=Decimal("2.34"), economic_month="2026-12", dedup_key="qa-refund-usd", original_id=charge.id, source={"synthetic":True})])
            await s.flush()
            s.add(FinancialEntry(order_id=external.id, kind="REFUND", currency="RUB", amount=Decimal("0.09"), economic_month="2026-12", allocation_state="NOT_APPLICABLE", dedup_key="qa-refund-rub", original_id=external_charge.id, source={"synthetic":True}))
            for number, status in enumerate(["PENDING","APPROVED"]):
                s.add(Approval(order_id=orders[number].id, fingerprint="d"*64, status=status, currency="USD", cap=Decimal("100"), period="2026-12", expires_at=utcnow()+timedelta(days=1)))
            s.add(Dialog(user_id=employee.id, step="PREVIEW", payload={"synthetic":True,"order_id":orders[0].id}, expires_at=utcnow()+timedelta(days=1)))
            for number, state in enumerate(["PENDING","NEEDS_REVIEW","PROCESSED"], 101):
                s.add(Inbox(bot_identity="123456789", update_id=number, actor=10002, payload={"update_id":number,"synthetic":True}, state=state, processed_at=utcnow() if state=="PROCESSED" else None))
            for number, state in enumerate(["PENDING","SENDING","SENT"]):
                s.add(Outbox(recipient=10002, event_key="qa-recovery-notice-"+str(number), payload={"text":"Synthetic QA notification","document_b64":"U3ludGhldGljIGZpeHR1cmU="}, state=state))
            s.add(PollState(bot_identity="123456789", next_offset=104, committed_at=utcnow()-timedelta(minutes=10)))
        print(json.dumps({"seeded":True,"orders":8,"mutable_intents":6,"synthetic_only":True}))
    finally:
        await engine.dispose()

asyncio.run(main())
"""

SNAPSHOT = r"""
import asyncio
import json
from urllib.parse import urlparse
from sqlalchemy import text
from app.config import Settings
from app.infra.db.session import create_database

TABLES = {
    "users":"id", "provider_accounts":"id", "catalog_services":"id",
    "employee_limits":"id", "budget_periods":"id", "batches":"id",
    "orders":"id", "batch_items":"id", "provider_operations":"id",
    "operation_attempts":"id", "budget_reservations":"id",
    "financial_entries":"id", "approval_requests":"id", "dialog_states":"user_id",
    "telegram_poll_state":"bot_identity", "telegram_update_inbox":"id",
    "notification_outbox":"id", "order_events":"id", "audit_events":"id",
}

async def main():
    settings = Settings()
    if not settings.read_only or urlparse(settings.database_url).path != "/tg_smm_qa":
        raise RuntimeError("Snapshot refused unsafe configuration")
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as s:
            await s.execute(text("SET TRANSACTION READ ONLY"))
            result = {}
            for table, key in TABLES.items():
                raw = await s.scalar(text(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY {key}), '[]'::jsonb)::text FROM {table} AS t"))
                result[table] = json.loads(raw, parse_float=str)
            result["schema_version"] = await s.scalar(text("SELECT version_num FROM alembic_version"))
            triggers = await s.scalar(text("SELECT COALESCE(jsonb_agg(jsonb_build_array(c.relname,t.tgname,t.tgenabled,pg_get_triggerdef(t.oid)) ORDER BY c.relname,t.tgname),'[]'::jsonb)::text FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid WHERE NOT t.tgisinternal AND c.relname IN ('orders','order_events','audit_events')"))
            result["history_triggers"] = json.loads(triggers)
            print(json.dumps(result, sort_keys=True))
    finally:
        await engine.dispose()

asyncio.run(main())
"""

IMMUTABILITY = r"""
import asyncio
import json
from urllib.parse import urlparse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from app.config import Settings
from app.infra.db.session import create_database

async def main():
    settings = Settings()
    if not settings.read_only or urlparse(settings.database_url).path != "/tg_smm_qa":
        raise RuntimeError("Immutability probe refused unsafe configuration")
    engine, _ = create_database(settings.database_url)
    results = []
    try:
        for table, field in [("order_events","reason"),("audit_events","outcome")]:
            queries = [
                ("UPDATE", f"UPDATE {table} SET {field}={field} WHERE id=(SELECT id FROM {table} LIMIT 1)"),
                ("DELETE", f"DELETE FROM {table} WHERE id=(SELECT id FROM {table} LIMIT 1)"),
                ("TRUNCATE", f"TRUNCATE {table}"),
            ]
            for operation, query in queries:
                try:
                    async with engine.begin() as connection:
                        await connection.execute(text(query))
                        # Even a broken trigger must not let a successful probe commit.
                        raise RuntimeError("Append-only guard failed: "+table+" "+operation)
                except DBAPIError as error:
                    sqlstate = getattr(error.orig, "sqlstate", None)
                    if sqlstate != "23514":
                        raise RuntimeError("Unexpected SQLSTATE from "+table+" "+operation) from None
                    results.append({"table":table,"operation":operation,"sqlstate":sqlstate})
        print(json.dumps(results))
    finally:
        await engine.dispose()

asyncio.run(main())
"""


class DrillError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise DrillError(message)


def decode_objects(output):
    decoder = json.JSONDecoder()
    remaining = output.lstrip()
    result = []
    while remaining.startswith("{"):
        value, end = decoder.raw_decode(remaining)
        result.append(value)
        remaining = remaining[end:].lstrip()
    return result


def self_check():
    for label, program in [("seed", SEED), ("snapshot", SNAPSHOT), ("immutability", IMMUTABILITY)]:
        compile(program, "<" + label + ">", "exec")
    print(json.dumps({"self_check": "PASS", "embedded_programs": 3, "docker_called": False}))


def without(rows, keys):
    return [{key: value for key, value in row.items() if key not in keys} for row in rows]


def preserved_subset(before, after, label):
    actual = {row["id"]: row for row in after}
    require(all(actual.get(row["id"]) == row for row in before), label + " changed existing rows")


def verify_restore(before, after):
    immutable = [
        "users",
        "provider_accounts",
        "catalog_services",
        "employee_limits",
        "budget_periods",
        "batch_items",
        "operation_attempts",
        "budget_reservations",
        "financial_entries",
        "telegram_poll_state",
        "history_triggers",
        "schema_version",
    ]
    for table in immutable:
        require(before[table] == after[table], "Preservation failed: " + table)
    for table, ignored in [
        ("orders", {"state"}),
        ("provider_operations", {"state", "claim_owner", "lease_until", "consent"}),
        ("batches", {"state", "pause_reason"}),
        ("approval_requests", {"status"}),
        ("telegram_update_inbox", {"state", "error", "processed_at"}),
        ("notification_outbox", {"state", "payload", "next_run_at"}),
    ]:
        require(
            without(before[table], ignored) == without(after[table], ignored),
            "Stable fields changed: " + table,
        )
    expected_operations = sorted(["RESTORED_QUARANTINE"] * 4 + ["UNKNOWN"] * 2 + ["ACCEPTED"])
    require(
        sorted(row["state"] for row in after["provider_operations"]) == expected_operations,
        "Unexpected operation quarantine",
    )
    require(
        sorted(row["state"] for row in after["orders"])
        == sorted(expected_operations + ["ACCEPTED"]),
        "Unexpected order quarantine",
    )
    for previous, current in zip(
        before["provider_operations"], after["provider_operations"], strict=True
    ):
        mutable = previous["state"] != "ACCEPTED"
        require(
            current["consent"]
            == {**previous["consent"], **({"restored_quarantine": True} if mutable else {})},
            "Consent quarantine mismatch",
        )
        require(
            current["claim_owner"] is None and current["lease_until"] is None, "Old claim survived"
        )
    require(
        len(after["batches"]) == 1
        and after["batches"][0]["state"] == "PAUSED"
        and after["batches"][0]["pause_reason"] == "RESTORE_GAP",
        "Batch not paused",
    )
    require(
        all(row["status"] == "EXPIRED_RECOVERY" for row in after["approval_requests"]),
        "Approval survived",
    )
    require(not after["dialog_states"], "Dialog survived")
    require(
        sorted(row["state"] for row in after["telegram_update_inbox"])
        == ["PROCESSED", "SKIPPED_RECOVERY", "SKIPPED_RECOVERY"],
        "Inbox replay not frozen",
    )
    require(
        sorted(row["state"] for row in after["notification_outbox"])
        == ["SENT", "SKIPPED", "SKIPPED"],
        "Outbox replay not frozen",
    )
    for previous, current in zip(
        before["notification_outbox"], after["notification_outbox"], strict=True
    ):
        expected = (
            previous["payload"]
            if previous["state"] == "SENT"
            else {key: value for key, value in previous["payload"].items() if key != "document_b64"}
        )
        require(current["payload"] == expected, "Old export payload was not quarantined")
    preserved_subset(before["order_events"], after["order_events"], "Order history")
    preserved_subset(before["audit_events"], after["audit_events"], "Audit history")
    require(
        len(after["order_events"]) == len(before["order_events"]) + 6,
        "Quarantine transition count differs",
    )
    require(
        all(row["reason"] and row["correlation_id"] for row in after["order_events"]),
        "Missing order history metadata",
    )
    require(
        all(row["outcome"] and row["correlation_id"] for row in after["audit_events"]),
        "Missing audit metadata",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image",
        default=os.environ.get("IMAGE"),
        help="Final QA image tag or digest; alternatively IMAGE",
    )
    parser.add_argument("--project-directory", default=str(Path.cwd()))
    parser.add_argument(
        "--self-check", action="store_true", help="Compile embedded programs without Docker/files"
    )
    args = parser.parse_args()
    if args.self_check:
        self_check()
        return 0
    if not args.image or any(char.isspace() for char in args.image):
        parser.error("pass --image or IMAGE for an existing final QA image")
    repo = Path(args.project_directory).resolve()
    require(
        (repo / "compose.yaml").is_file() and (repo / "deploy/compose.restore.yaml").is_file(),
        "Project directory lacks recovery Compose files",
    )
    os.umask(0o077)
    work = Path(tempfile.mkdtemp(prefix="tg-smm-qa-recovery-20261208-", dir="/tmp")).resolve()
    suffix = dt.datetime.now(dt.UTC).strftime("%Y%m%d%H%M%S") + "-" + uuid4().hex[:8]
    source, restored = "tg-smm-qa-" + suffix, "tg-smm-restore-qa-" + suffix
    env_file = work / "synthetic.env"
    # Keep only Docker CLI routing/runtime variables. No host application/Compose settings survive.
    env = {
        key: os.environ[key]
        for key in [
            "PATH",
            "HOME",
            "TMPDIR",
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_CONFIG",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "XDG_RUNTIME_DIR",
        ]
        if key in os.environ
    }
    env.update(TG_SMM_ENV_FILE=str(env_file), RECOVERY_MODE="read_only")
    report = {
        "status": "RUNNING",
        "started_at": dt.datetime.now(dt.UTC).isoformat(),
        "scope": "fresh isolated final-image recovery; synthetic data only",
        "source_project": source,
        "restored_project": restored,
        "working_directory": str(work),
        "requested_image": args.image,
        "live_provider_acceptance": False,
        "polling_started": False,
        "resources_deleted": False,
        "phases": [],
    }
    report_file = work / "report.json"

    def run(command, phase, *, program=None, expected=0, timeout=300):
        completed = subprocess.run(
            command,
            cwd=repo,
            env=env,
            input=program.encode() if program is not None else None,
            capture_output=True,
            timeout=timeout,
        )
        if completed.returncode != expected:
            # Preserve no potentially credential-bearing Docker/driver stderr in evidence.
            raise DrillError(f"{phase}: exit {completed.returncode}; expected {expected}")
        report["phases"].append({"phase": phase, "result": "PASS"})
        print(json.dumps({"phase": phase, "result": "PASS"}), flush=True)
        return completed.stdout.decode().strip()

    def compose(project):
        require(project in {source, restored}, "Refused unrelated project")
        return [
            "docker",
            "compose",
            "--project-directory",
            str(repo),
            "--env-file",
            str(env_file),
            "--project-name",
            project,
            "--file",
            str(repo / "compose.yaml"),
            "--file",
            str(repo / "deploy/compose.restore.yaml"),
        ]

    def python_in(project, program, label):
        return json.loads(
            run(
                compose(project) + ["run", "--rm", "--no-deps", "-T", "bot", "python", "-"],
                label,
                program=program,
            )
        )

    def guard_new(project):
        for command, label in [
            (["docker", "ps", "--all", "--quiet"], "container"),
            (["docker", "volume", "ls", "--quiet"], "volume"),
            (["docker", "network", "ls", "--quiet"], "network"),
        ]:
            require(
                not run(
                    command + ["--filter", "label=com.docker.compose.project=" + project],
                    project + " new " + label + " guard",
                ),
                "Project already owns resources: " + project,
            )

    def check_config(project, image_id):
        config = json.loads(
            run(compose(project) + ["config", "--format", "json"], project + " isolated config")
        )
        for name in ["bot", "migrate"]:
            service = config["services"][name]
            require(service["image"] == image_id, "Application image is not pinned")
            require(
                service["environment"]["RECOVERY_MODE"] == "read_only",
                "Missing external recovery mode",
            )
            require(service["environment"]["BOT_TOKEN"] == DUMMY_TOKEN, "Unexpected bot token")
            require(
                all(
                    not service["environment"].get(key)
                    for key in ["ONE_X_PANEL_KEY", "SOC_PROOF_KEY", "SMM_MAIN_KEY", "PRM4U_KEY"]
                ),
                "Unexpected panel credential",
            )
            url = urlparse(service["environment"]["DATABASE_URL"])
            require(url.hostname == "db" and url.path == "/" + DATABASE, "Refused non-QA database")
            require(
                all(
                    config["networks"][network].get("internal")
                    and not config["networks"][network].get("external")
                    for network in service["networks"]
                ),
                "Application can reach egress",
            )
        db = config["services"]["db"]
        require(not db.get("ports"), "QA database must not publish host ports")
        require(
            config["volumes"]["pgdata"]["name"] == project + "_pgdata"
            and not config["volumes"]["pgdata"].get("external"),
            "Refused shared volume",
        )
        require(
            all(
                mount.get("type") == "volume" and mount.get("source") == "pgdata"
                for mount in db["volumes"]
            ),
            "Unexpected database mount",
        )
        return config

    def network_proof(project, image_id):
        name = project + "-network-proof"
        code = "import json,os; print(json.dumps({'proof':'no polling, no HTTP','recovery_mode':os.environ.get('RECOVERY_MODE')}))"
        output = json.loads(
            run(
                compose(project)
                + ["run", "--no-deps", "-T", "--name", name, "bot", "python", "-c", code],
                project + " no-egress proof container",
            )
        )
        details = json.loads(run(["docker", "inspect", name], project + " inspect proof"))[0]
        require(
            details["Config"]["Labels"].get("com.docker.compose.project") == project,
            "Proof container ownership mismatch",
        )
        require(
            details["Image"] == image_id and details["Config"]["Cmd"][:2] == ["python", "-c"],
            "Unexpected image or polling process",
        )
        attached = list(details["NetworkSettings"]["Networks"])
        require(bool(attached), "Proof has no inspectable network")
        networks = json.loads(
            run(["docker", "network", "inspect", *attached], project + " actual network inspection")
        )
        require(
            all(
                network["Internal"]
                and network["Labels"].get("com.docker.compose.project") == project
                for network in networks
            ),
            "Actual network permits egress or belongs elsewhere",
        )
        require(output["recovery_mode"] == "read_only", "Proof recovery mode differs")
        return {
            "container": name,
            "image_id": details["Image"],
            "networks": attached,
            "egress_networks": 0,
            "polling_started": False,
            "status": details["State"]["Status"],
        }

    try:
        image_id = json.loads(
            run(["docker", "image", "inspect", args.image], "existing final image")
        )[0]["Id"]
        env["TG_SMM_IMAGE"] = image_id
        password = secrets.token_hex(24)
        config_lines = {
            "TG_SMM_IMAGE": image_id,
            "POSTGRES_USER": "tg_smm_qa",
            "POSTGRES_PASSWORD": password,
            "POSTGRES_DB": DATABASE,
            "DATABASE_URL": f"postgresql+asyncpg://tg_smm_qa:{password}@db:5432/{DATABASE}",
            "BOT_TOKEN": DUMMY_TOKEN,
            "ADMIN_IDS": "[10001]",
            "ENVIRONMENT": "test",
            "RECOVERY_MODE": "read_only",
            "REPORT_TIMEZONE": "Europe/Moscow",
            "ONE_X_PANEL_KEY": "",
            "SOC_PROOF_KEY": "",
            "SMM_MAIN_KEY": "",
            "PRM4U_KEY": "",
        }
        env_file.write_text(
            "\n".join(key + "=" + value for key, value in config_lines.items()) + "\n"
        )
        env_file.chmod(0o600)
        report["application_image"] = image_id
        report["synthetic_env_file"] = str(env_file)
        for project in [source, restored]:
            guard_new(project)
            check_config(project, image_id)
        run(
            compose(source) + ["up", "--detach", "--wait", "--wait-timeout", "90", "db"],
            "new synthetic source database",
        )
        run(
            compose(source) + ["run", "--rm", "--no-deps", "migrate"], "source immutable migrations"
        )
        require(
            "No new upgrade operations detected."
            in run(
                compose(source) + ["run", "--rm", "--no-deps", "bot", "alembic", "check"],
                "source metadata zero diff",
            ),
            "Source metadata differs",
        )
        report["source_network"] = network_proof(source, image_id)
        report["seed"] = python_in(source, SEED, "synthetic finance/history fixtures")
        before = python_in(source, SNAPSHOT, "source immutable snapshot")
        report["source_immutability"] = python_in(source, IMMUTABILITY, "source append-only guards")
        source_health = json.loads(
            run(
                compose(source) + ["run", "--rm", "--no-deps", "bot", "tg-smm", "health"],
                "source database health",
            )
        )
        require(source_health["healthy"], "Source database health failed")
        runtime_health = json.loads(
            run(
                compose(source)
                + ["run", "--rm", "--no-deps", "bot", "tg-smm", "health", "--require-runtime"],
                "no polling heartbeat accepted",
                expected=1,
            )
        )
        require(
            not runtime_health["healthy"]
            and runtime_health["checks"]["polling_heartbeat_fresh"] is False,
            "Stopped runtime reported healthy",
        )
        backup = json.loads(
            run(
                [
                    sys.executable,
                    str(repo / "deploy/backup.py"),
                    "create",
                    "--project-directory",
                    str(repo),
                    "--env-file",
                    str(env_file),
                    "--project",
                    source,
                    "--backup-directory",
                    str(work / "backups"),
                    "--min-free-bytes",
                    "0",
                ],
                "fresh verified pg_dump",
                timeout=600,
            )
        )
        run(
            [
                sys.executable,
                str(repo / "deploy/backup.py"),
                "verify",
                "--backup-directory",
                backup["backup"],
            ],
            "backup manifest checksum",
        )
        output = run(
            [
                sys.executable,
                str(repo / "deploy/restore-check.py"),
                backup["backup"],
                "--project-directory",
                str(repo),
                "--env-file",
                str(env_file),
                "--project",
                restored,
            ],
            "fresh isolated restore-check",
            timeout=600,
        )
        objects = decode_objects(output)
        require(len(objects) == 4, "Unexpected restore-check output")
        frozen, health, acceptance, recovery = objects
        require(
            frozen["frozen"] == 6
            and frozen["quarantined_updates"] == 2
            and frozen["writes_enabled"] is False,
            "Incorrect recovery freeze summary",
        )
        require(health["healthy"] and acceptance["healthy"], "Restored health/acceptance failed")
        require(
            recovery["egress_networks"] == 0 and recovery["polling_started"] is False,
            "Restore allowed external activity",
        )
        after = python_in(restored, SNAPSHOT, "restored immutable snapshot")
        verify_restore(before, after)
        report["restored_network"] = network_proof(restored, image_id)
        report["restored_immutability"] = python_in(
            restored, IMMUTABILITY, "restored append-only guards"
        )
        second = json.loads(
            run(
                compose(restored)
                + [
                    "run",
                    "--rm",
                    "--no-deps",
                    "bot",
                    "tg-smm",
                    "freeze-restored",
                    "--confirm-recovery",
                ],
                "repeat freeze",
            )
        )
        require(
            second["frozen"] == 0 and second["quarantined_updates"] == 0, "Freeze is not idempotent"
        )
        after_repeat = python_in(restored, SNAPSHOT, "repeat-freeze snapshot")
        for key in after:
            if key != "audit_events":
                require(after[key] == after_repeat[key], "Repeat freeze changed " + key)
        preserved_subset(after["audit_events"], after_repeat["audit_events"], "Repeat audit")
        added_audit = [
            row
            for row in after_repeat["audit_events"]
            if row["id"] not in {old["id"] for old in after["audit_events"]}
        ]
        require(
            len(added_audit) == 1
            and added_audit[0]["action"] == "RESTORE_FROZEN"
            and added_audit[0]["details"]["count"] == 0,
            "Unexpected repeat audit",
        )
        require(
            "No new upgrade operations detected."
            in run(
                compose(restored) + ["run", "--rm", "--no-deps", "bot", "alembic", "check"],
                "restored metadata zero diff",
            ),
            "Restored metadata differs",
        )
        report.update(
            status="PASS",
            backup=backup,
            restore=recovery,
            freeze=frozen,
            freeze_repeat=second,
            source_health=source_health,
            runtime_health=runtime_health,
            restored_health=health,
            restored_acceptance=acceptance,
            before=before,
            after=after,
            after_repeat=after_repeat,
            invariant_comparison="PASS",
            freeze_idempotent=True,
            polling_state_unchanged=True,
            egress_networks=0,
        )
    except Exception as error:
        report.update(
            status="FAIL",
            error_type=type(error).__name__,
            error=str(error)
            if isinstance(error, DrillError)
            else "Unexpected error; no unredacted driver output retained",
        )
    finally:
        report["completed_at"] = dt.datetime.now(dt.UTC).isoformat()
        report["retained_projects"] = [source, restored]
        report["helper_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        report_file.write_text(json.dumps(report, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "status": report["status"],
                    "report": str(report_file),
                    "source_project": source,
                    "restored_project": restored,
                    "resources_retained": True,
                }
            ),
            flush=True,
        )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
