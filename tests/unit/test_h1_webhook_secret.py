"""Regression tests for H1: Webhook mode must fail closed without a secret."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot, Dispatcher
from aiohttp.test_utils import TestClient, TestServer
from pydantic import SecretStr, ValidationError

from bot.main import _run_webhook, build_webhook_app
from core.config import Settings


def test_webhook_mode_requires_non_empty_secret_in_settings() -> None:
    with pytest.raises(ValidationError, match="WEBHOOK_SECRET"):
        Settings(
            bot_token=SecretStr("123456:TESTTOKEN"),
            bot_mode="webhook",
            webhook_url="https://bot.example.com/telegram/webhook",
            webhook_secret=None,
        )

    with pytest.raises(ValidationError, match="WEBHOOK_SECRET"):
        Settings(
            bot_token=SecretStr("123456:TESTTOKEN"),
            bot_mode="webhook",
            webhook_url="https://bot.example.com/telegram/webhook",
            webhook_secret=SecretStr("   "),
        )


def test_polling_mode_does_not_require_webhook_secret() -> None:
    settings = Settings(
        bot_token=SecretStr("123456:TESTTOKEN"),
        bot_mode="polling",
        webhook_secret=None,
    )
    assert settings.bot_mode == "polling"
    assert settings.webhook_secret is None


def test_build_webhook_app_fails_closed_if_secret_missing() -> None:
    settings = Settings.model_construct(
        bot_token=SecretStr("123456:TESTTOKEN"),
        bot_mode="webhook",
        webhook_url="https://bot.example.com/telegram/webhook",
        webhook_secret=None,
        webhook_path="/telegram/webhook",
    )
    bot = MagicMock(spec=Bot)
    dp = Dispatcher()
    with pytest.raises(ValueError, match="WEBHOOK_SECRET"):
        build_webhook_app(bot=bot, dp=dp, settings=settings)


@pytest.mark.asyncio
async def test_run_webhook_fails_closed_if_secret_missing() -> None:
    settings = Settings.model_construct(
        bot_token=SecretStr("123456:TESTTOKEN"),
        bot_mode="webhook",
        webhook_url="https://bot.example.com/telegram/webhook",
        webhook_secret=None,
        webhook_path="/telegram/webhook",
        webhook_host="127.0.0.1",
        webhook_port=8080,
    )
    bot = MagicMock(spec=Bot)
    bot.set_webhook = AsyncMock()
    dp = Dispatcher()
    with pytest.raises(ValueError, match="WEBHOOK_SECRET"):
        await _run_webhook(bot=bot, dp=dp, settings=settings, stop_event=asyncio.Event())
    bot.set_webhook.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_secret_header_validation_and_no_secret_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_val = "s3cr3t-t0ken-value-12345"
    settings = Settings(
        bot_token=SecretStr("123456:TESTTOKEN"),
        bot_mode="webhook",
        webhook_url="https://bot.example.com/telegram/webhook",
        webhook_secret=SecretStr(secret_val),
        webhook_path="/telegram/webhook",
    )
    bot = MagicMock(spec=Bot)
    bot.id = 123456
    bot.session = MagicMock()
    bot.session.json_loads = json.loads
    bot.session.json_dumps = json.dumps
    bot.session.close = AsyncMock()
    dp = Dispatcher()
    dp.feed_update = AsyncMock(return_value=None)  # type: ignore[method-assign]

    app = build_webhook_app(bot=bot, dp=dp, settings=settings)
    caplog.set_level(logging.DEBUG)

    async with TestClient(TestServer(app)) as client:
        # /healthz remains reachable
        health_resp = await client.get("/healthz")
        assert health_resp.status == 200

        # Missing header -> 401
        resp_missing = await client.post(
            "/telegram/webhook",
            json={"update_id": 1},
        )
        assert resp_missing.status == 401
        dp.feed_update.assert_not_awaited()

        # Incorrect header -> 401
        wrong_token = "wrong-token-attempt-999"
        resp_wrong = await client.post(
            "/telegram/webhook",
            json={"update_id": 2},
            headers={"X-Telegram-Bot-Api-Secret-Token": wrong_token},
        )
        assert resp_wrong.status == 401
        dp.feed_update.assert_not_awaited()

        # Valid header -> 200 and update is dispatched
        resp_valid = await client.post(
            "/telegram/webhook",
            json={
                "update_id": 3,
                "message": {
                    "message_id": 1,
                    "date": 0,
                    "chat": {"id": 1, "type": "private"},
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": secret_val},
        )
        assert resp_valid.status == 200
        await asyncio.sleep(0.05)
        dp.feed_update.assert_awaited_once()

    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_val not in combined_logs
    assert "wrong-token-attempt-999" not in combined_logs
