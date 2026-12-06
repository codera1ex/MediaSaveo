"""Regression tests for M16-M18: per-task message IDs, timeout cancel hygiene, docker migrations."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.services.delivery_transport import AiogramDeliveryTransport

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_m16_concurrent_deliveries_do_not_mix_message_ids() -> None:
    async def _send_video(*, chat_id: int, **_kwargs: object) -> SimpleNamespace:
        await asyncio.sleep(0.02 if chat_id == 1 else 0.01)
        return SimpleNamespace(message_id=chat_id * 100)

    bot = MagicMock()
    bot.send_video = AsyncMock(side_effect=_send_video)
    transport = AiogramDeliveryTransport(bot)

    async def _deliver(cid: int) -> tuple[int, ...]:
        await transport.send_by_file_id(
            chat_id=cid,
            file_id=f"fid_{cid}",
            media_type="video_mp4",
        )
        return transport.pop_last_message_ids()

    res1, res2 = await asyncio.gather(_deliver(1), _deliver(2))
    assert res1 == (100,)
    assert res2 == (200,)


def test_m18_docker_bot_and_compose_include_alembic_migrations() -> None:
    df_bot = (ROOT / "deploy/docker/Dockerfile.bot").read_text(encoding="utf-8")
    assert "COPY pyproject.toml README.md alembic.ini ./" in df_bot
    assert "COPY database ./database" in df_bot
    assert (ROOT / "alembic.ini").is_file()

    compose = (ROOT / "deploy/docker/docker-compose.yml").read_text(encoding="utf-8")
    assert "migrate:" in compose
    assert 'command: ["alembic", "upgrade", "head"]' in compose
    assert "service_completed_successfully" in compose
