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
    """Build the dark-matte glassmorphic welcome card."""
    greeting = f"Hey <b>{escape(first_name)}</b>" if first_name else "Welcome"
    return (
        "<b>Media Saveo Bot</b>  ·  <code>HD Engine</code>\n"
        f"{greeting} — drop any public media link and receive clean video, audio, or files.\n\n"
        "<blockquote>"
        "<b>Supported Platforms</b>\n"
        "• YouTube, Shorts, Reels &amp; TikTok\n"
        "• Instagram, X (Twitter) &amp; Pinterest\n"
        "• TeraBox (<code>1h auto-delete</code>) &amp; Direct Links"
        "</blockquote>\n\n"
        "<blockquote>"
        "<b>Quick Actions</b>\n"
        "<code>Paste URL</code> — Choose quality &amp; format\n"
        "<code>/audio &lt;url&gt;</code> — Fast MP3 audio extraction\n"
        "<code>/status</code> — Check your active queue"
        "</blockquote>"
    )


def build_help_message() -> str:
    """Build the scannable command & workflow guide card."""
    return (
        "<b>Help &amp; Usage</b>  ·  <code>Media Saveo</code>\n\n"
        "<blockquote>"
        "<b>Media Extraction</b>\n"
        "• <code>&lt;url&gt;</code> — Auto-detect &amp; pick quality\n"
        "• <code>/dl &lt;url&gt;</code> — Force link extraction\n"
        "• <code>/audio &lt;url&gt;</code> — Extract MP3 audio\n"
        "• <code>/status</code> — View active jobs\n"
        "• <code>/cancel</code> — Cancel active jobs"
        "</blockquote>\n\n"
        "<blockquote>"
        "<b>Limits &amp; Retention</b>\n"
        "• Max file size: <code>2 GB</code> (standard up to <code>50 MB</code>)\n"
        "• Public links only — TeraBox auto-deletes after <code>1 hour</code>"
        "</blockquote>"
    )


def build_limits_message() -> str:
    """Build the limits & delivery rules card."""
    return (
        "<b>Limits &amp; Delivery Rules</b>  ·  <code>Runtime</code>\n\n"
        "<blockquote>"
        "<b>Transfer &amp; Queue</b>\n"
        "• Standard Bot API delivery up to <b>50 MB</b>\n"
        "• Large MTProto files up to <b>2 GB</b>\n"
        "• Up to <b>2</b> concurrent active jobs per user\n"
        "• Multi-item links use paginated selection"
        "</blockquote>\n\n"
        "<blockquote>"
        "<b>Retention</b>\n"
        "• Zero-retention temp files wiped after delivery\n"
        "• TeraBox files auto-delete in chat after <b>1 hour</b>"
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
    """Build a clean, user-safe HTML error card."""
    return f"⚠️ <b>Unable to Process</b>\n\n<blockquote>{escape(user_message)}</blockquote>"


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
    invite_link: str | None = None,
    per_ref_bonus: int = 2,
) -> str:
    """Build the personal referral & quota boost card."""
    boost = max(0, referral_bonus_quota) * max(0, per_ref_bonus)
    link_block = (
        f"🔗 <b>Your Invite Link</b>\n<code>{escape(invite_link)}</code>"
        if invite_link
        else f"🏷 <b>Your Referral Code</b>\n<code>{escape(referral_code)}</code>"
    )
    return (
        "🎁 <b>Invite &amp; Earn</b>  ·  <code>Referral Program</code>\n\n"
        "<blockquote>"
        f"• Friends Invited: <b>{referral_count}</b>\n"
        f"• Rate-Limit Boost: <b>+{boost}</b> req/min"
        "</blockquote>\n\n"
        f"<blockquote>{link_block}</blockquote>\n"
        "<i>Share your link — each new user who joins gives you extra speed quota.</i>"
    )
