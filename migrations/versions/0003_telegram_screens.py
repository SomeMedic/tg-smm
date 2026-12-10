"""Keep active Telegram screens independently from temporary order forms."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "telegram_screens",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("bot_identity", sa.String(64), nullable=False),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("context", postgresql.JSONB(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("revision >= 1", name="ck_telegram_screen_revision"),
        sa.CheckConstraint(
            "message_id IS NULL OR message_id > 0", name="ck_telegram_screen_message"
        ),
    )


def downgrade():
    # A populated screen can carry an unfinished status-refresh job. Do not lose
    # it via an automatic downgrade; reset it deliberately before this DDL.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM telegram_screens) THEN
                RAISE EXCEPTION '0003 downgrade requires empty Telegram screen state' USING ERRCODE='23514';
            END IF;
        END $$
    """)
    op.drop_table("telegram_screens")
