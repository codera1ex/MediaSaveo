"""User /status and /cancel command handlers."""

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.keyboards.common import build_status_keyboard
from bot.services.job_facade import BotJobService
from bot.services.telegram_retry import send_with_flood_guard
from bot.ui.messages import build_status_card

router = Router(name="status")


@router.message(Command("status"))
async def handle_status(
    message: Message,
    job_service: BotJobService | None = None,
) -> None:
    """Display active jobs for the current user."""
    if message.from_user is None:
        return
    if job_service is None:
        await send_with_flood_guard(
            lambda: message.answer(build_status_card([]), reply_markup=build_status_keyboard()),
            scope="status_cmd",
            chat_id=message.chat.id,
        )
        return

    jobs = await job_service.list_user_jobs(user_id=message.from_user.id)
    await send_with_flood_guard(
        lambda: message.answer(build_status_card(jobs), reply_markup=build_status_keyboard()),
        scope="status_cmd",
        chat_id=message.chat.id,
    )


@router.message(Command("cancel"))
async def handle_cancel(
    message: Message,
    job_service: BotJobService | None = None,
) -> None:
    """Cancel all active jobs for the current user."""
    if message.from_user is None:
        return
    if job_service is None:
        await message.answer("<b>Cancel</b>\n\n<blockquote>No active jobs to cancel.</blockquote>")
        return

    cancelled = await job_service.cancel_all_user_jobs(user_id=message.from_user.id)
    if cancelled == 0:
        await message.answer("<b>Cancel</b>\n\n<blockquote>No active jobs to cancel.</blockquote>")
    else:
        await message.answer(
            f"<b>Cancelled</b>\n\n<blockquote>Cancelled {cancelled} active job(s).</blockquote>"
        )
