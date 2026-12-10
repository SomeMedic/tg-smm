"""PostgreSQL integrity DDL shared verbatim by metadata and frozen migrations.

The guards protect ordinary DML. A database owner can still disable triggers or
drop tables; deployment/database privileges remain the boundary for that power.
"""

from __future__ import annotations

from sqlalchemy import DDL, MetaData, event, text
from sqlalchemy.ext.asyncio import AsyncSession

INTEGRITY_DDL: tuple[str, ...] = (
    """
CREATE OR REPLACE FUNCTION tg_smm_audit_defaults() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.actor_id := COALESCE(NEW.actor_id, NULLIF(current_setting('tg_smm.actor_id', true), ''));
    NEW.correlation_id := COALESCE(
        NULLIF(btrim(NEW.correlation_id), ''),
        NULLIF(current_setting('tg_smm.correlation_id', true), ''),
        NULLIF(btrim(NEW.entity_id), ''),
        pg_catalog.gen_random_uuid()::text
    );
    RETURN NEW;
END;
$$
""",
    """
CREATE OR REPLACE FUNCTION tg_smm_capture_order_event() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    prior_state text;
    event_name text;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.state IS NOT DISTINCT FROM NEW.state THEN
            RETURN NEW;
        END IF;
        prior_state := OLD.state;
        event_name := 'STATE_CHANGED';
    ELSE
        prior_state := NULL;
        event_name := 'ORDER_CREATED';
    END IF;
    EXECUTE format(
        'INSERT INTO %I.order_events
         (id, created_at, order_id, actor_id, event_type, from_state, to_state, reason, correlation_id)
         VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)', TG_TABLE_SCHEMA
    ) USING pg_catalog.gen_random_uuid()::text, clock_timestamp(), NEW.id,
        NULLIF(current_setting('tg_smm.actor_id', true), ''), event_name, prior_state, NEW.state,
        COALESCE(NULLIF(current_setting('tg_smm.reason', true), ''), event_name),
        COALESCE(NULLIF(current_setting('tg_smm.correlation_id', true), ''), NEW.id);
    RETURN NEW;
END;
$$
""",
    """
CREATE OR REPLACE FUNCTION tg_smm_reject_history_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'tg_smm append-only: %', TG_TABLE_NAME USING ERRCODE = '23514';
END;
$$
""",
    "DROP TRIGGER IF EXISTS tg_smm_audit_defaults ON audit_events",
    "CREATE TRIGGER tg_smm_audit_defaults BEFORE INSERT ON audit_events FOR EACH ROW EXECUTE FUNCTION tg_smm_audit_defaults()",
    "DROP TRIGGER IF EXISTS tg_smm_order_history ON orders",
    "CREATE TRIGGER tg_smm_order_history AFTER INSERT OR UPDATE OF state ON orders FOR EACH ROW EXECUTE FUNCTION tg_smm_capture_order_event()",
    "DROP TRIGGER IF EXISTS tg_smm_order_history_immutable ON order_events",
    "CREATE TRIGGER tg_smm_order_history_immutable BEFORE UPDATE OR DELETE ON order_events FOR EACH ROW EXECUTE FUNCTION tg_smm_reject_history_mutation()",
    "DROP TRIGGER IF EXISTS tg_smm_order_history_no_truncate ON order_events",
    "CREATE TRIGGER tg_smm_order_history_no_truncate BEFORE TRUNCATE ON order_events FOR EACH STATEMENT EXECUTE FUNCTION tg_smm_reject_history_mutation()",
    "DROP TRIGGER IF EXISTS tg_smm_audit_immutable ON audit_events",
    "CREATE TRIGGER tg_smm_audit_immutable BEFORE UPDATE OR DELETE ON audit_events FOR EACH ROW EXECUTE FUNCTION tg_smm_reject_history_mutation()",
    "DROP TRIGGER IF EXISTS tg_smm_audit_no_truncate ON audit_events",
    "CREATE TRIGGER tg_smm_audit_no_truncate BEFORE TRUNCATE ON audit_events FOR EACH STATEMENT EXECUTE FUNCTION tg_smm_reject_history_mutation()",
)

# Valid before or after table removal; CASCADE removes only dependent triggers.
INTEGRITY_DOWN_DDL: tuple[str, ...] = (
    "DROP FUNCTION IF EXISTS tg_smm_capture_order_event() CASCADE",
    "DROP FUNCTION IF EXISTS tg_smm_reject_history_mutation() CASCADE",
    "DROP FUNCTION IF EXISTS tg_smm_audit_defaults() CASCADE",
)


def install_integrity(metadata: MetaData) -> None:
    """Install the same ordered statements after a complete metadata.create_all."""
    if metadata.info.get("tg_smm_integrity_installed"):
        return
    metadata.info["tg_smm_integrity_installed"] = True
    for statement in INTEGRITY_DDL:
        # SQLAlchemy DDL uses percent interpolation; exported SQL remains literal
        # PostgreSQL text so migrations can execute it directly statement by statement.
        event.listen(
            metadata,
            "after_create",
            DDL(statement.replace("%", "%%")).execute_if(dialect="postgresql"),
        )


async def set_audit_context(
    session: AsyncSession,
    *,
    actor_id: str | None = None,
    correlation_id: str | None = None,
    reason: str | None = None,
) -> None:
    """Set all three context fields for this transaction; None clears a field.

    Call before the state mutation/flush. Only identifiers and an explicit safe
    reason belong here; targets, request parameters, and evidence are excluded.
    """
    await session.execute(
        text(
            "SELECT set_config('tg_smm.actor_id', :actor, true), "
            "set_config('tg_smm.correlation_id', :correlation, true), "
            "set_config('tg_smm.reason', :reason, true)"
        ),
        {"actor": actor_id or "", "correlation": correlation_id or "", "reason": reason or ""},
    )
