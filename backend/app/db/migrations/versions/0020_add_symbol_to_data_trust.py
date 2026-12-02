"""Align persisted trust and feature metadata with the ORM models.

Revision ID: 0020_data_trust_symbol
Revises: 0019_research_validation_runs
Create Date: 2026-12-02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0020_data_trust_symbol"
down_revision = "0019_research_validation_runs"
branch_labels = None
depends_on = None

feature_json_type = sa.JSON().with_variant(
    postgresql.JSONB(astext_type=sa.Text()),
    "postgresql",
)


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

    # FeatureService persists both confidence and structured trust/event
    # metadata; these columns were missing from the existing features table.
    op.add_column(
        "features",
        sa.Column("confidence", sa.Float(), nullable=True),
    )
    op.add_column(
        "features",
        sa.Column("features_meta", feature_json_type, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("features", "features_meta")
    op.drop_column("features", "confidence")
    op.drop_column("data_trust", "symbol")
