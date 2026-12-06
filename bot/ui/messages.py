"""Dark-matte glassmorphic HTML message builders for Media Saveo."""

from html import escape

from bot.services.job_facade import JobStatusSnapshot
from core.contracts.media import DiscoveryResult, MediaItem


def format_duration(seconds: int | None) -> str:
    """Format duration seconds as MM:SS or HH:MM:SS."""
    if seconds is None or seconds < 0:
        return "Live / Unknown"
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def build_start_message(first_name: str | None = None) -> str:
    """Build a short, point-to-point welcome card."""
    greeting = f"Hey <b>{escape(first_name)}</b>" if first_name else "Welcome"
    return (
        "<b>Media Saveo Bot</b>\n"
        f"{greeting} — send any public link to download video, audio, or files.\n\n"
        "<blockquote>"
        "• <code>&lt;url&gt;</code> — Pick quality &amp; download\n"
        "• <code>/audio &lt;url&gt;</code> — Fast MP3 audio\n"
        "• <code>/referral</code> — Earn <b>2 ⭐</b> per invite\n"
        "• <code>/status</code> — Active queue"
        "</blockquote>"
    )


def build_help_message() -> str:
    """Build a short, point-to-point command guide."""
    return (
        "<b>Help &amp; Usage</b>\n\n"
        "<blockquote>"
        "• <code>&lt;url&gt;</code> — Download media\n"
        "• <code>/audio &lt;url&gt;</code> — MP3 audio\n"
        "• <code>/referral</code> — Invite &amp; earn stars\n"
        "• <code>/status</code> / <code>/cancel</code> — Queue control"
        "</blockquote>\n\n"
        "<blockquote>"
        "• Max file size: <code>2 GB</code>\n"
        "• TeraBox files auto-delete in <code>1 hour</code>"
        "</blockquote>"
    )


def build_limits_message() -> str:
    """Build a short, point-to-point limits card."""
    return (
        "<b>Limits &amp; Rules</b>\n\n"
        "<blockquote>"
        "• Bot API: up to <b>50 MB</b> · MTProto: up to <b>2 GB</b>\n"
        "• Active jobs: <b>2</b> per user\n"
        "• TeraBox auto-delete: <b>1 hour</b>"
        "</blockquote>"
    )


def build_channel_locked_card(channel_url: str | None = None) -> str:
    """Build the Force-Join locked prompt card."""
    channel_hint = (
        f'Join <a href="{escape(channel_url)}">our official channel</a> and tap '
        "<b>I Joined — Verify</b> to unlock instant downloads."
        if channel_url
        else "Join our official channel and tap <b>I Joined — Verify</b> to unlock downloads."
    )
    return (
        "🔒 <b>Channel Membership Required</b>\n\n"
        f"<blockquote>{channel_hint}</blockquote>\n"
        "<i>Access stays unlocked as long as you remain subscribed.</i>"
    )


def build_single_item_card(item: MediaItem, provider_id: str) -> str:
    """Build a crisp glassmorphic media selection card for a single item."""
    safe_title = escape(item.title[:160])
    safe_provider = escape(provider_id)
    duration = format_duration(item.duration_seconds)
    return (
        f"🎬 <b>{safe_title}</b>\n\n"
        "<blockquote>"
        f"🏷 Source: <code>{safe_provider}</code>\n"
        f"⏱ Duration: <code>{escape(duration)}</code>"
        "</blockquote>\n"
        "Select your preferred format below:"
    )


def build_multi_item_page_card(
    discovery: DiscoveryResult,
    *,
    page: int = 0,
    page_size: int = 5,
) -> str:
    """Build a paginated multi-item selection card."""
    total_items = len(discovery.items)
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    end = min(start + page_size, total_items)

    lines = [
        f"📚 <b>Found {discovery.total_available_count} media items</b>  ·  "
        f"Page <code>{safe_page + 1}/{total_pages}</code>",
        f"🏷 Source: <code>{escape(discovery.provider_id)}</code>",
        "",
        "<blockquote>",
    ]
    for idx in range(start, end):
        item = discovery.items[idx]
        duration = format_duration(item.duration_seconds)
        lines.append(
            f"<b>{idx + 1}.</b> {escape(item.title[:70])}  ·  <code>{escape(duration)}</code>"
        )
    lines.append("</blockquote>")
    lines.append("")
    lines.append("Tap a number below to pick quality:")
    return "\n".join(lines)


def build_error_card(user_message: str) -> str:
    """Build a clean, user-safe HTML error card with support contact."""
    return (
        f"⚠️ <b>Unable to Process</b>\n\n"
        f"<blockquote>{escape(user_message)}</blockquote>\n"
        "💬 Need help? Contact @halocaine"
    )


def build_status_card(jobs: list[JobStatusSnapshot]) -> str:
    """Build a clean /status card listing active user jobs."""
    if not jobs:
        return (
            "📊 <b>Active Jobs</b>  ·  <code>Idle</code>\n\n"
            "<blockquote>You have no active downloads right now.\n"
            "Send any supported link to start.</blockquote>"
        )

    lines = [f"📊 <b>Active Jobs</b>  ·  <code>{len(jobs)} running</code>", "", "<blockquote>"]
    for idx, job in enumerate(jobs, start=1):
        title = escape((job.title or "Media download")[:60])
        stage = escape(job.stage)
        pct = f" ({job.progress_pct}%)" if job.progress_pct is not None else ""
        lines.append(f"<b>{idx}.</b> {title} — <code>{stage}{pct}</code>")
    lines.append("</blockquote>")
    return "\n".join(lines)


def build_referral_card(
    *,
    referral_code: str,
    referral_count: int,
    referral_bonus_quota: int,
    star_balance: int = 0,
    pending_withdrawals: int = 0,
    invite_link: str | None = None,
    per_ref_bonus: int = 2,
) -> str:
    """Build the personal referral, stars balance, and withdrawal card."""
    boost = max(0, referral_bonus_quota) * max(0, per_ref_bonus)
    link_block = (
        f"🔗 <code>{escape(invite_link)}</code>"
        if invite_link
        else f"🏷 Code: <code>{escape(referral_code)}</code>"
    )
    pending_line = (
        f"\n• Pending Withdrawals: <b>{pending_withdrawals}</b>"
        if pending_withdrawals > 0
        else ""
    )
    return (
        "🎁 <b>Invite &amp; Earn Stars</b>\n\n"
        "<blockquote>"
        f"• Friends Invited: <b>{referral_count}</b>\n"
        f"• Star Balance: <b>{star_balance} ⭐</b> (Unlimited)\n"
        f"• Reward: <b>1 Ref = 2 ⭐</b> · Min Withdraw: <b>15 ⭐</b>\n"
        f"• Speed Boost: <b>+{boost}</b> req/min{pending_line}"
        "</blockquote>\n\n"
        f"<blockquote>{link_block}</blockquote>\n"
        "<i>Stars credit once your friend joins the required channel. Use /withdraw to redeem.</i>"
    )
