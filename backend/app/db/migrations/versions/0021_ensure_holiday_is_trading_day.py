"""Ensure holiday_calendar.is_trading_day exists on every database backend.

Revision ID: 0021_holiday_trading_day_all_dialects
Revises: 0020_data_trust_symbol
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op

revision = "0021_holiday_trading_day_all_dialects"
down_revision = "0020_data_trust_symbol"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_columns = {
        column["name"] for column in inspector.get_columns("holiday_calendar")
    }

    # Revision 0011 added this field only on SQLite. PostgreSQL installations
    # therefore need the column added here; SQLite should not add it twice.
    if "is_trading_day" not in existing_columns:
        op.add_column(
            "holiday_calendar",
            sa.Column("is_trading_day", sa.Boolean(), nullable=True),
        )

    op.execute(
        sa.text(
            """
            UPDATE holiday_calendar
            SET is_trading_day = NOT is_trading_holiday
            WHERE is_trading_day IS NULL
            """
        )
    )

    inspector = sa.inspect(bind)
    column = next(
        (
            item
            for item in inspector.get_columns("holiday_calendar")
            if item["name"] == "is_trading_day"
        ),
        None,
    )
    if column is not None and column.get("nullable", True):
        op.alter_column(
            "holiday_calendar",
            "is_trading_day",
            existing_type=sa.Boolean(),
            nullable=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    # SQLite already received this column from revision 0011; this revision
    # only adds it on PostgreSQL and other backends where it was absent.
    if bind.dialect.name == "sqlite":
        return

    inspector = sa.inspect(bind)
    existing_columns = {
        column["name"] for column in inspector.get_columns("holiday_calendar")
    }
    if "is_trading_day" in existing_columns:
        op.drop_column("holiday_calendar", "is_trading_day")
