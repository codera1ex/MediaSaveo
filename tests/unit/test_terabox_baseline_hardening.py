"""Unit tests for TeraBox baseline integration (registry, retention, document passthrough)."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.contracts.media import MediaFormat, OutputKind, ProcessingRequest
from core.errors.taxonomy import ErrorCode, MediaSaveoError
from core.processing.ffmpeg_processor import FFmpegProcessor
from core.processing.workspace import JobWorkspace
from core.providers.compatibility_registry import CompatibilityRegistry
from core.providers.direct_media_adapter import DirectMediaAdapter
from core.providers.registry import ProviderRegistry
from core.providers.source_classifier import (
    TERABOX_RETENTION_SECONDS,
    build_delivery_caption,
    classify_source,
)
from core.providers.terabox_provider import TeraboxProvider, is_terabox_url


def test_terabox_compatibility_registry_and_1h_retention_classification() -> None:
    compat = CompatibilityRegistry.load_from_manifests()
    entry = compat.match_url("https://1024terabox.com/s/1abcDEF")
    assert entry is not None
    assert entry.provider_id == "terabox"
    assert entry.display_name == "TeraBox"

    cls = classify_source("https://1024terabox.com/s/1abcDEF")
    assert cls.source_name == "TeraBox"
    assert cls.is_core_trusted is False
    assert cls.auto_delete_seconds == TERABOX_RETENTION_SECONDS == 3600

    cap = build_delivery_caption("Archive.zip", cls)
    assert "TeraBox" in cap
    assert "1 hour" in cap

    assert is_terabox_url("https://evil.com/?next=https://terabox.com/s/1abc") is False
    assert is_terabox_url("https://terabox.com.evil.com/s/1abc") is False


@pytest.mark.asyncio
async def test_terabox_registry_fails_fast_without_html_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tb = TeraboxProvider()
    tb.discover = AsyncMock(  # type: ignore[method-assign]
        side_effect=MediaSaveoError(
            ErrorCode.ACCESS_RESTRICTED,
            "Anti-bot verification required (errno 400141).",
        )
    )
    ytdlp_stub = MagicMock()
    ytdlp_stub.provider_id = "ytdlp"
    ytdlp_stub.can_handle.return_value = True
    fallback_spy = AsyncMock()
    monkeypatch.setattr("core.providers.registry.discover_webpage_fallback", fallback_spy)

    reg = ProviderRegistry([DirectMediaAdapter(), tb, ytdlp_stub])
    with pytest.raises(MediaSaveoError) as exc:
        await reg.discover_with_fallback("https://1024terabox.com/s/1abcDEF")
    assert exc.value.code == ErrorCode.ACCESS_RESTRICTED
    fallback_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_ffmpeg_processor_document_passthrough_for_terabox(tmp_path: Path) -> None:
    processor = FFmpegProcessor()
    fmt = MediaFormat(
        format_id="tb_doc",
        format_signature="terabox_pdf",
        label="TeraBox PDF",
        ext="pdf",
        output_kind=OutputKind.DOCUMENT,
    )
    async with JobWorkspace(tmp_path, "tb-doc-1") as ws:
        src = ws.safe_path("Notes.pdf")
        src.write_bytes(b"%PDF-1.4\nhello\n")
        req = ProcessingRequest(
            job_id="tb-doc-1",
            provider_id="terabox",
            source_url="https://1024terabox.com/s/1abcDEF",
            selected_format=fmt,
            output_kind=OutputKind.DOCUMENT,
            title="Notes.pdf",
        )
        out = await processor.process(req, src, ws)
        assert out.output_kind == OutputKind.DOCUMENT
        assert out.file_path == src
        assert out.file_size_bytes == src.stat().st_size
