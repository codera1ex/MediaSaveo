"""Admin RBAC helper and aiogram filter for owner-only private-DM commands (ADM-01)."""

from aiogram.filters import BaseFilter
from aiogram.types import CallbackQuery, Message


def is_admin_user(user_id: int | None, admin_user_ids: list[int] | set[int]) -> bool:
    """Return True strictly when user_id is in the configured ADMIN_USER_IDS allowlist."""
    if user_id is None:
        return False
    return user_id in admin_user_ids


def _is_private_admin_context(event: Message | CallbackQuery) -> bool:
    """Return False when an admin command/callback is invoked in a non-private chat."""
    chat = (
        getattr(event, "chat", None)
        if isinstance(event, Message)
        else getattr(getattr(event, "message", None), "chat", None)
    )
    chat_type = getattr(chat, "type", None)
    return not (isinstance(chat_type, str) and chat_type.lower() != "private")


class AdminOnlyFilter(BaseFilter):
    """aiogram Filter enforcing ADMIN_USER_IDS RBAC strictly in private DM."""

    async def __call__(
        self,
        event: Message | CallbackQuery,
        admin_user_ids: list[int] | None = None,
    ) -> bool:
        user_id = event.from_user.id if event.from_user else None
        if not is_admin_user(user_id, admin_user_ids or []):
            return False
        return _is_private_admin_context(event)
