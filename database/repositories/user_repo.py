"""Async repository for Telegram user records."""

import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.models import GroupChat, ReferralEvent, StarWithdrawal, User

STARS_PER_REFERRAL = 2
MIN_WITHDRAW_STARS = 15


def _generate_referral_code() -> str:
    return f"ref_{secrets.token_hex(4)}"


class UserRepository:
    """Data access for Telegram users."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def upsert_user(self, telegram_user_id: int, username: str | None = None) -> User:
        """Create or update a user's last_active_at timestamp."""
        user, _ = await self.upsert_user_track_new(telegram_user_id, username=username)
        return user

    async def upsert_user_track_new(
        self,
        telegram_user_id: int,
        username: str | None = None,
    ) -> tuple[User, bool]:
        """Atomically create or update a user, returning (user, is_new_user)."""
        async with self._session_factory() as session:
            now = datetime.now(UTC)
            dialect_name = session.bind.dialect.name if session.bind is not None else ""
            created = False

            if dialect_name in {"postgresql", "sqlite"}:
                insert_fn = pg_insert if dialect_name == "postgresql" else sqlite_insert
                stmt = (
                    insert_fn(User)
                    .values(
                        telegram_user_id=telegram_user_id,
                        username=username,
                        referral_code=_generate_referral_code(),
                        last_active_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=[User.telegram_user_id])
                    .returning(User.telegram_user_id)
                )
                inserted_id = (await session.execute(stmt)).scalar_one_or_none()
                created = inserted_id is not None
                if not created:
                    upd_values: dict[str, Any] = {"last_active_at": now}
                    if username is not None:
                        upd_values["username"] = username
                    await session.execute(
                        update(User)
                        .where(User.telegram_user_id == telegram_user_id)
                        .values(**upd_values)
                    )
                await session.commit()
                user = await session.get(User, telegram_user_id)
                assert user is not None
                if not user.referral_code:
                    user.referral_code = _generate_referral_code()
                    await session.commit()
                    await session.refresh(user)
                return user, created

            user = await session.get(User, telegram_user_id)
            if user is None:
                created = True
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
            return user, created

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
        verify_now: bool = True,
    ) -> tuple[bool, str]:
        """Atomically attribute a referral once, blocking self-referrals and duplicates."""
        from sqlalchemy.exc import IntegrityError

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

            now = datetime.now(UTC)
            dialect_name = session.bind.dialect.name if session.bind is not None else ""
            if dialect_name in {"postgresql", "sqlite"}:
                insert_fn = pg_insert if dialect_name == "postgresql" else sqlite_insert
                await session.execute(
                    insert_fn(User)
                    .values(
                        telegram_user_id=referred_user_id,
                        referral_code=_generate_referral_code(),
                        last_active_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=[User.telegram_user_id])
                )

            upd_ref = (
                update(User)
                .where(
                    User.telegram_user_id == referred_user_id,
                    User.referred_by_user_id.is_(None),
                )
                .values(referred_by_user_id=referrer.telegram_user_id)
            )
            upd_res = await session.execute(upd_ref)
            if int(getattr(upd_res, "rowcount", 0) or 0) == 0:
                await session.rollback()
                return False, "already_referred"

            try:
                session.add(
                    ReferralEvent(
                        referrer_user_id=referrer.telegram_user_id,
                        referred_user_id=referred_user_id,
                        referral_code=cleaned,
                        status="verified" if verify_now else "pending",
                        stars_awarded=STARS_PER_REFERRAL if verify_now else 0,
                        verified_at=now if verify_now else None,
                    )
                )
                if verify_now:
                    await session.execute(
                        update(User)
                        .where(User.telegram_user_id == referrer.telegram_user_id)
                        .values(
                            referral_count=User.referral_count + 1,
                            referral_bonus_quota=User.referral_bonus_quota + 1,
                            star_balance=User.star_balance + STARS_PER_REFERRAL,
                        )
                    )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False, "already_referred"

            return True, ("attributed" if verify_now else "pending")

    async def complete_pending_referral(
        self,
        *,
        referred_user_id: int,
    ) -> tuple[bool, int | None, int]:
        """Atomically verify a pending referral after force-join and award 2 stars once."""
        async with self._session_factory() as session:
            now = datetime.now(UTC)
            upd_evt = (
                update(ReferralEvent)
                .where(
                    ReferralEvent.referred_user_id == referred_user_id,
                    ReferralEvent.status == "pending",
                )
                .values(
                    status="verified",
                    stars_awarded=STARS_PER_REFERRAL,
                    verified_at=now,
                )
            )
            res = await session.execute(upd_evt)
            if int(getattr(res, "rowcount", 0) or 0) == 0:
                await session.rollback()
                return False, None, 0

            evt = (
                await session.execute(
                    select(ReferralEvent).where(
                        ReferralEvent.referred_user_id == referred_user_id
                    )
                )
            ).scalar_one_or_none()
            if evt is None:
                await session.rollback()
                return False, None, 0

            await session.execute(
                update(User)
                .where(User.telegram_user_id == evt.referrer_user_id)
                .values(
                    referral_count=User.referral_count + 1,
                    referral_bonus_quota=User.referral_bonus_quota + 1,
                    star_balance=User.star_balance + STARS_PER_REFERRAL,
                )
            )
            await session.commit()
            return True, evt.referrer_user_id, STARS_PER_REFERRAL

    async def get_referral_stats(self, telegram_user_id: int) -> dict[str, Any]:
        """Return referral_code, counts, star_balance, and pending withdrawal count."""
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
                    "star_balance": 0,
                    "referred_by_user_id": None,
                    "pending_withdrawals": 0,
                }
            if not user.referral_code:
                user.referral_code = _generate_referral_code()
                await session.commit()
            pending_wd = await session.scalar(
                select(func.count(StarWithdrawal.id)).where(
                    StarWithdrawal.user_id == telegram_user_id,
                    StarWithdrawal.status == "pending",
                )
            )
            return {
                "referral_code": str(user.referral_code),
                "referral_count": int(user.referral_count or 0),
                "referral_bonus_quota": int(user.referral_bonus_quota or 0),
                "star_balance": int(user.star_balance or 0),
                "referred_by_user_id": user.referred_by_user_id,
                "pending_withdrawals": int(pending_wd or 0),
            }

    async def create_star_withdrawal(
        self,
        *,
        user_id: int,
        amount_stars: int | None = None,
    ) -> tuple[bool, str, StarWithdrawal | None]:
        """Atomically deduct stars and create a pending withdrawal request (min 15 stars)."""
        async with self._session_factory() as session:
            stmt = select(User).where(User.telegram_user_id == user_id)
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                stmt = stmt.with_for_update()
            user = (await session.execute(stmt)).scalar_one_or_none()
            if user is None:
                return False, "User record not found. Send /start first.", None
            balance = int(user.star_balance or 0)
            target = balance if amount_stars is None else int(amount_stars)
            if target < MIN_WITHDRAW_STARS:
                return (
                    False,
                    f"Minimum withdrawal is {MIN_WITHDRAW_STARS} stars (you have {balance}).",
                    None,
                )
            upd = (
                update(User)
                .where(User.telegram_user_id == user_id, User.star_balance >= target)
                .values(star_balance=User.star_balance - target)
            )
            res = await session.execute(upd)
            if int(getattr(res, "rowcount", 0) or 0) == 0:
                await session.rollback()
                fresh = await session.get(User, user_id)
                avail = int(fresh.star_balance or 0) if fresh else 0
                return (
                    False,
                    f"Insufficient stars: requested {target}, available {avail}.",
                    None,
                )
            wd = StarWithdrawal(user_id=user_id, amount_stars=target, status="pending")
            session.add(wd)
            await session.commit()
            await session.refresh(wd)
            return True, f"Withdrawal request #{wd.id} for {target} stars submitted.", wd

    async def list_user_withdrawals(self, user_id: int, limit: int = 5) -> list[StarWithdrawal]:
        """Return recent star withdrawal requests for a user."""
        async with self._session_factory() as session:
            stmt = (
                select(StarWithdrawal)
                .where(StarWithdrawal.user_id == user_id)
                .order_by(StarWithdrawal.created_at.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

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

    async def upsert_group_chat(
        self,
        *,
        chat_id: int,
        title: str | None = None,
        chat_type: str = "group",
        is_active: bool = True,
    ) -> GroupChat:
        """Create or update a tracked group/supergroup record."""
        async with self._session_factory() as session:
            grp = await session.get(GroupChat, chat_id)
            now = datetime.now(UTC)
            if grp is None:
                grp = GroupChat(
                    chat_id=chat_id,
                    title=title[:256] if title else None,
                    chat_type=chat_type[:32],
                    is_active=is_active,
                    joined_at=now,
                    last_active_at=now,
                )
                session.add(grp)
            else:
                if title:
                    grp.title = title[:256]
                if chat_type:
                    grp.chat_type = chat_type[:32]
                grp.is_active = is_active
                grp.last_active_at = now
            await session.commit()
            await session.refresh(grp)
            return grp

    async def mark_group_inactive(self, *, chat_id: int) -> bool:
        """Mark a group chat inactive when the bot is removed/kicked."""
        async with self._session_factory() as session:
            grp = await session.get(GroupChat, chat_id)
            if grp is None:
                return False
            grp.is_active = False
            grp.last_active_at = datetime.now(UTC)
            await session.commit()
            return True

    async def record_group_download(
        self,
        *,
        chat_id: int,
        title: str | None = None,
    ) -> None:
        """Increment persistent group download counters (total + UTC today)."""
        if chat_id >= 0:
            return
        async with self._session_factory() as session:
            now = datetime.now(UTC)
            today_utc = now.date()
            grp = await session.get(GroupChat, chat_id)
            if grp is None:
                grp = GroupChat(
                    chat_id=chat_id,
                    title=title[:256] if title else None,
                    chat_type="supergroup",
                    is_active=True,
                    total_downloads=1,
                    today_downloads=1,
                    last_download_date=today_utc,
                    joined_at=now,
                    last_active_at=now,
                )
                session.add(grp)
            else:
                if title:
                    grp.title = title[:256]
                grp.is_active = True
                grp.total_downloads = int(grp.total_downloads or 0) + 1
                if grp.last_download_date == today_utc:
                    grp.today_downloads = int(grp.today_downloads or 0) + 1
                else:
                    grp.today_downloads = 1
                    grp.last_download_date = today_utc
                grp.last_active_at = now
            await session.commit()

    async def list_active_group_ids(self) -> list[int]:
        """Return chat_ids of all active tracked groups for admin broadcast."""
        async with self._session_factory() as session:
            stmt = (
                select(GroupChat.chat_id)
                .where(GroupChat.is_active.is_(True))
                .order_by(GroupChat.joined_at.asc())
            )
            result = await session.execute(stmt)
            return [int(cid) for cid in result.scalars().all()]
