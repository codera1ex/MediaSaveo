"""Async repository for admin statistics, provider overrides, and immutable audit logs."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.models import AdminAuditLog, Job, MediaCache, ProviderRegistry, User
from database.repositories.job_repo import ACTIVE_JOB_STATUSES


class AdminRepository:
    """Data access for the Telegram Admin Control Center (ADM-01..05)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_stats_24h(self) -> dict[str, int]:
        """Return 24-hour job totals, cache hits, and active job counts."""
        since = datetime.now(UTC) - timedelta(hours=24)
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
            completed_jobs = await session.scalar(
                select(func.count(Job.id)).where(Job.created_at >= since, Job.status == "COMPLETED")
            )
            return {
                "total_users": int(total_users or 0),
                "total_jobs_24h": int(total_jobs or 0),
                "completed_jobs_24h": int(completed_jobs or 0),
                "cache_hits_24h": int(cache_hits or 0),
                "failed_jobs_24h": int(failed_jobs or 0),
                "active_jobs": int(active_jobs or 0),
                "cached_entries": int(cached_entries or 0),
            }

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
        """Return aggregate referral counts across users."""
        from database.models import ReferralEvent, User

        async with self._session_factory() as session:
            total_referrals = await session.scalar(select(func.count(ReferralEvent.id)))
            active_referrers = await session.scalar(
                select(func.count(User.telegram_user_id)).where(User.referral_count > 0)
            )
            return {
                "total_referrals": int(total_referrals or 0),
                "active_referrers": int(active_referrers or 0),
            }
