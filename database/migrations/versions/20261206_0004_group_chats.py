"""Add group_chats table for real joined group and download tracking.

Revision ID: 20261206_0004
Revises: 20261206_0003
Create Date: 2026-12-06 15:35:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_0004"
down_revision: str | None = "20261206_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "group_chats",
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.String(length=256), nullable=True),
        sa.Column("chat_type", sa.String(length=32), nullable=False, server_default="group"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("total_downloads", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("today_downloads", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_download_date", sa.Date(), nullable=True),
        sa.Column(
            "joined_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_active_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("chat_id"),
    )
    op.create_index("ix_group_chats_is_active", "group_chats", ["is_active"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_group_chats_is_active", table_name="group_chats")
    op.drop_table("group_chats")
