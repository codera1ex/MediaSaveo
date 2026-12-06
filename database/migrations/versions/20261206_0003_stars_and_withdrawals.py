"""Add star_balance, referral verification fields, and star_withdrawals table.

Revision ID: 20261206_0003
Revises: 20261206_0002
Create Date: 2026-12-06 13:20:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_0003"
down_revision: str | None = "20261206_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("star_balance", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "referral_events",
        sa.Column("status", sa.String(length=24), nullable=False, server_default="verified"),
    )
    op.add_column(
        "referral_events",
        sa.Column("stars_awarded", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "referral_events",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "star_withdrawals",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("amount_stars", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
        sa.Column("reviewed_by_admin_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.telegram_user_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_star_withdrawals_user_id", "star_withdrawals", ["user_id"], unique=False)
    op.create_index("ix_star_withdrawals_status", "star_withdrawals", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_star_withdrawals_status", table_name="star_withdrawals")
    op.drop_index("ix_star_withdrawals_user_id", table_name="star_withdrawals")
    op.drop_table("star_withdrawals")
    op.drop_column("referral_events", "verified_at")
    op.drop_column("referral_events", "stars_awarded")
    op.drop_column("referral_events", "status")
    op.drop_column("users", "star_balance")
