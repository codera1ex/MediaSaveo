"""Regression tests for L1-L3: adm:providers, broadcast draft ownership, safe defaults."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message
from pydantic import SecretStr, ValidationError

from bot.handlers.admin import _PENDING_BROADCASTS, handle_admin_callback
from bot.middlewares.auth_admin import AdminOnlyFilter
from core.config import Settings
from core.providers.compatibility_registry import CompatibilityRegistry, ProviderEntry
from core.queue.circuit_breaker import ProviderCircuitBreaker

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_l1_adm_providers_opens_provider_panel_and_blocks_non_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telemetry_spy = AsyncMock()
    monkeypatch.setattr("bot.handlers.admin.collect_live_telemetry", telemetry_spy)

    # Non-admin blocked by AdminOnlyFilter
    filt = AdminOnlyFilter()
    non_admin_cb = MagicMock(spec=CallbackQuery)
    non_admin_cb.from_user = SimpleNamespace(id=999999)
    assert await filt(non_admin_cb, admin_user_ids=[1001]) is False

    # Admin accesses adm:providers -> shows live registry & breaker state without stats refresh
    compat = CompatibilityRegistry(
        entries={
            "ytdlp": ProviderEntry(
                provider_id="ytdlp",
                display_name="yt-dlp",
                tier="tier1",
                status="disabled",
                domains=("youtube.com",),
            )
        }
    )
    cb = ProviderCircuitBreaker(failure_threshold=2)
    cb.record_failure("terabox", error="timeout")

    msg = MagicMock(spec=Message)
    msg.photo = None
    msg.text = "old"
    msg.edit_text = AsyncMock()

    admin_cb = MagicMock(spec=CallbackQuery)
    admin_cb.from_user = SimpleNamespace(id=1001)
    admin_cb.data = "adm:providers"
    admin_cb.message = msg
    admin_cb.answer = AsyncMock()

    await handle_admin_callback(
        admin_cb,
        admin_repo=None,
        user_repo=None,
        redis_client=None,
        compat_registry=compat,
        circuit_breaker=cb,
    )
    telemetry_spy.assert_not_awaited()
    rendered = msg.edit_text.call_args.args[0]
    assert "Provider Controls" in rendered
    assert "ytdlp" in rendered
    assert "DISABLED" in rendered
    assert "terabox" in rendered

    # Missing registries handled safely without crashing
    msg.edit_text.reset_mock()
    await handle_admin_callback(
        admin_cb,
        admin_repo=None,
        user_repo=None,
        redis_client=None,
        compat_registry=None,
        circuit_breaker=None,
    )
    assert "Provider Controls" in msg.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_l2_broadcast_draft_ownership_enforced_before_delete_or_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exec_bc = AsyncMock(return_value=(1, 0, 0))
    monkeypatch.setattr("bot.handlers.admin.execute_throttled_broadcast", exec_bc)

    _PENDING_BROADCASTS.clear()
    _PENDING_BROADCASTS["tok_owner"] = (1001, "Hello everyone")

    other_msg = MagicMock(spec=Message)
    other_msg.photo = None
    other_msg.text = "confirm"
    other_msg.edit_text = AsyncMock()

    # Different admin cannot delete draft via bc_no
    cb_other_cancel = MagicMock(spec=CallbackQuery)
    cb_other_cancel.from_user = SimpleNamespace(id=2002)
    cb_other_cancel.data = "adm:bc_no:tok_owner"
    cb_other_cancel.message = other_msg
    cb_other_cancel.answer = AsyncMock()
    await handle_admin_callback(cb_other_cancel, admin_repo=None, user_repo=None, redis_client=None)
    assert "tok_owner" in _PENDING_BROADCASTS
    assert cb_other_cancel.answer.call_args.kwargs.get("show_alert") is True

    # Different admin cannot execute draft via bc_ok AND draft stays intact
    cb_other_exec = MagicMock(spec=CallbackQuery)
    cb_other_exec.from_user = SimpleNamespace(id=2002)
    cb_other_exec.data = "adm:bc_ok:tok_owner"
    cb_other_exec.message = other_msg
    cb_other_exec.answer = AsyncMock()
    cb_other_exec.bot = MagicMock()
    await handle_admin_callback(cb_other_exec, admin_repo=None, user_repo=None, redis_client=None)
    exec_bc.assert_not_awaited()
    assert "tok_owner" in _PENDING_BROADCASTS

    # Missing/expired draft handled safely
    cb_missing = MagicMock(spec=CallbackQuery)
    cb_missing.from_user = SimpleNamespace(id=1001)
    cb_missing.data = "adm:bc_no:missing_tok"
    cb_missing.message = other_msg
    cb_missing.answer = AsyncMock()
    await handle_admin_callback(cb_missing, admin_repo=None, user_repo=None, redis_client=None)
    assert cb_missing.answer.call_args.kwargs.get("show_alert") is True

    # Owner CAN execute draft
    cb_owner_exec = MagicMock(spec=CallbackQuery)
    cb_owner_exec.from_user = SimpleNamespace(id=1001)
    cb_owner_exec.data = "adm:bc_ok:tok_owner"
    cb_owner_exec.message = other_msg
    cb_owner_exec.answer = AsyncMock()
    cb_owner_exec.bot = MagicMock()
    user_repo = MagicMock()
    user_repo.list_broadcast_user_ids = AsyncMock(return_value=[501])
    await handle_admin_callback(
        cb_owner_exec, admin_repo=None, user_repo=user_repo, redis_client=None
    )
    exec_bc.assert_awaited_once()
    assert "tok_owner" not in _PENDING_BROADCASTS

    # Owner CAN cancel their own draft
    _PENDING_BROADCASTS["tok_cancel"] = (1001, "Cancel me")
    cb_owner_cancel = MagicMock(spec=CallbackQuery)
    cb_owner_cancel.from_user = SimpleNamespace(id=1001)
    cb_owner_cancel.data = "adm:bc_no:tok_cancel"
    cb_owner_cancel.message = other_msg
    cb_owner_cancel.answer = AsyncMock()
    await handle_admin_callback(cb_owner_cancel, admin_repo=None, user_repo=None, redis_client=None)
    assert "tok_cancel" not in _PENDING_BROADCASTS


def test_l3_production_config_and_compose_reject_weak_defaults() -> None:
    # Default development mode remains compatible for local/test workflows
    dev_settings = Settings(bot_token=SecretStr("123456:TESTTOKEN"))
    assert dev_settings.app_env == "development"

    # Production mode rejects placeholder database_url without leaking secret value
    with pytest.raises(ValidationError) as exc_db:
        Settings(
            app_env="production",
            bot_token=SecretStr("123456:TESTTOKEN"),
            database_url="postgresql+asyncpg://mediasaveo:change_me@localhost:5432/mediasaveo",
            redis_url="redis://:StrongRedisPass123!@localhost:6379/0",
        )
    assert "DATABASE_URL" in str(exc_db.value)
    assert "change_me" not in str(exc_db.value)

    # Production mode rejects placeholder redis_url without leaking secret value
    with pytest.raises(ValidationError) as exc_rd:
        Settings(
            app_env="production",
            bot_token=SecretStr("123456:TESTTOKEN"),
            database_url="postgresql+asyncpg://mediasaveo:StrongPgPass123!@localhost:5432/mediasaveo",
            redis_url="redis://:change_me@localhost:6379/0",
        )
    assert "REDIS_URL" in str(exc_rd.value)
    assert "change_me" not in str(exc_rd.value)

    # Valid production credentials pass
    prod_settings = Settings(
        app_env="production",
        bot_token=SecretStr("123456:TESTTOKEN"),
        database_url="postgresql+asyncpg://mediasaveo:StrongPgPass123!@localhost:5432/mediasaveo",
        redis_url="redis://:StrongRedisPass123!@localhost:6379/0",
    )
    assert prod_settings.app_env == "production"

    # docker-compose.yml requires POSTGRES_PASSWORD and REDIS_PASSWORD without change_me fallbacks
    compose_text = (ROOT / "deploy/docker/docker-compose.yml").read_text(encoding="utf-8")
    assert "change_me" not in compose_text
    assert "${POSTGRES_PASSWORD:?" in compose_text
    assert "${REDIS_PASSWORD:?" in compose_text
