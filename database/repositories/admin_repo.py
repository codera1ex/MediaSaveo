"""Async repository for admin statistics, provider overrides, and immutable audit logs."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.models import AdminAuditLog, GroupChat, Job, MediaCache, ProviderRegistry, User
from database.repositories.job_repo import ACTIVE_JOB_STATUSES


class AdminRepository:
    """Data access for the Telegram Admin Control Center (ADM-01..05)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_stats_24h(self) -> dict[str, int]:
        """Return 24-hour job totals, DAU, group downloads, cache hits, and active job counts."""
        now = datetime.now(UTC)
        since = now - timedelta(hours=24)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        async with self._session_factory() as session:
            total_jobs = await session.scalar(
                select(func.count(Job.id)).where(Job.created_at >= since)
            )
            cache_hits = await session.scalar(
                select(func.count(Job.id)).where(Job.created_at >= since, Job.cache_hit.is_(True))
            )
            failed_jobs = await session.scalar(
                select(func.count(Job.id)).where(Job.created_at >= since, Job.status == "FAILED")
            )
            active_jobs = await session.scalar(
                select(func.count(Job.id)).where(Job.status.in_(ACTIVE_JOB_STATUSES))
            )
            cached_entries = await session.scalar(select(func.count(MediaCache.id)))
            total_users = await session.scalar(select(func.count(User.telegram_user_id)))
            dau_24h = await session.scalar(
                select(func.count(User.telegram_user_id)).where(User.last_active_at >= since)
            )
            completed_jobs = await session.scalar(
                select(func.count(Job.id)).where(Job.created_at >= since, Job.status == "COMPLETED")
            )
            total_groups_tracked = await session.scalar(
                select(func.count(GroupChat.chat_id)).where(GroupChat.is_active.is_(True))
            )
            active_groups_tracked = await session.scalar(
                select(func.count(GroupChat.chat_id)).where(
                    GroupChat.is_active.is_(True),
                    GroupChat.last_active_at >= since,
                )
            )
            tracked_group_dl_total = await session.scalar(
                select(func.coalesce(func.sum(GroupChat.total_downloads), 0))
            )
            tracked_group_dl_today = await session.scalar(
                select(func.coalesce(func.sum(GroupChat.today_downloads), 0)).where(
                    GroupChat.last_download_date == now.date()
                )
            )
            job_groups_extra = await session.scalar(
                select(func.count(func.distinct(Job.chat_id))).where(
                    Job.chat_id < 0,
                    ~Job.chat_id.in_(select(GroupChat.chat_id)),
                )
            )
            job_active_groups_extra = await session.scalar(
                select(func.count(func.distinct(Job.chat_id))).where(
                    Job.chat_id < 0,
                    Job.created_at >= since,
                    ~Job.chat_id.in_(select(GroupChat.chat_id)),
                )
            )
            job_group_dl_total = await session.scalar(
                select(func.count(Job.id)).where(Job.chat_id < 0, Job.status == "COMPLETED")
            )
            job_group_dl_today = await session.scalar(
                select(func.count(Job.id)).where(
                    Job.chat_id < 0,
                    Job.status == "COMPLETED",
                    Job.created_at >= today_start,
                )
            )
            return {
                "total_users": int(total_users or 0),
                "dau_24h": int(dau_24h or 0),
                "total_groups": int(total_groups_tracked or 0) + int(job_groups_extra or 0),
                "active_groups_24h": (
                    int(active_groups_tracked or 0) + int(job_active_groups_extra or 0)
                ),
                "total_group_downloads": max(
                    int(tracked_group_dl_total or 0),
                    int(job_group_dl_total or 0),
                ),
                "today_group_downloads": max(
                    int(tracked_group_dl_today or 0),
                    int(job_group_dl_today or 0),
                ),
                "total_jobs_24h": int(total_jobs or 0),
                "completed_jobs_24h": int(completed_jobs or 0),
                "cache_hits_24h": int(cache_hits or 0),
                "failed_jobs_24h": int(failed_jobs or 0),
                "active_jobs": int(active_jobs or 0),
                "cached_entries": int(cached_entries or 0),
            }

    async def backfill_groups_from_jobs(self) -> int:
        """Backfill missing group_chats rows from historical/active jobs (chat_id < 0)."""
        async with self._session_factory() as session:
            stmt = (
                select(
                    Job.chat_id,
                    func.count(Job.id).filter(Job.status == "COMPLETED"),
                )
                .where(
                    Job.chat_id < 0,
                    ~Job.chat_id.in_(select(GroupChat.chat_id)),
                )
                .group_by(Job.chat_id)
            )
            rows = (await session.execute(stmt)).all()
            if not rows:
                return 0
            now = datetime.now(UTC)
            for cid, completed_cnt in rows:
                session.add(
                    GroupChat(
                        chat_id=int(cid),
                        title=None,
                        chat_type="supergroup",
                        is_active=True,
                        total_downloads=int(completed_cnt or 0),
                        today_downloads=0,
                        joined_at=now,
                        last_active_at=now,
                    )
                )
            await session.commit()
            return len(rows)

    async def list_group_chats(self, *, limit: int = 15) -> list[GroupChat]:
        """Return tracked Telegram group/supergroup chats, backfilling from jobs first."""
        await self.backfill_groups_from_jobs()
        async with self._session_factory() as session:
            stmt = (
                select(GroupChat)
                .order_by(GroupChat.is_active.desc(), GroupChat.last_active_at.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def list_recent_errors(self, *, limit: int = 5) -> list[Job]:
        """Return recent failed jobs for /stats operator inspection."""
        async with self._session_factory() as session:
            stmt = (
                select(Job)
                .where(Job.status == "FAILED")
                .order_by(Job.created_at.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def list_active_jobs(self, *, limit: int = 10) -> list[Job]:
        """Return currently active jobs across all users."""
        async with self._session_factory() as session:
            stmt = (
                select(Job)
                .where(Job.status.in_(ACTIVE_JOB_STATUSES))
                .order_by(Job.created_at.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def set_provider_status(self, *, provider_id: str, status: str) -> None:
        """Persist provider enabled/disabled status override."""
        async with self._session_factory() as session:
            await session.execute(
                update(ProviderRegistry)
                .where(ProviderRegistry.provider_id == provider_id)
                .values(status=status, updated_at=datetime.now(UTC))
            )
            await session.commit()

    async def record_audit_log(
        self,
        *,
        admin_user_id: int,
        command: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Write an immutable audit log entry for an administrative action."""
        async with self._session_factory() as session:
            session.add(
                AdminAuditLog(
                    admin_user_id=admin_user_id,
                    command=command,
                    payload=payload or {},
                )
            )
            await session.commit()

    async def get_queue_summary(self) -> dict[str, int]:
        """Return counts of jobs grouped by canonical status."""
        async with self._session_factory() as session:
            stmt = select(Job.status, func.count(Job.id)).group_by(Job.status)
            result = await session.execute(stmt)
            counts = {str(status): int(cnt) for status, cnt in result.all()}
            return {
                "PENDING": counts.get("PENDING", 0),
                "DISCOVERING": counts.get("DISCOVERING", 0),
                "PROCESSING": counts.get("PROCESSING", 0),
                "FAILED": counts.get("FAILED", 0),
                "COMPLETED": counts.get("COMPLETED", 0),
            }

    async def list_failed_jobs(self, *, limit: int = 10) -> list[Job]:
        """Return most recent failed jobs."""
        async with self._session_factory() as session:
            stmt = (
                select(Job)
                .where(Job.status == "FAILED")
                .order_by(Job.updated_at.desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def clear_failed_jobs(self) -> int:
        """Delete failed job records safely, returning the number of removed rows."""
        from sqlalchemy import delete

        async with self._session_factory() as session:
            res = await session.execute(delete(Job).where(Job.status == "FAILED"))
            await session.commit()
            return int(getattr(res, "rowcount", 0) or 0)

    async def clear_stuck_jobs(self, *, older_than_minutes: int = 30) -> int:
        """Mark stale active jobs older than cutoff as FAILED so queues stay clean."""
        from datetime import UTC, datetime, timedelta

        from sqlalchemy import update

        cutoff = datetime.now(UTC) - timedelta(minutes=max(1, older_than_minutes))
        async with self._session_factory() as session:
            res = await session.execute(
                update(Job)
                .where(
                    Job.status.in_(["PENDING", "DISCOVERING", "PROCESSING"]),
                    Job.updated_at < cutoff,
                )
                .values(
                    status="FAILED",
                    error_code="ADMIN_CLEARED",
                    error_message="Cleared stale active job by admin",
                )
            )
            await session.commit()
            return int(getattr(res, "rowcount", 0) or 0)

    async def count_user_active_jobs(self, *, user_id: int) -> int:
        """Count active jobs for a specific user."""
        async with self._session_factory() as session:
            count = await session.scalar(
                select(func.count(Job.id)).where(
                    Job.user_id == user_id,
                    Job.status.in_(["PENDING", "DISCOVERING", "PROCESSING"]),
                )
            )
            return int(count or 0)

    async def get_referral_summary(self) -> dict[str, int]:
        """Return aggregate verified/pending referral counts and withdrawal totals."""
        from database.models import ReferralEvent, StarWithdrawal, User

        async with self._session_factory() as session:
            verified_referrals = await session.scalar(
                select(func.count(ReferralEvent.id)).where(ReferralEvent.status == "verified")
            )
            pending_referrals = await session.scalar(
                select(func.count(ReferralEvent.id)).where(ReferralEvent.status == "pending")
            )
            active_referrers = await session.scalar(
                select(func.count(User.telegram_user_id)).where(User.referral_count > 0)
            )
            total_stars = await session.scalar(
                select(func.coalesce(func.sum(User.star_balance), 0))
            )
            pending_wd = await session.scalar(
                select(func.count(StarWithdrawal.id)).where(StarWithdrawal.status == "pending")
            )
            return {
                "total_referrals": int(verified_referrals or 0),
                "pending_referrals": int(pending_referrals or 0),
                "active_referrers": int(active_referrers or 0),
                "total_star_balance": int(total_stars or 0),
                "pending_withdrawals": int(pending_wd or 0),
            }

    async def list_star_withdrawals(
        self,
        *,
        status: str | None = None,
        limit: int = 10,
    ) -> list[Any]:
        """List star withdrawal requests ordered by newest first."""
        from database.models import StarWithdrawal

        async with self._session_factory() as session:
            stmt = select(StarWithdrawal).order_by(StarWithdrawal.created_at.desc()).limit(limit)
            if status is not None:
                stmt = stmt.where(StarWithdrawal.status == status)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def resolve_star_withdrawal(
        self,
        *,
        withdrawal_id: int,
        approve: bool,
        admin_user_id: int,
    ) -> tuple[bool, Any]:
        """Atomically approve or reject a pending star withdrawal (refunding once on reject)."""
        from datetime import UTC, datetime

        from sqlalchemy import update

        from database.models import StarWithdrawal, User

        async with self._session_factory() as session:
            new_status = "approved" if approve else "rejected"
            upd_wd = (
                update(StarWithdrawal)
                .where(StarWithdrawal.id == withdrawal_id, StarWithdrawal.status == "pending")
                .values(
                    status=new_status,
                    reviewed_by_admin_id=admin_user_id,
                    reviewed_at=datetime.now(UTC),
                )
            )
            res = await session.execute(upd_wd)
            if int(getattr(res, "rowcount", 0) or 0) == 0:
                await session.rollback()
                wd = await session.get(StarWithdrawal, withdrawal_id)
                return False, wd

            wd = await session.get(StarWithdrawal, withdrawal_id)
            if wd is None:
                await session.rollback()
                return False, None

            if not approve:
                await session.execute(
                    update(User)
                    .where(User.telegram_user_id == wd.user_id)
                    .values(star_balance=User.star_balance + int(wd.amount_stars))
                )
            await session.commit()
            await session.refresh(wd)
            return True, wd
