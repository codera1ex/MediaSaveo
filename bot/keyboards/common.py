"""Symmetrical common inline keyboards for start, help, limits, and force-join."""

from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def build_start_keyboard(bot_username: str | None = None) -> InlineKeyboardMarkup:
    """Build the clean symmetrical /start navigation keyboard."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="Command Guide", callback_data="menu:help"),
            InlineKeyboardButton(text="Limits & Rules", callback_data="menu:limits"),
        ],
        [
            InlineKeyboardButton(text="Active Status", callback_data="menu:status"),
            InlineKeyboardButton(text="Invite & Earn ⭐", callback_data="menu:referral"),
        ],
    ]
    if bot_username:
        cleaned = bot_username.strip().lstrip("@")
        if cleaned:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Add to Group",
                        url=f"https://t.me/{cleaned}?startgroup=true",
                    )
                ]
            )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_help_keyboard() -> InlineKeyboardMarkup:
    """Build navigation keyboard for /help view."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Limits & Rules", callback_data="menu:limits"),
                InlineKeyboardButton(text="Home", callback_data="menu:start"),
            ],
        ]
    )


def build_limits_keyboard() -> InlineKeyboardMarkup:
    """Build navigation keyboard for /limits view."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Command Guide", callback_data="menu:help"),
                InlineKeyboardButton(text="Home", callback_data="menu:start"),
            ],
        ]
    )


def build_status_keyboard() -> InlineKeyboardMarkup:
    """Build navigation keyboard for inline menu:status view."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Refresh", callback_data="menu:status"),
                InlineKeyboardButton(text="Home", callback_data="menu:start"),
            ],
        ]
    )


def build_referral_keyboard(invite_link: str | None = None) -> InlineKeyboardMarkup:
    """Build navigation keyboard for referral / stars / withdraw view."""
    rows: list[list[InlineKeyboardButton]] = []
    if invite_link:
        share_url = (
            f"https://t.me/share/url?url={quote(invite_link, safe='')}"
            "&text=Download%20videos%20and%20audio%20fast%20with%20Media%20Saveo!"
        )
        rows.append([InlineKeyboardButton(text="Share Invite Link", url=share_url)])
    rows.append([InlineKeyboardButton(text="Withdraw (15+ ⭐)", callback_data="ref:withdraw")])
    rows.append(
        [
            InlineKeyboardButton(text="Refresh", callback_data="menu:referral"),
            InlineKeyboardButton(text="Home", callback_data="menu:start"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_force_join_keyboard(channel_url: str | None) -> InlineKeyboardMarkup:
    """Build symmetrical Force-Join prompt keyboard with Join + I Joined buttons."""
    rows: list[list[InlineKeyboardButton]] = []
    if channel_url:
        rows.append([InlineKeyboardButton(text="Join Channel", url=channel_url)])
    rows.append([InlineKeyboardButton(text="I Joined — Verify", callback_data="fj:verify")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
