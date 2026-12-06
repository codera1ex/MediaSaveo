"""Add DB check constraints for user balances, referrals, and star withdrawals.

Revision ID: 20261206_0005
Revises: 20261206_0004
Create Date: 2026-12-06 23:20:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261206_0005"
down_revision: str | None = "20261206_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_users_star_balance_nonneg", "users", "star_balance >= 0"
    )
    op.create_check_constraint(
        "ck_users_referral_count_nonneg", "users", "referral_count >= 0"
    )
    op.create_check_constraint(
        "ck_users_ref_bonus_nonneg", "users", "referral_bonus_quota >= 0"
    )
    op.create_check_constraint(
        "ck_referral_events_stars_nonneg", "referral_events", "stars_awarded >= 0"
    )
    op.create_check_constraint(
        "ck_referral_events_status",
        "referral_events",
        "status IN ('pending', 'verified')",
    )
    op.create_check_constraint(
        "ck_star_withdrawals_min_amount", "star_withdrawals", "amount_stars >= 15"
    )
    op.create_check_constraint(
        "ck_star_withdrawals_status",
        "star_withdrawals",
        "status IN ('pending', 'approved', 'rejected')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_star_withdrawals_status", "star_withdrawals", type_="check")
    op.drop_constraint("ck_star_withdrawals_min_amount", "star_withdrawals", type_="check")
    op.drop_constraint("ck_referral_events_status", "referral_events", type_="check")
    op.drop_constraint("ck_referral_events_stars_nonneg", "referral_events", type_="check")
    op.drop_constraint("ck_users_ref_bonus_nonneg", "users", type_="check")
    op.drop_constraint("ck_users_referral_count_nonneg", "users", type_="check")
    op.drop_constraint("ck_users_star_balance_nonneg", "users", type_="check")
