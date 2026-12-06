"""Async repository for Telegram user records."""

import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.models import ReferralEvent, User


def _generate_referral_code() -> str:
    return f"ref_{secrets.token_hex(4)}"


class UserRepository:
    """Data access for Telegram users."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def upsert_user(self, telegram_user_id: int, username: str | None = None) -> User:
        """Create or update a user's last_active_at timestamp."""
        async with self._session_factory() as session:
            user = await session.get(User, telegram_user_id)
            now = datetime.now(UTC)
            if user is None:
                user = User(
                    telegram_user_id=telegram_user_id,
                    username=username,
                    referral_code=_generate_referral_code(),
                    last_active_at=now,
                )
                session.add(user)
            else:
                if username is not None:
                    user.username = username
                if not user.referral_code:
                    user.referral_code = _generate_referral_code()
                user.last_active_at = now
            await session.commit()
            await session.refresh(user)
            return user

    async def get_user(self, telegram_user_id: int) -> User | None:
        """Fetch a user by Telegram ID."""
        async with self._session_factory() as session:
            stmt = select(User).where(User.telegram_user_id == telegram_user_id)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def count_users(self) -> int:
        """Return total number of registered users."""
        async with self._session_factory() as session:
            count = await session.scalar(select(func.count(User.telegram_user_id)))
            return int(count or 0)

    async def list_broadcast_user_ids(self) -> list[int]:
        """Return Telegram user IDs eligible for admin broadcast (non-banned)."""
        async with self._session_factory() as session:
            stmt = (
                select(User.telegram_user_id)
                .where(User.is_banned.is_(False))
                .order_by(User.created_at.asc())
            )
            result = await session.execute(stmt)
            return [int(uid) for uid in result.scalars().all()]

    async def get_user_by_username(self, username: str) -> User | None:
        """Fetch a user by Telegram username (case-insensitive, optional leading @)."""
        cleaned = username.strip().lstrip("@").lower()
        if not cleaned:
            return None
        async with self._session_factory() as session:
            stmt = select(User).where(func.lower(User.username) == cleaned)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def set_user_banned(self, telegram_user_id: int, banned: bool) -> User | None:
        """Update a user's ban status, returning None if the user does not exist."""
        async with self._session_factory() as session:
            user = await session.get(User, telegram_user_id)
            if user is None:
                return None
            user.is_banned = banned
            await session.commit()
            await session.refresh(user)
            return user

    async def set_user_max_concurrent_jobs(
        self,
        telegram_user_id: int,
        max_concurrent_jobs: int,
    ) -> User | None:
        """Update a user's concurrency limit, returning None if the user does not exist."""
        clamped = max(1, min(10, int(max_concurrent_jobs)))
        async with self._session_factory() as session:
            user = await session.get(User, telegram_user_id)
            if user is None:
                return None
            user.max_concurrent_jobs = clamped
            await session.commit()
            await session.refresh(user)
            return user

    async def list_recent_users(self, limit: int = 10) -> list[User]:
        """List most recently active users."""
        async with self._session_factory() as session:
            stmt = select(User).order_by(User.last_active_at.desc()).limit(limit)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_or_ensure_referral_code(self, telegram_user_id: int) -> str:
        """Return a user's referral_code, creating the user or code if missing."""
        async with self._session_factory() as session:
            user = await session.get(User, telegram_user_id)
            if user is None:
                code = _generate_referral_code()
                user = User(
                    telegram_user_id=telegram_user_id,
                    referral_code=code,
                )
                session.add(user)
                await session.commit()
                return code
            if not user.referral_code:
                user.referral_code = _generate_referral_code()
                await session.commit()
            return str(user.referral_code)

    async def attribute_referral(
        self,
        *,
        referred_user_id: int,
        referral_code: str,
    ) -> tuple[bool, str]:
        """Attribute a referral deep link once, blocking self-referrals and duplicates."""
        cleaned = referral_code.strip()
        if not cleaned or len(cleaned) > 32:
            return False, "invalid_code"

        async with self._session_factory() as session:
            referrer_stmt = select(User).where(User.referral_code == cleaned)
            referrer = (await session.execute(referrer_stmt)).scalar_one_or_none()
            if referrer is None:
                return False, "invalid_code"
            if referrer.telegram_user_id == referred_user_id:
                return False, "self_referral"

            referred = await session.get(User, referred_user_id)
            if referred is None:
                referred = User(
                    telegram_user_id=referred_user_id,
                    referral_code=_generate_referral_code(),
                )
                session.add(referred)
            elif referred.referred_by_user_id is not None:
                return False, "already_referred"

            existing_evt = await session.scalar(
                select(ReferralEvent.id).where(
                    ReferralEvent.referred_user_id == referred_user_id
                )
            )
            if existing_evt is not None:
                return False, "already_referred"

            referred.referred_by_user_id = referrer.telegram_user_id
            referrer.referral_count = int(referrer.referral_count or 0) + 1
            referrer.referral_bonus_quota = int(referrer.referral_bonus_quota or 0) + 1
            session.add(
                ReferralEvent(
                    referrer_user_id=referrer.telegram_user_id,
                    referred_user_id=referred_user_id,
                    referral_code=cleaned,
                )
            )
            await session.commit()
            return True, "attributed"

    async def get_referral_stats(self, telegram_user_id: int) -> dict[str, Any]:
        """Return referral_code, referral_count, referral_bonus_quota, and referred_by_user_id."""
        async with self._session_factory() as session:
            user = await session.get(User, telegram_user_id)
            if user is None:
                code = _generate_referral_code()
                user = User(telegram_user_id=telegram_user_id, referral_code=code)
                session.add(user)
                await session.commit()
                return {
                    "referral_code": code,
                    "referral_count": 0,
                    "referral_bonus_quota": 0,
                    "referred_by_user_id": None,
                }
            if not user.referral_code:
                user.referral_code = _generate_referral_code()
                await session.commit()
            return {
                "referral_code": str(user.referral_code),
                "referral_count": int(user.referral_count or 0),
                "referral_bonus_quota": int(user.referral_bonus_quota or 0),
                "referred_by_user_id": user.referred_by_user_id,
            }

    async def get_referral_bonus(self, telegram_user_id: int) -> int:
        """Return referral_bonus_quota for a user (0 if unset)."""
        async with self._session_factory() as session:
            val = await session.scalar(
                select(User.referral_bonus_quota).where(
                    User.telegram_user_id == telegram_user_id
                )
            )
            return int(val or 0)

    async def get_top_referrers(self, limit: int = 5) -> list[User]:
        """Return top users by referral_count."""
        async with self._session_factory() as session:
            stmt = (
                select(User)
                .where(User.referral_count > 0)
                .order_by(User.referral_count.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())
