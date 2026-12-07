"""Regression tests for Instagram single/10-photo carousel and stale wait clearing."""

import json
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from bot.main import _apply_terminal_progress_event
from bot.services.delivery_transport import AiogramDeliveryTransport
from core.contracts.media import (
    DiscoveryCountKind,
    MediaFormat,
    OutputKind,
    ProcessingRequest,
)
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.processing.ffmpeg_processor import FFmpegProcessor
from core.processing.workspace import JobWorkspace
from core.providers.direct_media_adapter import DirectMediaAdapter
from core.providers.gallery_adapter import GalleryDlAdapter
from core.providers.webpage_fallback import (
    discover_webpage_fallback,
    extract_instagram_embed_media,
)
from core.queue.job_queue import DiscoveryTask, ProgressEvent
from workers.discovery_worker import process_discovery_task


def _minimal_png_bytes(marker: bytes = b"") -> bytes:
    # Minimal valid PNG header + IHDR chunk (1x1) for magic & dimension inspection
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr_data
        + b"\x00\x00\x00\x00"
        + marker
    )


@pytest.mark.asyncio
async def test_instagram_single_image_post_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("core.providers.gallery_adapter.validate_url", AsyncMock())
    png = _minimal_png_bytes()

    async def _fake_runner(cmd: list[str], _timeout: int) -> tuple[int, bytes, bytes]:
        if "--dump-json" in cmd:
            payload = [[3, "https://scontent.cdninstagram.com/pic1.png", {"title": "Single Pic"}]]
            return 0, json.dumps(payload).encode(), b""
        (tmp_path / "pic1.png").write_bytes(png)
        return 0, b"", b""

    adapter = GalleryDlAdapter(runner=_fake_runner)
    disc = await adapter.discover("https://www.instagram.com/p/Single123/")
    assert disc.items[0].formats[0].output_kind == OutputKind.IMAGE

    req = ProcessingRequest(
        job_id=str(uuid4()),
        provider_id="gallery_dl",
        source_url="https://www.instagram.com/p/Single123/",
        selected_format=disc.items[0].formats[0],
        output_kind=OutputKind.IMAGE,
        title="Single Pic",
    )
    raw = await adapter.download(req, tmp_path)
    async with JobWorkspace(tmp_path, "ws_single") as ws:
        shutil_dest = ws.path / raw.name
        shutil_dest.write_bytes(raw.read_bytes())
        processed = await FFmpegProcessor().process(req, shutil_dest, ws)
        assert processed.output_kind == OutputKind.IMAGE
        assert processed.file_path.exists()

        bot = MagicMock()
        bot.send_photo = AsyncMock(
            return_value=SimpleNamespace(
                message_id=501,
                photo=[SimpleNamespace(file_id="f1", file_unique_id="u1")],
            )
        )
        transport = AiogramDeliveryTransport(bot)
        await transport.send_output_bot_api(chat_id=10, output=processed, caption="Single")
        bot.send_photo.assert_awaited_once()


@pytest.mark.asyncio
async def test_instagram_10_photo_carousel_downloads_and_delivers_all_10(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("core.providers.gallery_adapter.validate_url", AsyncMock())
    ws_dl = tmp_path / "dl"
    ws_dl.mkdir()

    async def _fake_runner(cmd: list[str], _timeout: int) -> tuple[int, bytes, bytes]:
        if "--dump-json" in cmd:
            payload = [
                [3, f"https://scontent.cdninstagram.com/p_{i}.png", {"title": "Carousel 10"}]
                for i in range(10)
            ]
            return 0, json.dumps(payload).encode(), b""
        for i in range(10):
            (ws_dl / f"img_{i:02d}.png").write_bytes(_minimal_png_bytes(f"s{i}".encode()))
        (ws_dl / "metadata.json").write_text("{}", encoding="utf-8")
        return 0, b"", b""

    adapter = GalleryDlAdapter(runner=_fake_runner)
    disc = await adapter.discover("https://www.instagram.com/p/Carousel10/")
    fmt = disc.items[0].formats[0]
    assert fmt.output_kind == OutputKind.ALBUM
    assert fmt.format_signature == "album_10"

    req = ProcessingRequest(
        job_id=str(uuid4()),
        provider_id="gallery_dl",
        source_url="https://www.instagram.com/p/Carousel10/",
        selected_format=fmt,
        output_kind=OutputKind.ALBUM,
        title="Carousel 10",
    )
    first = await adapter.download(req, ws_dl)
    assert first.name == "img_00.png"

    ws = SimpleNamespace(
        path=ws_dl,
        safe_path=lambda name: ws_dl / name,
    )
    processed = await FFmpegProcessor().process(req, first, ws)  # type: ignore[arg-type]
    assert processed.output_kind == OutputKind.ALBUM
    assert len(processed.extra_file_paths) == 9
    all_delivered_paths = [processed.file_path, *processed.extra_file_paths]
    assert len({p.resolve() for p in all_delivered_paths}) == 10

    bot = MagicMock()
    bot.send_media_group = AsyncMock(
        return_value=[SimpleNamespace(message_id=700 + i) for i in range(10)]
    )
    transport = AiogramDeliveryTransport(bot)
    await transport.send_output_bot_api(chat_id=10, output=processed, caption="10 Pics")
    bot.send_media_group.assert_awaited_once()
    media_sent = bot.send_media_group.call_args.kwargs["media"]
    assert len(media_sent) == 10


@pytest.mark.asyncio
async def test_ineligible_discovery_emits_terminal_failed_and_clears_wait_card() -> None:
    jid = str(uuid4())
    task = DiscoveryTask(
        job_id=jid,
        user_id=12,
        chat_id=12,
        status_message_id=88,
        url="https://example.com/ineligible",
    )
    published: list[ProgressEvent] = []
    queue = MagicMock()
    queue.is_cancelled = AsyncMock(return_value=False)
    queue.publish_progress = AsyncMock(side_effect=lambda ev: published.append(ev))
    queue.purge_job_artifacts = AsyncMock()
    queue.get_cached_discovery = AsyncMock(return_value=None)

    job_repo = MagicMock()
    job_repo.update_status = AsyncMock()
    job_repo.purge_job_permanently = AsyncMock()

    adapter = MagicMock()
    adapter.discover = AsyncMock(
        side_effect=MediaSaveoError(ErrorCode.SOURCE_UNSUPPORTED, "Not supported")
    )
    registry = MagicMock()
    registry.resolve.return_value = adapter

    res = await process_discovery_task(
        task,
        registry=registry,
        job_repo=job_repo,
        queue=queue,
        enable_discovery_cache=False,
    )
    assert res is None
    assert len(published) == 1
    assert published[0].stage == "Failed"
    assert published[0].completed is True

    # Even if a terminal Failed event has empty/None detail, wait card is cleared
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    await _apply_terminal_progress_event(
        bot=bot,
        event=ProgressEvent(
            job_id=jid,
            chat_id=12,
            message_id=88,
            stage="Failed",
            detail=None,
            completed=True,
        ),
        handled_jobs=set(),
    )
    bot.edit_message_text.assert_awaited_once()
    assert "Unable to Process" in bot.edit_message_text.call_args.kwargs["text"]
    _ = MediaFormat


@pytest.mark.asyncio
@pytest.mark.parametrize("slide_count", [3, 5, 10, 12])
async def test_webpage_fallback_multi_photo_carousel_downloads_and_delivers_all(
    slide_count: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 5-, 10-, and 12-photo carousels deliver all slides via webpage fallback."""
    async def fake_validate(url: str, **_kwargs: object) -> object:
        return SimpleNamespace(url=url, scheme="https", hostname="www.instagram.com", port=443)

    monkeypatch.setattr("core.providers.webpage_fallback.validate_url", fake_validate)
    monkeypatch.setattr("core.providers.webpage_fallback.verify_pinned_ip", AsyncMock())
    monkeypatch.setattr("core.providers.direct_media_adapter.validate_url", fake_validate)
    monkeypatch.setattr("core.providers.direct_media_adapter.verify_pinned_ip", AsyncMock())

    img_tags = "".join(
        f'<img class="EmbeddedMediaImage" src="https://scontent.cdninstagram.com/slide_{i}.png" />'
        for i in range(slide_count)
    )
    embed_html = f"<html><body>{img_tags}</body></html>"

    slide_bytes = {
        f"https://scontent.cdninstagram.com/slide_{i}.png": _minimal_png_bytes(f"p{i}".encode())
        for i in range(slide_count)
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "/embed/captioned/" in url_str:
            return httpx.Response(200, text=embed_html, headers={"content-type": "text/html"})
        if url_str in slide_bytes:
            body = slide_bytes[url_str]
            return httpx.Response(
                200,
                content=body,
                headers={"content-type": "image/png", "content-length": str(len(body))},
            )
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        disc = await discover_webpage_fallback(
            f"https://www.instagram.com/p/Multi{slide_count}/",
            http_client=client,
        )
        assert disc is not None
        assert disc.count_kind == DiscoveryCountKind.SINGLE
        assert len(disc.items) == 1
        fmt = disc.items[0].formats[0]
        assert fmt.output_kind == OutputKind.ALBUM
        assert fmt.format_signature == f"album_{slide_count}"
        assert fmt.direct_url is not None
        assert len(fmt.extra_urls) == slide_count - 1

        dl_adapter = DirectMediaAdapter(http_client=client)
        async with JobWorkspace(tmp_path, f"ws_multi_{slide_count}") as ws:
            req = ProcessingRequest(
                job_id=str(uuid4()),
                provider_id="direct_media",
                source_url=fmt.direct_url,
                selected_format=fmt,
                output_kind=OutputKind.ALBUM,
                title=disc.items[0].title,
            )
            first = await dl_adapter.download(req, ws.path)
            assert first.exists()

            processed = await FFmpegProcessor().process(req, first, ws)
            assert processed.output_kind == OutputKind.ALBUM
            all_paths = [processed.file_path, *processed.extra_file_paths]
            assert len(all_paths) == slide_count
            assert len({p.resolve() for p in all_paths}) == slide_count

            bot = MagicMock()
            bot.send_media_group = AsyncMock(
                side_effect=lambda **kw: [
                    SimpleNamespace(message_id=900 + i) for i in range(len(kw["media"]))
                ]
            )
            bot.send_photo = AsyncMock(
                return_value=SimpleNamespace(
                    message_id=999,
                    photo=[SimpleNamespace(file_id="fp", file_unique_id="up")],
                )
            )
            delivery = AiogramDeliveryTransport(bot)
            await delivery.send_output_bot_api(chat_id=10, output=processed, caption="Carousel")

            delivered_counts = [
                len(call.kwargs["media"]) for call in bot.send_media_group.call_args_list
            ]
            if slide_count <= 10:
                assert delivered_counts == [slide_count]
            else:
                assert delivered_counts == [10, slide_count - 10]


def test_instagram_embed_scopes_to_single_post_and_ignores_other_account_posts() -> None:
    """Only slides from the submitted post's carousel are extracted in order."""
    sidecar_payload = {
        "edge_sidecar_to_children": {
            "edges": [
                {"node": {"display_url": "https://scontent.cdninstagram.com/post_slide_1.jpg"}},
                {"node": {"display_url": "https://scontent.cdninstagram.com/post_slide_2.jpg"}},
                {"node": {"display_url": "https://scontent.cdninstagram.com/post_slide_3.jpg"}},
                # Duplicate should be ignored
                {"node": {"display_url": "https://scontent.cdninstagram.com/post_slide_2.jpg"}},
            ]
        },
        "edge_owner_to_timeline_media": {
            "edges": [
                {"node": {"display_url": "https://scontent.cdninstagram.com/other_post_99.jpg"}},
            ]
        },
    }
    html = (
        "<html><body>"
        '<img class="EmbeddedMediaImage" '
        'src="https://scontent.cdninstagram.com/post_slide_1.jpg" />'
        '<img src="https://scontent.cdninstagram.com/unrelated_grid_thumb.jpg" />'
        f"<script>window.__DATA__ = {json.dumps(sidecar_payload)};</script>"
        "</body></html>"
    )
    extracted = extract_instagram_embed_media(
        html,
        base_url="https://www.instagram.com/p/Scoped3/",
    )
    assert extracted is not None
    assert extracted.image_urls == (
        "https://scontent.cdninstagram.com/post_slide_1.jpg",
        "https://scontent.cdninstagram.com/post_slide_2.jpg",
        "https://scontent.cdninstagram.com/post_slide_3.jpg",
    )


def test_instagram_embed_escaped_js_string_extracts_all_carousel_slides() -> None:
    """Escaped JS string JSON (like real /embed/captioned/ scripts) extracts all slides."""
    sidecar_json = json.dumps(
        {
            "edge_sidecar_to_children": {
                "edges": [
                    {
                        "node": {
                            "display_url": f"https://scontent.cdninstagram.com/esc_{i}.jpg"
                        }
                    }
                    for i in range(1, 6)
                ]
            },
            "edge_owner_to_timeline_media": {
                "edges": [
                    {"node": {"display_url": "https://scontent.cdninstagram.com/other_99.jpg"}}
                ]
            },
        }
    )
    escaped_js_literal = json.dumps(sidecar_json)
    html = (
        "<html><body>"
        '<img class="EmbeddedMediaImage" '
        'src="https://scontent.cdninstagram.com/esc_1.jpg" />'
        f"<script>window.__additionalDataLoaded('p', JSON.parse({escaped_js_literal}));</script>"
        "</body></html>"
    )
    extracted = extract_instagram_embed_media(
        html,
        base_url="https://www.instagram.com/p/Escaped5/embed/captioned/",
    )
    assert extracted is not None
    assert extracted.image_urls == tuple(
        f"https://scontent.cdninstagram.com/esc_{i}.jpg" for i in range(1, 6)
    )


def test_media_format_album_extra_urls_survive_json_db_roundtrip() -> None:
    """MediaFormat.extra_urls and direct_url survive JSONB dump/validate round-trip."""
    fmt = MediaFormat(
        format_id="direct_album",
        format_signature="album_5",
        label="Photo Album (5 images)",
        ext="jpg",
        output_kind=OutputKind.ALBUM,
        direct_url="https://scontent.cdninstagram.com/s1.jpg",
        extra_urls=[f"https://scontent.cdninstagram.com/s{i}.jpg" for i in range(2, 6)],
    )
    dumped = fmt.model_dump(mode="json")
    restored = MediaFormat.model_validate(dumped)
    assert restored.output_kind == OutputKind.ALBUM
    assert restored.direct_url == "https://scontent.cdninstagram.com/s1.jpg"
    assert restored.extra_urls == [
        f"https://scontent.cdninstagram.com/s{i}.jpg" for i in range(2, 6)
    ]


@pytest.mark.asyncio
async def test_carousel_deduplicates_first_image_across_cdn_variants_and_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slide #1 appearing in EmbeddedMediaImage and sidecar JSON with different query/CDN
    is delivered strictly ONCE, and byte-identical duplicates in workspace are dropped."""
    async def fake_validate(url: str, **_kwargs: object) -> object:
        return SimpleNamespace(url=url, scheme="https", hostname="www.instagram.com", port=443)

    monkeypatch.setattr("core.providers.webpage_fallback.validate_url", fake_validate)
    monkeypatch.setattr("core.providers.webpage_fallback.verify_pinned_ip", AsyncMock())
    monkeypatch.setattr("core.providers.direct_media_adapter.validate_url", fake_validate)
    monkeypatch.setattr("core.providers.direct_media_adapter.verify_pinned_ip", AsyncMock())

    sidecar_urls = [
        "https://scontent-bom2-1.cdninstagram.com/v/t51.29350-15/11111_22222_33333_n.jpg?stp=dst-jpg_e35_tt6",
        "https://scontent-bom2-1.cdninstagram.com/v/t51.29350-15/44444_55555_66666_n.jpg?stp=dst-jpg_e35_tt6",
        "https://scontent-bom2-1.cdninstagram.com/v/t51.29350-15/77777_88888_99999_n.jpg?stp=dst-jpg_e35_tt6",
    ]
    embed_slide1_variant = (
        "https://scontent-del1-2.cdninstagram.com/v/t51.29350-15/s1080x1080/"
        "11111_22222_33333_n.jpg?stp=dst-jpg_s1080x1080"
    )
    payload = {
        "edge_sidecar_to_children": {
            "edges": [{"node": {"display_url": u}} for u in sidecar_urls]
        }
    }
    html = (
        "<html><body>"
        f'<img class="EmbeddedMediaImage" src="{embed_slide1_variant}" />'
        f"<script>window.__DATA__ = {json.dumps(payload)};</script>"
        "</body></html>"
    )
    extracted = extract_instagram_embed_media(
        html,
        base_url="https://www.instagram.com/p/DedupFirst/embed/captioned/",
    )
    assert extracted is not None
    assert len(extracted.image_urls) == 3
    assert extracted.image_urls == tuple(sidecar_urls)

    # Also verify FFmpegProcessor drops a byte-identical duplicate of slide #1
    async with JobWorkspace(tmp_path, "ws_dedup") as ws:
        s1_bytes = _minimal_png_bytes(b"slide1")
        s2_bytes = _minimal_png_bytes(b"slide2")
        s3_bytes = _minimal_png_bytes(b"slide3")
        f1 = ws.path / "direct_media_001.png"
        f1_dup = ws.path / "direct_media_001_copy.png"
        f2 = ws.path / "direct_media_002.png"
        f3 = ws.path / "direct_media_003.png"
        f1.write_bytes(s1_bytes)
        f1_dup.write_bytes(s1_bytes)
        f2.write_bytes(s2_bytes)
        f3.write_bytes(s3_bytes)

        req = ProcessingRequest(
            job_id=str(uuid4()),
            provider_id="direct_media",
            source_url=sidecar_urls[0],
            selected_format=MediaFormat(
                format_id="direct_album",
                format_signature="album_3",
                label="Photo Album (3 images)",
                ext="png",
                output_kind=OutputKind.ALBUM,
            ),
            output_kind=OutputKind.ALBUM,
            title="Dedup Test",
        )
        processed = await FFmpegProcessor().process(req, f1, ws)
        all_paths = [processed.file_path, *processed.extra_file_paths]
        assert len(all_paths) == 3
        assert len({p.read_bytes() for p in all_paths}) == 3


