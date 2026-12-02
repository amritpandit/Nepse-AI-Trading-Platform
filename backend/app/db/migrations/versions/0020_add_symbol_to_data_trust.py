"""Add the symbol field to persisted data-trust records.

Revision ID: 0020_data_trust_symbol
Revises: 0019_research_validation_runs
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op

revision = "0020_data_trust_symbol"
down_revision = "0019_research_validation_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Earlier schemas created data_trust without symbol, while the ORM model
    # and trust service require it. Add it nullable, backfill from the canonical
    # stock catalogue, then enforce the model's NOT NULL contract.
    op.add_column(
        "data_trust",
        sa.Column("symbol", sa.String(length=20), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE data_trust
            SET symbol = (
                SELECT stocks.symbol
                FROM stocks
                WHERE stocks.id = data_trust.stock_id
            )
            WHERE symbol IS NULL
            """
        )
    )

    bind = op.get_bind()
    unresolved = bind.execute(
        sa.text("SELECT COUNT(*) FROM data_trust WHERE symbol IS NULL")
    ).scalar_one()
    if unresolved:
        raise RuntimeError(
            "Cannot enforce data_trust.symbol NOT NULL: "
            f"{unresolved} rows have no matching stocks.symbol"
        )

    op.alter_column(
        "data_trust",
        "symbol",
        existing_type=sa.String(length=20),
        nullable=False,
    )


def downgrade() -> None:
    op.drop_column("data_trust", "symbol")
