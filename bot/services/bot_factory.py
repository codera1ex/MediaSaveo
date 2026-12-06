"""Shared aiogram Bot factory supporting standard and Local Bot API servers."""

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode

from core.config import Settings


def build_bot_from_settings(settings: Settings) -> Bot:
    """Create an aiogram Bot configured for standard or local Telegram Bot API server."""
    base_url = getattr(settings, "telegram_api_base_url", None)
    session: AiohttpSession | None = None
    if isinstance(base_url, str) and base_url.strip():
        cleaned = base_url.strip().rstrip("/")
        session = AiohttpSession(api=TelegramAPIServer.from_base(cleaned, is_local=True))
    return Bot(
        token=settings.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        session=session,
    )
