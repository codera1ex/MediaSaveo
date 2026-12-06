"""Owner-only Telegram Admin Control Center (ADM-01..ADM-05, expanded operator panels)."""

import asyncio
import contextlib
import inspect
import secrets
from html import escape
from typing import Any, cast

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from redis.asyncio import Redis

from bot.middlewares.auth_admin import AdminOnlyFilter
from bot.middlewares.maintenance import is_bot_paused, set_bot_paused
from bot.services.admin_telemetry import ProxyProbeResult, collect_live_telemetry
from bot.services.telegram_retry import send_with_flood_guard
from bot.ui.visuals import safe_edit_message
from core.config import Settings
from core.providers.compatibility_registry import CompatibilityRegistry, ProviderStatus
from core.queue.circuit_breaker import ProviderCircuitBreaker
from core.queue.job_queue import (
    BROWSER_DISCOVERY_QUEUE_KEY,
    DISCOVERY_QUEUE_KEY,
    PROCESSING_QUEUE_KEY,
)
from core.queue.metrics import (
    clear_recent_failures,
    read_pipeline_metrics_24h,
    read_recent_failures,
)
from core.security.cookies import validate_netscape_cookies_file
from database.models import Job, User
from database.repositories.admin_repo import AdminRepository
from database.repositories.user_repo import UserRepository

router = Router(name="admin")
router.message.filter(AdminOnlyFilter())
router.callback_query.filter(AdminOnlyFilter())

# In-memory fallback for pending broadcast drafts when Redis is unavailable (e.g., unit tests).
_PENDING_BROADCASTS: dict[str, tuple[int, str]] = {}
_BROADCAST_CONSUME_LOCK = asyncio.Lock()
_CONSUME_BROADCAST_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return {'MISSING', ''} end
local sep = string.find(raw, ':', 1, true)
if not sep then return {'MISSING', ''} end
local owner = string.sub(raw, 1, sep - 1)
if owner ~= ARGV[1] then return {'FORBIDDEN', ''} end
redis.call('DEL', KEYS[1])
return {'OK', string.sub(raw, sep + 1)}
"""


async def _consume_owned_broadcast_draft(
    *,
    tok: str,
    uid: int,
    redis_client: Redis | None,
) -> tuple[str, str | None]:
    """Atomically verify ownership and consume a broadcast draft ('OK'|'FORBIDDEN'|'MISSING')."""
    if redis_client is not None:
        key = f"adm:bc:{tok}"
        if hasattr(redis_client, "eval"):
            with contextlib.suppress(NotImplementedError):
                res = await cast(Any, redis_client).eval(
                    _CONSUME_BROADCAST_LUA, 1, key, str(uid)
                )
                if isinstance(res, (list, tuple)) and len(res) == 2:
                    status = str(res[0])
                    text = str(res[1]) if status == "OK" else None
                    return status, text
        async with _BROADCAST_CONSUME_LOCK:
            raw_draft = await redis_client.get(key)
            if not isinstance(raw_draft, str) or ":" not in raw_draft:
                return "MISSING", None
            owner_str, maybe_text = raw_draft.split(":", 1)
            try:
                draft_owner = int(owner_str)
            except ValueError:
                return "MISSING", None
            if draft_owner != uid:
                return "FORBIDDEN", None
            await redis_client.delete(key)
            return "OK", maybe_text

    async with _BROADCAST_CONSUME_LOCK:
        item = _PENDING_BROADCASTS.get(tok)
        if item is None:
            return "MISSING", None
        draft_owner, draft_text = item
        if draft_owner != uid:
            return "FORBIDDEN", None
        _PENDING_BROADCASTS.pop(tok, None)
        return "OK", draft_text
_SAFE_CACHE_PATTERNS: tuple[str, ...] = ("disc:*", "fj:member:*", "cb:*")
_FEATURED_PROVIDER_IDS: tuple[str, ...] = ("terabox", "youtube", "instagram", "tiktok")


def _admin_menu_keyboard(paused: bool) -> InlineKeyboardMarkup:
    toggle_label = "▶️ Resume Intake" if paused else "⏸ Pause Intake"
    toggle_cb = "adm:resume" if paused else "adm:pause"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Refresh", callback_data="adm:stats"),
                InlineKeyboardButton(text=toggle_label, callback_data=toggle_cb),
            ],
            [
                InlineKeyboardButton(text="🖥 System", callback_data="adm:system"),
                InlineKeyboardButton(text="⚙️ Queue", callback_data="adm:queue"),
            ],
            [
                InlineKeyboardButton(text="🌐 Providers", callback_data="adm:providers"),
                InlineKeyboardButton(text="👥 Users", callback_data="adm:users"),
            ],
            [
                InlineKeyboardButton(text="💬 Groups", callback_data="adm:groups"),
                InlineKeyboardButton(text="⚠️ Failures", callback_data="adm:failures"),
            ],
            [
                InlineKeyboardButton(text="🎁 Referrals", callback_data="adm:referrals"),
                InlineKeyboardButton(text="⭐ Withdrawals", callback_data="adm:withdrawals"),
            ],
            [
                InlineKeyboardButton(text="🧹 Cache", callback_data="adm:cache"),
                InlineKeyboardButton(text="🍪 Cookies", callback_data="adm:cookies"),
            ],
            [
                InlineKeyboardButton(text="📣 Broadcast", callback_data="adm:bc_help"),
            ],
        ]
    )


def _admin_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats")]
        ]
    )


async def _safe_redis_ping(redis_client: Redis | None) -> tuple[bool, int, int]:
    """Return (healthy, discovery_queue_len, processing_queue_len) safely."""
    if redis_client is None:
        return False, 0, 0
    try:
        pong = await redis_client.ping()
        disc_len = 0
        proc_len = 0
        llen_fn = getattr(redis_client, "llen", None)
        if callable(llen_fn):
            with contextlib.suppress(Exception):
                disc_res = llen_fn(DISCOVERY_QUEUE_KEY)
                disc_len = int(await disc_res if inspect.isawaitable(disc_res) else disc_res)
                proc_res = llen_fn(PROCESSING_QUEUE_KEY)
                proc_len = int(await proc_res if inspect.isawaitable(proc_res) else proc_res)
        return bool(pong), disc_len, proc_len
    except Exception:
        return False, 0, 0


def _format_proxy_line(name: str, probe: ProxyProbeResult) -> str:
    icon = "✅" if probe.ok else "❌"
    if probe.latency_ms is not None:
        return (
            f"• {name}: {icon} <code>{escape(probe.label)}</code> "
            f"(<code>{probe.latency_ms}ms</code>)"
        )
    return f"• {name}: {icon} <code>{escape(probe.label)}</code>"


async def _count_redis_active_jobs(redis_client: Redis | None) -> int:
    """Count active jobs currently holding Redis per-user concurrency slots."""
    if redis_client is None:
        return 0
    scan_iter = getattr(redis_client, "scan_iter", None)
    scard_fn = getattr(redis_client, "scard", None)
    if not callable(scan_iter) or not callable(scard_fn):
        return 0
    total = 0
    with contextlib.suppress(Exception):
        async for key in scan_iter(match="active_jobs:user:*", count=200):
            cnt_res = scard_fn(key)
            cnt = int(await cnt_res if inspect.isawaitable(cnt_res) else cnt_res)
            total += cnt
    return total


async def _get_queue_depths(redis_client: Redis | None) -> tuple[int, int, int]:
    """Return (disc_len, browser_disc_len, proc_len) safely."""
    if redis_client is None:
        return 0, 0, 0
    llen_fn = getattr(redis_client, "llen", None)
    if not callable(llen_fn):
        return 0, 0, 0
    vals: list[int] = []
    for key in (DISCOVERY_QUEUE_KEY, BROWSER_DISCOVERY_QUEUE_KEY, PROCESSING_QUEUE_KEY):
        with contextlib.suppress(Exception):
            res = llen_fn(key)
            vals.append(int(await res if inspect.isawaitable(res) else res))
            continue
        vals.append(0)
    return vals[0], vals[1], vals[2]


async def _render_stats_card(
    admin_repo: AdminRepository | None,
    redis_client: Redis | None,
    compat_registry: CompatibilityRegistry | None,
    *,
    bot: Bot | None = None,
    settings: Settings | None = None,
    bot_started_at: float | None = None,
) -> str:
    paused, telemetry = await asyncio.gather(
        is_bot_paused(redis_client),
        collect_live_telemetry(
            bot=bot,
            redis_client=redis_client,
            settings=settings,
            bot_started_at=bot_started_at,
        ),
    )
    state_label = "PAUSED" if paused else "ACTIVE"
    stats = (
        await admin_repo.get_stats_24h()
        if admin_repo is not None
        else {
            "total_users": 0,
            "dau_24h": 0,
            "total_groups": 0,
            "active_groups_24h": 0,
            "total_group_downloads": 0,
            "today_group_downloads": 0,
            "total_jobs_24h": 0,
            "completed_jobs_24h": 0,
            "cache_hits_24h": 0,
            "failed_jobs_24h": 0,
            "active_jobs": 0,
            "cached_entries": 0,
        }
    )
    reg_count = len(compat_registry.entries) if compat_registry is not None else 0
    redis_metrics, redis_active = await asyncio.gather(
        read_pipeline_metrics_24h(redis_client),
        _count_redis_active_jobs(redis_client),
    )
    jobs_24h = max(int(stats.get("total_jobs_24h", 0)), redis_metrics["total_jobs_24h"])
    done_24h = max(int(stats.get("completed_jobs_24h", 0)), redis_metrics["completed_jobs_24h"])
    failed_24h = max(int(stats.get("failed_jobs_24h", 0)), redis_metrics["failed_jobs_24h"])
    cache_hits_24h = max(int(stats.get("cache_hits_24h", 0)), redis_metrics["cache_hits_24h"])
    active_jobs = max(int(stats.get("active_jobs", 0)), redis_active)
    fail_pct = round((failed_24h / jobs_24h) * 100.0, 1) if jobs_24h > 0 else 0.0
    tg_ping = f"{telemetry.telegram_api_ms}ms" if telemetry.telegram_api_ms is not None else "n/a"
    redis_ping = f"{telemetry.redis_ping_ms}ms" if telemetry.redis_ping_ms is not None else "n/a"

    lines = [
        f"🛡 <b>Media Saveo Control Center</b> · <code>{state_label}</code>",
        f"⏱️ Uptime: <code>{escape(telemetry.uptime)}</code> · "
        f"Ping: <code>{tg_ping}</code> · Redis: <code>{redis_ping}</code>",
        "",
        "<b>Audience &amp; Groups</b>",
        f"• Users: <b>{stats.get('total_users', 0)}</b> · "
        f"DAU (24h): <b>{stats.get('dau_24h', 0)}</b>",
        f"• Groups: <b>{stats.get('total_groups', 0)}</b> · "
        f"Active (24h): <b>{stats.get('active_groups_24h', 0)}</b>",
        f"• Group Downloads: <b>{stats.get('total_group_downloads', 0)}</b> "
        f"(Today: <b>{stats.get('today_group_downloads', 0)}</b>)",
        "",
        "<b>Daily Downloads &amp; Pipeline</b>",
        f"• Jobs (24h): <b>{jobs_24h}</b> · Done: <b>{done_24h}</b> · "
        f"Failed: <b>{failed_24h}</b> ({fail_pct}%)",
        f"• Cache Hits: <b>{cache_hits_24h}</b> · "
        f"Active: <b>{active_jobs}</b> · Registry: <b>{reg_count}</b>",
        "",
        "<b>Live System &amp; Proxies</b>",
        f"• Speed: <code>{telemetry.speed_mbps} Mbps</code>",
        f"• Disk: <code>{telemetry.free_gb} GB</code> free "
        f"(<code>{telemetry.used_pct}%</code> used · tmp <code>{telemetry.tmp_mb} MB</code>)",
        _format_proxy_line("YT Proxy", telemetry.yt_proxy),
        _format_proxy_line("TeraBox Proxy", telemetry.terabox_proxy),
    ]
    err_codes_list: list[str] = []
    if admin_repo is not None:
        maybe_errors = admin_repo.list_recent_errors(limit=3)
        recent_errors = await maybe_errors if inspect.isawaitable(maybe_errors) else []
        err_codes_list.extend(escape(e.error_code or "FAILED") for e in recent_errors)
    if not err_codes_list and redis_client is not None:
        redis_errs = await read_recent_failures(redis_client, limit=3)
        err_codes_list.extend(
            escape(str(item.get("error_code") or "FAILED")) for item in redis_errs
        )
    if err_codes_list:
        lines.append(f"⚠️ Recent errors: <code>{', '.join(err_codes_list[:3])}</code>")
    return "\n".join(lines)


async def _render_system_card(
    admin_repo: AdminRepository | None,
    redis_client: Redis | None,
    compat_registry: CompatibilityRegistry | None,
    circuit_breaker: ProviderCircuitBreaker | None,
) -> str:
    paused = await is_bot_paused(redis_client)
    redis_ok, disc_q, proc_q = await _safe_redis_ping(redis_client)
    db_ok = admin_repo is not None
    queue_summary: dict[str, int] = {}
    if admin_repo is not None:
        fn = getattr(admin_repo, "get_queue_summary", None)
        if callable(fn):
            try:
                res = fn()
                queue_summary = await res if inspect.isawaitable(res) else dict(res)
            except Exception:
                db_ok = False
    snap = circuit_breaker.snapshot() if circuit_breaker is not None else {}
    tripped = sum(1 for info in snap.values() if str(info.get("state", "")).lower() != "closed")
    disabled_count = (
        sum(1 for entry in compat_registry.entries.values() if entry.status == "disabled")
        if compat_registry is not None
        else 0
    )
    reg_total = len(compat_registry.entries) if compat_registry is not None else 0
    return (
        f"🖥 <b>System &amp; Health Overview</b>\n\n"
        f"<blockquote>"
        f"• Intake State: <code>{'PAUSED' if paused else 'ACTIVE'}</code>\n"
        f"• Redis: <code>{'OK' if redis_ok else 'UNAVAILABLE'}</code>  "
        f"(disc: <b>{disc_q}</b>, proc: <b>{proc_q}</b>)\n"
        f"• PostgreSQL: <code>{'OK' if db_ok else 'UNAVAILABLE'}</code>\n"
        f"• Providers: <b>{reg_total}</b> total · <b>{disabled_count}</b> disabled · "
        f"<b>{tripped}</b> tripped"
        f"</blockquote>\n\n"
        f"<blockquote>"
        f"<b>DB Job States</b>\n"
        f"• Pending/Disc/Proc: <b>{queue_summary.get('PENDING', 0)}</b> / "
        f"<b>{queue_summary.get('DISCOVERING', 0)}</b> / "
        f"<b>{queue_summary.get('PROCESSING', 0)}</b>\n"
        f"• Completed: <b>{queue_summary.get('COMPLETED', 0)}</b> · "
        f"Failed: <b>{queue_summary.get('FAILED', 0)}</b>"
        f"</blockquote>"
    )


def _render_providers_panel(
    compat_registry: CompatibilityRegistry | None,
    circuit_breaker: ProviderCircuitBreaker | None,
) -> tuple[str, InlineKeyboardMarkup]:
    entries = compat_registry.entries if compat_registry is not None else {}
    snap = circuit_breaker.snapshot() if circuit_breaker is not None else {}
    lines = [f"🌐 <b>Provider Controls</b> · <b>{len(entries)}</b> registered", "", "<blockquote>"]

    target_ids: list[str] = []
    for pid in _FEATURED_PROVIDER_IDS:
        if pid in entries or pid in snap:
            target_ids.append(pid)
    for pid in sorted(snap.keys()):
        if pid not in target_ids:
            target_ids.append(pid)
    for pid in sorted(entries.keys()):
        if entries[pid].status == "disabled" and pid not in target_ids:
            target_ids.append(pid)

    buttons: list[list[InlineKeyboardButton]] = []
    for pid in target_ids[:8]:
        entry = entries.get(pid)
        status = entry.status if entry is not None else "unknown"
        cb_info = snap.get(pid, {})
        cb_state = str(cb_info.get("state", "closed")).upper()
        raw_fails = cb_info.get("failures", 0)
        fails = int(raw_fails) if isinstance(raw_fails, (int, float, str)) else 0
        icon = "🛑" if status == "disabled" else ("⚠️" if cb_state != "CLOSED" else "✅")
        lines.append(
            f"{icon} <code>{escape(pid)}</code> · <b>{escape(status.upper())}</b> · "
            f"CB: <code>{escape(cb_state)}</code> ({fails})"
        )
        toggle_label = f"Enable {pid}" if status == "disabled" else f"Disable {pid}"
        row = [
            InlineKeyboardButton(text=toggle_label, callback_data=f"adm:prov_toggle:{pid}")
        ]
        if fails > 0 or cb_state != "CLOSED":
            row.append(
                InlineKeyboardButton(text=f"Reset {pid}", callback_data=f"adm:prov_reset:{pid}")
            )
        buttons.append(row)

    if len(lines) == 3:
        lines.append("✅ All providers <b>CLOSED</b> and active.")
    lines.append("</blockquote>")
    buttons.append([InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _render_queue_panel(
    admin_repo: AdminRepository | None,
    redis_client: Redis | None,
) -> tuple[str, InlineKeyboardMarkup]:
    (disc_q, browser_q, proc_q), redis_active, redis_failures = await asyncio.gather(
        _get_queue_depths(redis_client),
        _count_redis_active_jobs(redis_client),
        read_recent_failures(redis_client, limit=5),
    )
    active_jobs = await admin_repo.list_active_jobs(limit=5) if admin_repo is not None else []
    failed_fn = getattr(admin_repo, "list_failed_jobs", None) if admin_repo is not None else None
    failed_jobs: list[Job] = []
    if callable(failed_fn):
        res = failed_fn(limit=5)
        failed_jobs = await res if inspect.isawaitable(res) else list(res)

    lines = [
        "⚙️ <b>Queue &amp; Maintenance</b>",
        "",
        "<blockquote>",
        f"• Redis Queues: disc=<b>{disc_q}</b> · browser=<b>{browser_q}</b> · proc=<b>{proc_q}</b>",
        f"• Active Jobs: DB=<b>{len(active_jobs)}</b> · Redis Slots=<b>{redis_active}</b>",
        f"• Recorded Failures: DB=<b>{len(failed_jobs)}</b> · Recent=<b>{len(redis_failures)}</b>",
    ]
    for job in active_jobs[:3]:
        lines.append(
            f"  ◦ <code>{str(job.id)[:8]}</code> user <code>{job.user_id}</code> "
            f"({escape(job.status)})"
        )
    for job in failed_jobs[:3]:
        lines.append(
            f"  ✕ <code>{str(job.id)[:8]}</code> user <code>{job.user_id}</code> "
            f"<code>{escape(job.error_code or 'FAILED')}</code>"
        )
    lines.append("</blockquote>")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🧹 Clear Failed", callback_data="adm:clear_failed"),
                InlineKeyboardButton(text="⏱ Clear Stuck (>30m)", callback_data="adm:clear_stuck"),
            ],
            [
                InlineKeyboardButton(text="🗑 Drain Queues", callback_data="adm:drain_queues"),
                InlineKeyboardButton(text="🔄 Refresh Queue", callback_data="adm:queue"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats"),
            ],
        ]
    )
    return "\n".join(lines), kb


async def _render_users_panel(user_repo: UserRepository | None) -> tuple[str, InlineKeyboardMarkup]:
    total = await user_repo.count_users() if user_repo is not None else 0
    recent: list[User] = []
    if user_repo is not None:
        fn = getattr(user_repo, "list_recent_users", None)
        if callable(fn):
            res = fn(limit=6)
            recent = await res if inspect.isawaitable(res) else list(res)
    lines = [
        f"👥 <b>User &amp; Access Management</b> · <b>{total}</b> total",
        "",
        "<blockquote>",
        "Commands:",
        "• <code>/user &lt;id|@username&gt;</code>",
        "• <code>/ban &lt;id&gt;</code> · <code>/unban &lt;id&gt;</code>",
        "• <code>/set_limit &lt;id&gt; &lt;1..10&gt;</code>",
    ]
    for u in recent:
        uname = f"@{escape(u.username)}" if u.username else "no-username"
        badge = "🚫 BANNED" if u.is_banned else "✅ OK"
        lines.append(
            f"• <code>{u.telegram_user_id}</code> ({uname}) · {badge} · "
            f"max=<b>{u.max_concurrent_jobs}</b>"
        )
    lines.append("</blockquote>")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Refresh Users", callback_data="adm:users"),
                InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats"),
            ]
        ]
    )
    return "\n".join(lines), kb


async def _render_groups_panel(
    admin_repo: AdminRepository | None,
) -> tuple[str, InlineKeyboardMarkup]:
    groups: list[object] = []
    if admin_repo is not None:
        fn = getattr(admin_repo, "list_group_chats", None)
        if callable(fn):
            res = fn(limit=12)
            groups = await res if inspect.isawaitable(res) else list(res)

    lines = [f"💬 <b>Groups &amp; Chats</b> · <b>{len(groups)}</b> tracked", "", "<blockquote>"]
    if not groups:
        lines.append("No groups tracked yet. Add the bot to a group to track it live.")
    else:
        for grp in groups:
            cid = getattr(grp, "chat_id", 0)
            title = escape(str(getattr(grp, "title", None) or f"Group {cid}")[:48])
            active = bool(getattr(grp, "is_active", True))
            badge = "✅" if active else "⏸"
            tot_dl = int(getattr(grp, "total_downloads", 0) or 0)
            today_dl = int(getattr(grp, "today_downloads", 0) or 0)
            lines.append(
                f"{badge} <b>{title}</b> (<code>{cid}</code>) · "
                f"<b>{tot_dl}</b> dl (today: <b>{today_dl}</b>)"
            )
    lines.append("</blockquote>")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Refresh Groups", callback_data="adm:groups"),
                InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats"),
            ]
        ]
    )
    return "\n".join(lines), kb


async def _render_failures_panel(
    admin_repo: AdminRepository | None,
    redis_client: Redis | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    errors: list[Job] = []
    if admin_repo is not None:
        res = admin_repo.list_recent_errors(limit=8)
        errors = await res if inspect.isawaitable(res) else list(res)

    redis_errors = await read_recent_failures(redis_client, limit=8)
    entries: list[str] = []
    seen_ids: set[str] = set()

    for job in errors:
        jid = str(getattr(job, "id", ""))
        if jid:
            seen_ids.add(jid)
        code = escape(str(getattr(job, "error_code", None) or "FAILED"))
        prov = escape(str(getattr(job, "provider_id", None) or "unknown"))
        msg = escape(str(getattr(job, "error_message", None) or "No details")[:80])
        entries.append(
            f"• <code>{code}</code> [<code>{prov}</code>] user <code>{job.user_id}</code>: {msg}"
        )

    for item in redis_errors:
        jid = str(item.get("job_id") or "")
        if jid and jid in seen_ids:
            continue
        code = escape(str(item.get("error_code") or "FAILED"))
        prov = escape(str(item.get("provider_id") or "unknown"))
        uid_val = item.get("user_id", 0)
        msg = escape(str(item.get("error_message") or "No details")[:80])
        ts_val = escape(str(item.get("ts") or ""))
        url_val = escape(str(item.get("url") or "")[:60])
        suffix = f" ({ts_val})" if ts_val else ""
        url_part = f" · <code>{url_val}</code>" if url_val else ""
        entries.append(
            f"• <code>{code}</code> [<code>{prov}</code>] user <code>{uid_val}</code>"
            f"{suffix}: {msg}{url_part}"
        )

    lines = [
        f"⚠️ <b>Recent Failures &amp; Diagnostics</b> · <b>{len(entries)}</b>",
        "",
        "<blockquote>",
    ]
    if not entries:
        lines.append("✅ No recent failed jobs recorded.")
    else:
        lines.extend(entries[:8])
    lines.append("</blockquote>")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🧹 Clear Failed", callback_data="adm:clear_failed"),
                InlineKeyboardButton(text="🔄 Refresh", callback_data="adm:failures"),
            ],
            [InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats")],
        ]
    )
    return "\n".join(lines), kb


async def _render_referrals_panel(
    admin_repo: AdminRepository | None,
    user_repo: UserRepository | None,
) -> tuple[str, InlineKeyboardMarkup]:
    summary = {"total_referrals": 0, "active_referrers": 0}
    if admin_repo is not None:
        fn = getattr(admin_repo, "get_referral_summary", None)
        if callable(fn):
            res = fn()
            summary = await res if inspect.isawaitable(res) else dict(res)
    top: list[User] = []
    if user_repo is not None:
        fn_top = getattr(user_repo, "get_top_referrers", None)
        if callable(fn_top):
            res_top = fn_top(limit=5)
            top = await res_top if inspect.isawaitable(res_top) else list(res_top)

    lines = [
        "🎁 <b>Referral Overview</b>",
        "",
        "<blockquote>",
        f"• Verified Referrals: <b>{summary.get('total_referrals', 0)}</b>",
        f"• Pending (Force-Join): <b>{summary.get('pending_referrals', 0)}</b>",
        f"• Active Referrers: <b>{summary.get('active_referrers', 0)}</b>",
        f"• Total User Stars: <b>{summary.get('total_star_balance', 0)} ⭐</b>",
        f"• Pending Withdrawals: <b>{summary.get('pending_withdrawals', 0)}</b>",
    ]
    if top:
        lines.append("")
        lines.append("<b>Top Referrers</b>")
        for u in top:
            uname = f"@{escape(u.username)}" if u.username else "no-username"
            lines.append(
                f"• <code>{u.telegram_user_id}</code> ({uname}) — "
                f"<b>{getattr(u, 'referral_count', 0)}</b> refs · "
                f"<b>{getattr(u, 'star_balance', 0)} ⭐</b>"
            )
    lines.append("</blockquote>")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⭐ Withdrawals", callback_data="adm:withdrawals"),
                InlineKeyboardButton(text="🔄 Refresh", callback_data="adm:referrals"),
            ],
            [InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats")],
        ]
    )
    return "\n".join(lines), kb


async def _render_withdrawals_panel(
    admin_repo: AdminRepository | None,
) -> tuple[str, InlineKeyboardMarkup]:
    pending: list[object] = []
    if admin_repo is not None:
        fn = getattr(admin_repo, "list_star_withdrawals", None)
        if callable(fn):
            res = fn(status="pending", limit=5)
            pending = await res if inspect.isawaitable(res) else list(res)

    lines = ["⭐ <b>Star Withdrawal Requests</b>", "", "<blockquote>"]
    buttons: list[list[InlineKeyboardButton]] = []
    if not pending:
        lines.append("✅ No pending star withdrawal requests.")
    else:
        for wd in pending:
            wd_id = getattr(wd, "id", 0)
            uid = getattr(wd, "user_id", 0)
            amt = getattr(wd, "amount_stars", 0)
            lines.append(f"• <code>#{wd_id}</code> · user <code>{uid}</code> · <b>{amt} ⭐</b>")
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"✅ Approve #{wd_id} ({amt}⭐)",
                        callback_data=f"adm:wd_approve:{wd_id}",
                    ),
                    InlineKeyboardButton(
                        text=f"❌ Reject #{wd_id}",
                        callback_data=f"adm:wd_reject:{wd_id}",
                    ),
                ]
            )
    lines.append("</blockquote>")
    buttons.append(
        [
            InlineKeyboardButton(text="🔄 Refresh", callback_data="adm:withdrawals"),
            InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _count_safe_cache_keys(redis_client: Redis | None) -> dict[str, int]:
    counts: dict[str, int] = {}
    if redis_client is None:
        return counts
    scan_iter = getattr(redis_client, "scan_iter", None)
    if not callable(scan_iter):
        return counts
    for pattern in _SAFE_CACHE_PATTERNS:
        cnt = 0
        with contextlib.suppress(Exception):
            async for _key in scan_iter(match=pattern, count=200):
                cnt += 1
        counts[pattern] = cnt
    return counts


async def _purge_safe_cache_keys(redis_client: Redis | None) -> int:
    if redis_client is None:
        return 0
    scan_iter = getattr(redis_client, "scan_iter", None)
    if not callable(scan_iter):
        return 0
    deleted = 0
    batch: list[str] = []
    for pattern in _SAFE_CACHE_PATTERNS:
        with contextlib.suppress(Exception):
            async for key in scan_iter(match=pattern, count=200):
                batch.append(str(key))
                if len(batch) >= 100:
                    deleted += int(await redis_client.delete(*batch))
                    batch.clear()
    if batch:
        with contextlib.suppress(Exception):
            deleted += int(await redis_client.delete(*batch))
    return deleted


async def _render_cache_panel(redis_client: Redis | None) -> tuple[str, InlineKeyboardMarkup]:
    counts = await _count_safe_cache_keys(redis_client)
    lines = ["🧹 <b>Cache Maintenance</b>", "", "<blockquote>"]
    if redis_client is None:
        lines.append("Redis is unavailable.")
    else:
        for pat in _SAFE_CACHE_PATTERNS:
            lines.append(f"• <code>{escape(pat)}</code>: <b>{counts.get(pat, 0)}</b> keys")
    lines.append("</blockquote>")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🧹 Purge Safe Cache", callback_data="adm:purge_cache"),
                InlineKeyboardButton(text="🔄 Refresh", callback_data="adm:cache"),
            ],
            [InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats")],
        ]
    )
    return "\n".join(lines), kb


@router.message(Command("admin", "stats"))
async def handle_admin_stats(
    message: Message,
    admin_repo: AdminRepository | None = None,
    redis_client: Redis | None = None,
    compat_registry: CompatibilityRegistry | None = None,
    settings: Settings | None = None,
    bot_started_at: float | None = None,
) -> None:
    """Display operator stats card and control buttons."""
    paused = await is_bot_paused(redis_client)
    card = await _render_stats_card(
        admin_repo,
        redis_client,
        compat_registry,
        bot=getattr(message, "bot", None),
        settings=settings,
        bot_started_at=bot_started_at,
    )
    if admin_repo is not None and message.from_user is not None:
        await admin_repo.record_audit_log(
            admin_user_id=message.from_user.id,
            command="/stats",
        )
    await message.answer(card, reply_markup=_admin_menu_keyboard(paused))


@router.message(Command("system"))
async def handle_admin_system(
    message: Message,
    admin_repo: AdminRepository | None = None,
    redis_client: Redis | None = None,
    compat_registry: CompatibilityRegistry | None = None,
    circuit_breaker: ProviderCircuitBreaker | None = None,
) -> None:
    """Display detailed system, Redis, DB, and provider health summary."""
    card = await _render_system_card(admin_repo, redis_client, compat_registry, circuit_breaker)
    if admin_repo is not None and message.from_user is not None:
        await admin_repo.record_audit_log(admin_user_id=message.from_user.id, command="/system")
    await message.answer(card, reply_markup=_admin_back_keyboard())


@router.message(Command("groups"))
async def handle_admin_groups(
    message: Message,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Display tracked joined groups and per-group download counts."""
    card, kb = await _render_groups_panel(admin_repo)
    await message.answer(card, reply_markup=kb)


@router.message(Command("failures"))
async def handle_admin_failures(
    message: Message,
    admin_repo: AdminRepository | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Display recent failed jobs with provider and error diagnostics."""
    card, kb = await _render_failures_panel(admin_repo, redis_client)
    await message.answer(card, reply_markup=kb)


@router.message(Command("referrals"))
async def handle_admin_referrals(
    message: Message,
    admin_repo: AdminRepository | None = None,
    user_repo: UserRepository | None = None,
) -> None:
    """Display aggregate referral counts and top referrers."""
    card, kb = await _render_referrals_panel(admin_repo, user_repo)
    await message.answer(card, reply_markup=kb)


@router.message(Command("withdrawals"))
async def handle_admin_withdrawals(
    message: Message,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Display pending star withdrawal requests with approve/reject buttons."""
    card, kb = await _render_withdrawals_panel(admin_repo)
    await message.answer(card, reply_markup=kb)


@router.message(Command("queue"))
async def handle_admin_queue(
    message: Message,
    admin_repo: AdminRepository | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Display queue depths and maintenance controls."""
    card, kb = await _render_queue_panel(admin_repo, redis_client)
    await message.answer(card, reply_markup=kb)


@router.message(Command("clear_failed"))
async def handle_admin_clear_failed(
    message: Message,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Safely delete failed job records from DB."""
    if admin_repo is None:
        await message.answer("⚠️ Admin repository unavailable.")
        return
    removed = await admin_repo.clear_failed_jobs()
    uid = message.from_user.id if message.from_user else 0
    if uid:
        await admin_repo.record_audit_log(
            admin_user_id=uid,
            command="/clear_failed",
            payload={"removed": removed},
        )
    await message.answer(f"🧹 <b>Cleared Failed Jobs</b> · Removed <b>{removed}</b> record(s)")


@router.message(Command("clear_stuck"))
async def handle_admin_clear_stuck(
    message: Message,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Mark stale active jobs older than 30 minutes as FAILED."""
    if admin_repo is None:
        await message.answer("⚠️ Admin repository unavailable.")
        return
    cleared = await admin_repo.clear_stuck_jobs(older_than_minutes=30)
    uid = message.from_user.id if message.from_user else 0
    if uid:
        await admin_repo.record_audit_log(
            admin_user_id=uid,
            command="/clear_stuck",
            payload={"cleared": cleared},
        )
    await message.answer(f"🧹 <b>Cleared Stuck Jobs</b> · Marked <b>{cleared}</b> stale job(s)")


async def _resolve_target_user(user_repo: UserRepository, raw_target: str) -> User | None:
    cleaned = raw_target.strip()
    if cleaned.lstrip("-").isdigit():
        return await user_repo.get_user(int(cleaned))
    return await user_repo.get_user_by_username(cleaned)


@router.message(Command("user"))
async def handle_admin_user_lookup(
    message: Message,
    user_repo: UserRepository | None = None,
    admin_repo: AdminRepository | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Lookup a user by Telegram ID or @username and show access/quota controls."""
    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("⚠️ Usage: <code>/user &lt;telegram_id|@username&gt;</code>")
        return
    if user_repo is None:
        await message.answer("⚠️ User repository unavailable.")
        return

    user = await _resolve_target_user(user_repo, parts[1])
    if user is None:
        await message.answer(f"⚠️ User <code>{escape(parts[1].strip())}</code> not found.")
        return

    active_jobs = (
        await admin_repo.count_user_active_jobs(user_id=user.telegram_user_id)
        if admin_repo is not None
        else 0
    )
    rl_val = None
    if redis_client is not None:
        with contextlib.suppress(Exception):
            rl_val = await redis_client.get(f"rl:user:{user.telegram_user_id}")

    uname = f"@{escape(user.username)}" if user.username else "none"
    badge = "🚫 BANNED" if user.is_banned else "✅ ACTIVE"
    toggle_btn = (
        InlineKeyboardButton(
            text="✅ Unban User",
            callback_data=f"adm:user_unban:{user.telegram_user_id}",
        )
        if user.is_banned
        else InlineKeyboardButton(
            text="🚫 Ban User",
            callback_data=f"adm:user_ban:{user.telegram_user_id}",
        )
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                toggle_btn,
                InlineKeyboardButton(
                    text="🔄 Reset Rate Limit",
                    callback_data=f"adm:user_reset_rl:{user.telegram_user_id}",
                ),
            ],
            [InlineKeyboardButton(text="⬅️ Control Center", callback_data="adm:stats")],
        ]
    )
    await message.answer(
        f"👤 <b>User Profile</b> · <code>{user.telegram_user_id}</code>\n\n"
        f"<blockquote>"
        f"• Username: <code>{uname}</code>\n"
        f"• Status: <b>{badge}</b>\n"
        f"• Max Concurrent Jobs: <b>{user.max_concurrent_jobs}</b>\n"
        f"• Active Jobs: <b>{active_jobs}</b>\n"
        f"• Referrals: <b>{getattr(user, 'referral_count', 0)}</b> "
        f"(code: <code>{escape(str(getattr(user, 'referral_code', None) or 'none'))}</code>)\n"
        f"• Rate-Limit Counter: <code>{escape(str(rl_val or 0))}</code>"
        f"</blockquote>",
        reply_markup=kb,
    )


@router.message(Command("ban", "unban"))
async def handle_admin_ban_toggle(
    message: Message,
    user_repo: UserRepository | None = None,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Ban or unban a user by Telegram ID."""
    parts = (message.text or "").strip().split(maxsplit=2)
    is_ban = parts[0].lower().startswith("/ban")
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        cmd = "/ban" if is_ban else "/unban"
        await message.answer(f"⚠️ Usage: <code>{cmd} &lt;telegram_user_id&gt;</code>")
        return
    if user_repo is None:
        await message.answer("⚠️ User repository unavailable.")
        return

    target_id = int(parts[1])
    user = await user_repo.set_user_banned(target_id, is_ban)
    if user is None:
        await message.answer(f"⚠️ User <code>{target_id}</code> not found.")
        return

    uid = message.from_user.id if message.from_user else 0
    if admin_repo is not None and uid:
        await admin_repo.record_audit_log(
            admin_user_id=uid,
            command=parts[0],
            payload={"target_user_id": target_id, "is_banned": is_ban},
        )
    badge = "🚫 <b>BANNED</b>" if is_ban else "✅ <b>UNBANNED</b>"
    await message.answer(f"👤 User <code>{target_id}</code> · {badge}")


@router.message(Command("set_limit"))
async def handle_admin_set_limit(
    message: Message,
    user_repo: UserRepository | None = None,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Adjust a user's max concurrent jobs limit (1..10)."""
    parts = (message.text or "").strip().split()
    if len(parts) < 3 or not parts[1].lstrip("-").isdigit() or not parts[2].isdigit():
        await message.answer(
            "⚠️ Usage: <code>/set_limit &lt;telegram_user_id&gt; &lt;1..10&gt;</code>"
        )
        return
    if user_repo is None:
        await message.answer("⚠️ User repository unavailable.")
        return

    target_id = int(parts[1])
    limit_val = max(1, min(10, int(parts[2])))
    user = await user_repo.set_user_max_concurrent_jobs(target_id, limit_val)
    if user is None:
        await message.answer(f"⚠️ User <code>{target_id}</code> not found.")
        return

    uid = message.from_user.id if message.from_user else 0
    if admin_repo is not None and uid:
        await admin_repo.record_audit_log(
            admin_user_id=uid,
            command="/set_limit",
            payload={"target_user_id": target_id, "max_concurrent_jobs": limit_val},
        )
    await message.answer(
        f"🛡 Updated user <code>{target_id}</code> max concurrent jobs to <b>{limit_val}</b>"
    )


@router.message(Command("broadcast"))
async def handle_admin_broadcast(
    message: Message,
    user_repo: UserRepository | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Stage a safe admin broadcast requiring explicit confirmation before sending."""
    raw = (message.text or "").strip()
    parts = raw.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer(
            "📣 <b>Broadcast</b>\n⚠️ Usage: <code>/broadcast &lt;message text&gt;</code>"
        )
        return

    body = parts[1].strip()
    admin_id = message.from_user.id if message.from_user else 0
    token = secrets.token_urlsafe(6)
    recipient_count = await user_repo.count_users() if user_repo is not None else 0
    group_count = 0
    if user_repo is not None:
        list_grp_fn = getattr(user_repo, "list_active_group_ids", None)
        if callable(list_grp_fn):
            res = list_grp_fn()
            grp_ids = await res if inspect.isawaitable(res) else res
            if isinstance(grp_ids, list):
                group_count = len(grp_ids)

    if redis_client is not None:
        await redis_client.set(f"adm:bc:{token}", f"{admin_id}:{body}", ex=600)
    else:
        _PENDING_BROADCASTS[token] = (admin_id, body)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Users ({recipient_count})",
                    callback_data=f"adm:bc_ok:{token}",
                ),
                InlineKeyboardButton(
                    text=f"💬 Groups ({group_count})",
                    callback_data=f"adm:bc_groups:{token}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🌐 Both (Users + Groups)",
                    callback_data=f"adm:bc_all:{token}",
                ),
                InlineKeyboardButton(
                    text="❌ Cancel",
                    callback_data=f"adm:bc_no:{token}",
                ),
            ],
        ]
    )
    await message.answer(
        f"📣 <b>Confirm Broadcast</b> · Users: <b>{recipient_count}</b> · "
        f"Groups: <b>{group_count}</b>\n"
        f"👤 Admin: <code>{admin_id}</code>\n"
        f"<blockquote>{escape(body[:500])}</blockquote>",
        reply_markup=kb,
    )


async def execute_throttled_broadcast(
    *,
    bot: Bot,
    user_ids: list[int],
    text: str,
    batch_delay_seconds: float = 0.05,
) -> tuple[int, int, int]:
    """Send broadcast text with rate-limit delay, returning (sent, blocked_skipped, failed)."""
    sent = 0
    blocked_skipped = 0
    failed = 0
    safe_payload = f"📢 <b>Announcement</b>\n\n{escape(text)}"

    for uid in user_ids:
        try:
            await bot.send_message(chat_id=uid, text=safe_payload)
            sent += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            try:
                await bot.send_message(chat_id=uid, text=safe_payload)
                sent += 1
            except (TelegramForbiddenError, TelegramBadRequest):
                blocked_skipped += 1
            except Exception:
                failed += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            blocked_skipped += 1
        except Exception:
            failed += 1

        if batch_delay_seconds > 0:
            await asyncio.sleep(batch_delay_seconds)

    return sent, blocked_skipped, failed


@router.message(Command("jobs"))
async def handle_admin_jobs(
    message: Message,
    admin_repo: AdminRepository | None = None,
) -> None:
    """List active jobs across all users."""
    if admin_repo is None:
        await message.answer("⚙️ <b>Active Jobs: 0</b>")
        return
    jobs = await admin_repo.list_active_jobs(limit=10)
    if not jobs:
        await message.answer("⚙️ <b>Active Jobs: 0</b>\nNo jobs currently running")
        return
    lines = [f"⚙️ <b>Active Jobs: {len(jobs)}</b>"]
    for job in jobs:
        lines.append(
            f"• <code>{str(job.id)[:8]}</code> · "
            f"user <code>{job.user_id}</code> · {escape(job.status)}"
        )
    await message.answer("\n".join(lines))


@router.message(Command("limits"))
async def handle_admin_limits(message: Message, settings: Settings | None = None) -> None:
    """Show configured concurrency and size limits."""
    if settings is None:
        await message.answer("🛡 <b>Limits</b>\nSettings unavailable")
        return
    await message.answer(
        "🛡 <b>Runtime Limits</b>\n"
        f"⚙️ Concurrent / user: <b>{settings.max_concurrent_jobs_per_user}</b>\n"
        f"⏱ Rate limit: <b>{settings.user_rate_limit_requests}</b> / "
        f"{settings.user_rate_limit_window_seconds}s\n"
        f"📦 Max file size: <code>{settings.max_file_size_bytes}</code> bytes"
    )


@router.message(Command("pause"))
async def handle_admin_pause(
    message: Message,
    redis_client: Redis | None = None,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Pause new job intake."""
    await set_bot_paused(redis_client, True)
    uid = message.from_user.id if message.from_user else 0
    if admin_repo is not None and uid:
        await admin_repo.record_audit_log(admin_user_id=uid, command="/pause")
    await message.answer(f"⏸ <b>Intake Paused</b>\n🛑 <b>PAUSED</b> · Admin <code>{uid}</code>")


@router.message(Command("resume"))
async def handle_admin_resume(
    message: Message,
    redis_client: Redis | None = None,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Resume new job intake."""
    await set_bot_paused(redis_client, False)
    uid = message.from_user.id if message.from_user else 0
    if admin_repo is not None and uid:
        await admin_repo.record_audit_log(admin_user_id=uid, command="/resume")
    await message.answer(f"▶️ <b>Intake Resumed</b>\n✅ <b>ACTIVE</b> · Admin <code>{uid}</code>")


@router.message(Command("provider_status"))
async def handle_provider_status(
    message: Message,
    circuit_breaker: ProviderCircuitBreaker | None = None,
    compat_registry: CompatibilityRegistry | None = None,
) -> None:
    """Inspect circuit-breaker states and registry size."""
    reg_total = len(compat_registry.entries) if compat_registry is not None else 0
    snap = circuit_breaker.snapshot() if circuit_breaker is not None else {}
    lines = [f"🌐 <b>Provider Health</b> · <b>{reg_total}</b> registered"]
    if not snap:
        lines.append("✅ All providers <b>CLOSED</b> (0 tripped)")
    else:
        for pid, info in list(snap.items())[:10]:
            state = escape(str(info["state"]).upper())
            fails = info["failures"]
            lines.append(f"• <code>{escape(pid)}</code> · <b>{state}</b> (failures: {fails})")
    await message.answer("\n".join(lines))


@router.message(Command("disable_provider", "enable_provider"))
async def handle_toggle_provider(
    message: Message,
    compat_registry: CompatibilityRegistry | None = None,
    circuit_breaker: ProviderCircuitBreaker | None = None,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Enable or disable a provider_id in the registry and reset circuit breaker."""
    text = (message.text or "").strip()
    parts = text.split(maxsplit=1)
    is_disable = parts[0].lower().startswith("/disable_provider")
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("⚠️ Usage: <code>/disable_provider &lt;provider_id&gt;</code>")
        return

    provider_id = parts[1].strip()
    target_status: ProviderStatus = "disabled" if is_disable else "verified"
    updated = (
        compat_registry.set_status(provider_id, target_status)
        if compat_registry is not None
        else False
    )
    if not updated:
        await message.answer(f"⚠️ Provider <code>{escape(provider_id)}</code> not found")
        return

    if not is_disable and circuit_breaker is not None:
        circuit_breaker.reset(provider_id)

    uid = message.from_user.id if message.from_user else 0
    if admin_repo is not None:
        await admin_repo.set_provider_status(provider_id=provider_id, status=target_status)
        if uid:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command=parts[0],
                payload={"provider_id": provider_id, "status": target_status},
            )

    badge = "🛑 <b>DISABLED</b>" if is_disable else "✅ <b>VERIFIED</b>"
    await message.answer(
        f"🌐 <b>Provider Updated:</b> <code>{escape(provider_id)}</code>\n"
        f"{badge} · Admin <code>{uid}</code>"
    )


@router.message(Command("cookies_status"))
async def handle_cookies_status(
    message: Message,
    settings: Settings | None = None,
    admin_repo: AdminRepository | None = None,
) -> None:
    """Report operator-managed cookies.txt health without exposing cookie values."""
    cookies_path = settings.operator_cookies_path if settings else None
    health = validate_netscape_cookies_file(cookies_path)
    uid = message.from_user.id if message.from_user else 0
    if admin_repo is not None and uid:
        await admin_repo.record_audit_log(admin_user_id=uid, command="/cookies_status")

    icon = "✅" if health.is_valid else "⚠️"
    await message.answer(
        f"🍪 <b>Operator Cookies:</b> {icon} <b>{escape(health.status.upper())}</b>\n"
        f"🧾 {escape(health.detail)}\n"
        f"🔒 Configured: <b>{'Yes' if health.configured else 'No'}</b>"
    )


@router.callback_query(F.data.startswith("adm:"))
async def handle_admin_callback(
    callback: CallbackQuery,
    admin_repo: AdminRepository | None = None,
    user_repo: UserRepository | None = None,
    redis_client: Redis | None = None,
    compat_registry: CompatibilityRegistry | None = None,
    circuit_breaker: ProviderCircuitBreaker | None = None,
    settings: Settings | None = None,
    bot_started_at: float | None = None,
) -> None:
    """Handle inline admin control card, provider, queue, user, cache, and broadcast actions."""
    if not isinstance(callback.message, Message):
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    action = (callback.data or "").split(":", 1)[1]
    uid = callback.from_user.id

    if action.startswith("bc_no:"):
        tok = action.split(":", 1)[1]
        status_bc, _ = await _consume_owned_broadcast_draft(
            tok=tok, uid=uid, redis_client=redis_client
        )
        if status_bc == "MISSING":
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("Broadcast draft expired or unavailable.", show_alert=True)
            return
        if status_bc == "FORBIDDEN":
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer(
                    "Only the draft owner can cancel this broadcast.", show_alert=True
                )
            return
        await safe_edit_message(
            callback.message,
            f"📣 <b>Broadcast Cancelled</b>\n🛑 <b>CANCELLED</b> · Admin <code>{uid}</code>",
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer("Cancelled")
        return

    if action == "bc_help":
        await safe_edit_message(
            callback.message,
            "📣 <b>Broadcast to Users &amp; Groups</b>\n\n"
            "<blockquote>Send <code>/broadcast &lt;your message&gt;</code> in this private chat.\n"
            "You can choose <b>Users</b>, <b>Groups</b>, or <b>Both</b> "
            "before sending.</blockquote>",
            reply_markup=_admin_back_keyboard(),
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action.startswith(("bc_ok:", "bc_groups:", "bc_all:")):
        mode, tok = action.split(":", 1)
        status_bc, draft_text = await _consume_owned_broadcast_draft(
            tok=tok, uid=uid, redis_client=redis_client
        )
        if status_bc == "MISSING" or draft_text is None:
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("Broadcast draft expired or unavailable.", show_alert=True)
            return
        if status_bc == "FORBIDDEN":
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer(
                    "Only the draft owner can execute this broadcast.", show_alert=True
                )
            return

        bot = callback.bot
        if bot is None:
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("Bot unavailable.", show_alert=True)
            return

        target_ids: list[int] = []
        if user_repo is not None:
            if mode in {"bc_ok", "bc_all"}:
                target_ids.extend(await user_repo.list_broadcast_user_ids())
            if mode in {"bc_groups", "bc_all"}:
                list_grp_fn = getattr(user_repo, "list_active_group_ids", None)
                if callable(list_grp_fn):
                    res = list_grp_fn()
                    grp_ids = await res if inspect.isawaitable(res) else res
                    if isinstance(grp_ids, list):
                        target_ids.extend(grp_ids)
        target_ids = list(dict.fromkeys(target_ids))

        await safe_edit_message(
            callback.message,
            f"📣 <b>Broadcasting...</b> · <b>{len(target_ids)}</b> targets",
        )

        sent, blocked_skipped, failed = await execute_throttled_broadcast(
            bot=bot,
            user_ids=target_ids,
            text=draft_text,
        )
        if admin_repo is not None:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command="/broadcast",
                payload={
                    "mode": mode,
                    "recipients": len(target_ids),
                    "sent": sent,
                    "blocked_skipped": blocked_skipped,
                    "failed": failed,
                },
            )
        await safe_edit_message(
            callback.message,
            f"📣 <b>Broadcast Complete</b> · Total: <b>{len(target_ids)}</b>\n"
            f"✅ Sent: <b>{sent}</b> · 🚫 Blocked/Skipped: <b>{blocked_skipped}</b> · "
            f"⚠️ Failed: <b>{failed}</b>\n"
            f"🧾 <b>LOGGED</b> · Admin <code>{uid}</code>",
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer("Broadcast finished")
        return

    if action == "system":
        card = await _render_system_card(admin_repo, redis_client, compat_registry, circuit_breaker)
        await safe_edit_message(callback.message, card, reply_markup=_admin_back_keyboard())
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "providers":
        card, kb = _render_providers_panel(compat_registry, circuit_breaker)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action.startswith("prov_toggle:"):
        pid = action.split(":", 1)[1]
        if compat_registry is not None and pid in compat_registry.entries:
            cur = compat_registry.entries[pid].status
            target: ProviderStatus = "verified" if cur == "disabled" else "disabled"
            compat_registry.set_status(pid, target)
            if redis_client is not None:
                with contextlib.suppress(Exception):
                    if target == "disabled":
                        await cast(Any, redis_client).sadd("providers:disabled", pid)
                    else:
                        await cast(Any, redis_client).srem("providers:disabled", pid)
            if target == "verified" and circuit_breaker is not None:
                circuit_breaker.reset(pid)
            if admin_repo is not None:
                await admin_repo.set_provider_status(provider_id=pid, status=target)
                await admin_repo.record_audit_log(
                    admin_user_id=uid,
                    command="cb:prov_toggle",
                    payload={"provider_id": pid, "status": target},
                )
        card, kb = _render_providers_panel(compat_registry, circuit_breaker)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Updated {pid}")
        return

    if action.startswith("prov_reset:"):
        pid = action.split(":", 1)[1]
        if circuit_breaker is not None:
            circuit_breaker.reset(pid)
        if admin_repo is not None:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command="cb:prov_reset",
                payload={"provider_id": pid},
            )
        card, kb = _render_providers_panel(compat_registry, circuit_breaker)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Reset circuit for {pid}")
        return

    if action == "queue":
        card, kb = await _render_queue_panel(admin_repo, redis_client)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "clear_failed":
        removed_db = await admin_repo.clear_failed_jobs() if admin_repo is not None else 0
        removed_redis = await clear_recent_failures(redis_client)
        removed = removed_db + removed_redis
        if admin_repo is not None:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command="cb:clear_failed",
                payload={"removed_db": removed_db, "removed_redis": removed_redis},
            )
        card, kb = await _render_queue_panel(admin_repo, redis_client)
        await safe_edit_message(
            callback.message,
            f"{card}\n\n🧹 Cleared <b>{removed}</b> failed record(s).",
            reply_markup=kb,
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Cleared {removed} failed record(s)")
        return

    if action == "drain_queues":
        drained = 0
        inflight = 0
        if redis_client is not None:
            from core.queue.job_queue import RedisJobQueue

            with contextlib.suppress(Exception):
                drained, inflight = await RedisJobQueue(redis_client).drain_pending_queues()
        if admin_repo is not None:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command="cb:drain_queues",
                payload={"drained": drained, "inflight": inflight},
            )
        card, kb = await _render_queue_panel(admin_repo, redis_client)
        await safe_edit_message(
            callback.message,
            f"{card}\n\n🗑 Drained <b>{drained}</b> pending queued task(s) "
            f"(<b>{inflight}</b> still in-flight).",
            reply_markup=kb,
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Drained {drained} queued task(s)")
        return

    if action == "clear_stuck":
        cleared = (
            await admin_repo.clear_stuck_jobs(older_than_minutes=30)
            if admin_repo is not None
            else 0
        )
        if admin_repo is not None:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command="cb:clear_stuck",
                payload={"cleared": cleared},
            )
        card, kb = await _render_queue_panel(admin_repo, redis_client)
        await safe_edit_message(
            callback.message,
            f"{card}\n\n🧹 Cleared <b>{cleared}</b> stuck job(s).",
            reply_markup=kb,
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Cleared {cleared} stuck job(s)")
        return

    if action == "users":
        card, kb = await _render_users_panel(user_repo)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "groups":
        card, kb = await _render_groups_panel(admin_repo)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "failures":
        card, kb = await _render_failures_panel(admin_repo, redis_client)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "referrals":
        card, kb = await _render_referrals_panel(admin_repo, user_repo)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "withdrawals":
        card, kb = await _render_withdrawals_panel(admin_repo)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action.startswith(("wd_approve:", "wd_reject:")):
        approve = action.startswith("wd_approve:")
        raw_wd_id = action.split(":", 1)[1]
        if raw_wd_id.isdigit() and admin_repo is not None:
            wd_id = int(raw_wd_id)
            ok, wd = await admin_repo.resolve_star_withdrawal(
                withdrawal_id=wd_id,
                approve=approve,
                admin_user_id=uid,
            )
            if ok:
                await admin_repo.record_audit_log(
                    admin_user_id=uid,
                    command="cb:wd_approve" if approve else "cb:wd_reject",
                    payload={"withdrawal_id": wd_id, "approved": approve},
                )
                bot = callback.bot
                if bot is not None and wd is not None:
                    status_word = "Approved" if approve else "Rejected (stars refunded)"
                    target_bot = bot
                    target_uid = wd.user_id
                    target_amt = wd.amount_stars

                    async def _send_wd_notify() -> object:
                        return await target_bot.send_message(
                            chat_id=target_uid,
                            text=(
                                f"⭐ <b>Withdrawal #{wd_id} {status_word}</b>\n"
                                f"Amount: <b>{target_amt} ⭐</b>"
                            ),
                        )

                    sent_notify = await send_with_flood_guard(
                        _send_wd_notify,
                        scope="wd_notify",
                        chat_id=target_uid,
                        max_wait_seconds=5.0,
                        retry_once=True,
                    )
                    if sent_notify is None:
                        await admin_repo.record_audit_log(
                            admin_user_id=uid,
                            command="cb:wd_notify_failed",
                            payload={"withdrawal_id": wd_id, "user_id": target_uid},
                        )
                with contextlib.suppress(TelegramBadRequest):
                    await callback.answer("Approved" if approve else "Rejected & refunded")
            else:
                with contextlib.suppress(TelegramBadRequest):
                    await callback.answer("Request already processed or missing.", show_alert=True)
        card, kb = await _render_withdrawals_panel(admin_repo)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        return

    if action.startswith(("user_ban:", "user_unban:")):
        is_ban = action.startswith("user_ban:")
        raw_id = action.split(":", 1)[1]
        if raw_id.lstrip("-").isdigit() and user_repo is not None:
            target_id = int(raw_id)
            await user_repo.set_user_banned(target_id, is_ban)
            if admin_repo is not None:
                await admin_repo.record_audit_log(
                    admin_user_id=uid,
                    command="cb:user_ban" if is_ban else "cb:user_unban",
                    payload={"target_user_id": target_id, "is_banned": is_ban},
                )
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("User banned" if is_ban else "User unbanned")
        else:
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("User unavailable", show_alert=True)
        card, kb = await _render_users_panel(user_repo)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        return

    if action.startswith("user_reset_rl:"):
        raw_id = action.split(":", 1)[1]
        if raw_id.lstrip("-").isdigit() and redis_client is not None:
            await redis_client.delete(f"rl:user:{int(raw_id)}")
            if admin_repo is not None:
                await admin_repo.record_audit_log(
                    admin_user_id=uid,
                    command="cb:user_reset_rl",
                    payload={"target_user_id": int(raw_id)},
                )
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("Rate limit reset")
        else:
            with contextlib.suppress(TelegramBadRequest):
                await callback.answer("Redis unavailable", show_alert=True)
        return

    if action == "cache":
        card, kb = await _render_cache_panel(redis_client)
        await safe_edit_message(callback.message, card, reply_markup=kb)
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer()
        return

    if action == "purge_cache":
        deleted = await _purge_safe_cache_keys(redis_client)
        if admin_repo is not None:
            await admin_repo.record_audit_log(
                admin_user_id=uid,
                command="cb:purge_cache",
                payload={"deleted_keys": deleted},
            )
        card, kb = await _render_cache_panel(redis_client)
        await safe_edit_message(
            callback.message,
            f"{card}\n\n🧹 Purged <b>{deleted}</b> safe cache key(s).",
            reply_markup=kb,
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Purged {deleted} key(s)")
        return

    if action == "pause":
        await set_bot_paused(redis_client, True)
        if admin_repo is not None:
            await admin_repo.record_audit_log(admin_user_id=uid, command="cb:pause")
    elif action == "resume":
        await set_bot_paused(redis_client, False)
        if admin_repo is not None:
            await admin_repo.record_audit_log(admin_user_id=uid, command="cb:resume")
    elif action == "cookies":
        health = validate_netscape_cookies_file(
            settings.operator_cookies_path if settings else None
        )
        with contextlib.suppress(TelegramBadRequest):
            await callback.answer(f"Cookies: {health.status} ({health.detail})", show_alert=True)
        return

    paused = await is_bot_paused(redis_client)
    card = await _render_stats_card(
        admin_repo,
        redis_client,
        compat_registry,
        bot=callback.bot,
        settings=settings,
        bot_started_at=bot_started_at,
    )
    card += f"\n✅ <b>UPDATED</b> · Admin <code>{uid}</code>"
    await safe_edit_message(callback.message, card, reply_markup=_admin_menu_keyboard(paused))
    with contextlib.suppress(TelegramBadRequest):
        await callback.answer()
