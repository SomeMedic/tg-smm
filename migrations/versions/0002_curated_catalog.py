"""Independent curated publication and fail-closed legacy intent classification."""

import json
from collections import Counter

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_REASON = "CATALOG_SCOPE_REQUIRED"
_HOLD_STATES = {"READY", "AWAITING_APPROVAL", "AWAITING_CONFIRMATION", "NEEDS_CONFIRMATION"}
_UNCERTAIN = {"SENDING", "UNKNOWN", "ACCEPTED", "ACCEPTED_AWAITING_CHARGE", "EXTERNAL_PENDING"}


def _audit(bind, action: str, entity_id: str | None, details: dict) -> None:
    bind.execute(
        sa.text("""
        INSERT INTO audit_events (id,created_at,action,entity_id,details)
        VALUES (gen_random_uuid()::text,clock_timestamp(),:action,:entity_id,CAST(:details AS jsonb))
    """),
        {"action": action, "entity_id": entity_id, "details": json.dumps(details)},
    )


def _aggregates(bind) -> dict:
    return {
        "operations": dict(
            bind.execute(
                sa.text("SELECT state,count(*) FROM provider_operations GROUP BY state")
            ).all()
        ),
        "orders": dict(
            bind.execute(sa.text("SELECT state,count(*) FROM orders GROUP BY state")).all()
        ),
        "reservations": [
            dict(row)
            for row in bind.execute(
                sa.text("""
            SELECT currency,state,count(*) AS count,sum(amount)::text AS amount
            FROM budget_reservations GROUP BY currency,state ORDER BY currency,state
        """)
            ).mappings()
        ],
        "financial_entries": [
            dict(row)
            for row in bind.execute(
                sa.text("""
            SELECT currency,kind,count(*) AS count,sum(amount)::text AS amount
            FROM financial_entries GROUP BY currency,kind ORDER BY currency,kind
        """)
            ).mappings()
        ],
    }


def classify_legacy(bind) -> dict:
    """Idempotent local-only cutover; reserves, attempts and external evidence are immutable.

    Application processes must be stopped before migration. This frozen helper
    is public only for isolated migration rehearsal; it does not depend on ORM.
    """
    before = _aggregates(bind)
    rows = list(
        bind.execute(
            sa.text("""
        SELECT p.id,p.order_id,p.action,p.state AS operation_state,p.consent,p.result,
               o.state AS order_state,o.external_id,o.origin,o.batch_id,o.snapshot,o.account_id,
               (SELECT count(*) FROM operation_attempts a WHERE a.operation_id=p.id) AS operation_attempt_count,
               (SELECT count(*) FROM operation_attempts a JOIN provider_operations x ON x.id=a.operation_id
                WHERE x.order_id=o.id) AS attempt_count,
               EXISTS(SELECT 1 FROM provider_operations x WHERE x.order_id=o.id
                      AND x.state IN ('SENDING','UNKNOWN','ACCEPTED')) AS external_operation_evidence,
               EXISTS(SELECT 1 FROM batch_items i WHERE i.order_id=o.id AND i.state<>'NEVER_SENT') AS item_evidence
        FROM provider_operations p JOIN orders o ON o.id=p.order_id
        WHERE p.action IN ('add','draft')
          AND NOT EXISTS(SELECT 1 FROM audit_events a
                         WHERE a.action='CATALOG_LEGACY_CLASSIFIED' AND a.entity_id=p.id)
        ORDER BY p.id
    """)
        ).mappings()
    )
    manifest = []
    for row in rows:
        snapshot, consent = row["snapshot"] or {}, row["consent"] or {}
        context = snapshot if row["action"] == "draft" else consent
        if context.get("catalog_policy_version") == 1 and context.get("catalog_scope") in (
            "CURATED",
            "FULL",
        ):
            continue
        operation_state, order_state = row["operation_state"], row["order_state"]
        reserves = [
            dict(reserve)
            for reserve in bind.execute(
                sa.text("""
            SELECT id,state,amount::text AS amount,currency,period_id,authorization_month,policy
            FROM budget_reservations WHERE operation_id=:id ORDER BY id
        """),
                {"id": row["id"]},
            ).mappings()
        ]
        draft = row["action"] == "draft" and operation_state == "DRAFT" and order_state == "DRAFT"
        hold = (
            row["action"] == "add"
            and operation_state in _HOLD_STATES
            and order_state in _HOLD_STATES
        )
        evidence = (
            row["external_id"] is not None
            or row["origin"] != "BOT"
            or row["attempt_count"] > 0
            or row["external_operation_evidence"]
            or row["item_evidence"]
            or operation_state in _UNCERTAIN
            or order_state in _UNCERTAIN
        )
        classification = (
            "DRAFT_SCOPE_REQUIRED"
            if draft and not evidence
            else "HOLD"
            if hold and not evidence
            else "PRESERVED"
        )
        reason = (
            _REASON
            if classification != "PRESERVED"
            else "EXTERNAL_EVIDENCE_OR_NONPURCHASABLE_STATE"
        )
        if classification != "PRESERVED":
            bind.execute(
                sa.text("SELECT set_config('tg_smm.reason', :reason, true)"), {"reason": _REASON}
            )
            bind.execute(
                sa.text("""
                UPDATE orders SET snapshot=snapshot || jsonb_build_object('catalog_hold_reason', CAST(:reason AS text)),
                    state=:state, version=version+:increment WHERE id=:id
            """),
                {
                    "reason": _REASON,
                    "state": "DRAFT" if draft else "AWAITING_CONFIRMATION",
                    "increment": 0 if draft else 1,
                    "id": row["order_id"],
                },
            )
            bind.execute(
                sa.text("""
                UPDATE provider_operations SET state=:state,claim_owner=NULL,lease_until=NULL,
                    result=result || jsonb_build_object('catalog_hold_reason', CAST(:reason AS text)),
                    version=version+:increment WHERE id=:id
            """),
                {
                    "reason": _REASON,
                    "state": "DRAFT" if draft else "NEEDS_CONFIRMATION",
                    "increment": 0 if draft else 1,
                    "id": row["id"],
                },
            )
            if row["batch_id"]:
                bind.execute(
                    sa.text("""
                    UPDATE batches SET state='PAUSED',
                        pause_reason=CASE WHEN pause_reason IN ('UNKNOWN','RESTORE_GAP') THEN pause_reason ELSE :reason END,
                        version=version+1
                    WHERE id=:id AND (state<>'PAUSED' OR pause_reason IS NULL)
                """),
                    {"id": row["batch_id"], "reason": _REASON},
                )
            if hold:
                bind.execute(
                    sa.text("""
                    UPDATE approval_requests SET status='SUPERSEDED'
                    WHERE status IN ('PENDING','APPROVED') AND
                        (order_id=:order_id OR (batch_id IS NOT NULL AND batch_id=:batch_id))
                """),
                    {"order_id": row["order_id"], "batch_id": row["batch_id"]},
                )
        item = {
            "operation_id": row["id"],
            "order_id": row["order_id"],
            "batch_id": row["batch_id"],
            "classification": classification,
            "reason": reason,
            "old_operation_state": operation_state,
            "new_operation_state": "NEEDS_CONFIRMATION"
            if classification == "HOLD"
            else operation_state,
            "old_order_state": order_state,
            "new_order_state": "AWAITING_CONFIRMATION" if classification == "HOLD" else order_state,
            "attempt_count": row["operation_attempt_count"],
            "order_attempt_count": row["attempt_count"],
            "account_id": row["account_id"],
            "catalog_policy_version": 1,
            "external_id_present": row["external_id"] is not None,
            "reservations": reserves,
        }
        _audit(bind, "CATALOG_LEGACY_CLASSIFIED", row["id"], item)
        manifest.append(item)
    result = {
        "policy_version": 1,
        "manifest": manifest,
        "counts": dict(Counter(item["classification"] for item in manifest)),
        "before": before,
        "after": _aggregates(bind),
    }
    if manifest:
        _audit(bind, "CATALOG_MIGRATION_SUMMARY", None, result)
    return result


def upgrade():
    op.add_column(
        "users", sa.Column("catalog_mode", sa.String(16), nullable=False, server_default="CURATED")
    )
    op.create_check_constraint(
        "ck_user_catalog_mode", "users", "catalog_mode IN ('CURATED','FULL')"
    )
    op.add_column(
        "catalog_services",
        sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "catalog_services",
        sa.Column("publication_revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_check_constraint(
        "ck_service_publication_revision", "catalog_services", "publication_revision >= 1"
    )
    classify_legacy(op.get_bind())


def downgrade():
    # Do this before any DDL. Reverting visible flags cannot erase domain history.
    op.execute("""
        DO $$ DECLARE domain_table text; populated boolean; BEGIN
            FOR domain_table IN SELECT tablename FROM pg_tables
                WHERE schemaname=current_schema() AND tablename <> 'alembic_version'
            LOOP
                EXECUTE format('SELECT EXISTS(SELECT 1 FROM %I.%I)', current_schema(), domain_table) INTO populated;
                IF populated THEN
                    RAISE EXCEPTION '0002 downgrade requires a completely empty pristine QA fixture' USING ERRCODE='23514';
                END IF;
            END LOOP;
        END $$
    """)
    op.drop_constraint("ck_service_publication_revision", "catalog_services", type_="check")
    op.drop_column("catalog_services", "publication_revision")
    op.drop_column("catalog_services", "published")
    op.drop_constraint("ck_user_catalog_mode", "users", type_="check")
    op.drop_column("users", "catalog_mode")
