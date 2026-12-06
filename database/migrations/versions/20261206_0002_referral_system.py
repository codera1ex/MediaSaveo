"""Add referral columns to users and create referral_events table.

Revision ID: 20261206_0002
Revises: 20261130_0001
Create Date: 2026-12-06 12:50:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_0002"
down_revision: str | None = "20261130_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("referral_code", sa.String(length=32), nullable=True))
    op.add_column("users", sa.Column("referred_by_user_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "users",
        sa.Column("referral_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "users",
        sa.Column("referral_bonus_quota", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_users_referral_code", "users", ["referral_code"], unique=True)
    op.create_index("ix_users_referred_by_user_id", "users", ["referred_by_user_id"], unique=False)
    op.create_foreign_key(
        "fk_users_referred_by_user_id",
        "users",
        "users",
        ["referred_by_user_id"],
        ["telegram_user_id"],
        ondelete="SET NULL",
    )

    op.create_table(
        "referral_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("referrer_user_id", sa.BigInteger(), nullable=False),
        sa.Column("referred_user_id", sa.BigInteger(), nullable=False),
        sa.Column("referral_code", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["referrer_user_id"],
            ["users.telegram_user_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["referred_user_id"],
            ["users.telegram_user_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("referred_user_id", name="uq_referral_events_referred_user_id"),
    )
    op.create_index(
        "ix_referral_events_referrer_user_id",
        "referral_events",
        ["referrer_user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_referral_events_referrer_user_id", table_name="referral_events")
    op.drop_table("referral_events")
    op.drop_constraint("fk_users_referred_by_user_id", "users", type_="foreignkey")
    op.drop_index("ix_users_referred_by_user_id", table_name="users")
    op.drop_index("ix_users_referral_code", table_name="users")
    op.drop_column("users", "referral_bonus_quota")
    op.drop_column("users", "referral_count")
    op.drop_column("users", "referred_by_user_id")
    op.drop_column("users", "referral_code")
