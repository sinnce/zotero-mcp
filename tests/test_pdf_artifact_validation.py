"""Acquired PDFs must be complete, parseable documents before they are reported or ingested."""

from __future__ import annotations

import builtins
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import make_pdf
from pytest_httpx import HTTPXMock

from zotero_mcp.acquisition import pdf_validation
from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient
from zotero_mcp.acquisition.bridge_client import BridgeHealthResult
from zotero_mcp.acquisition.config import AcquisitionConfig, DownloadConfig
from zotero_mcp.acquisition.download import ArtifactDownloader
from zotero_mcp.acquisition.http_client import fetch_with_retry
from zotero_mcp.acquisition.types import AccessLocation, AccessResolution, ArtifactDownload, PipelineError
from zotero_mcp.tools import acquire_paper as acquire_module
from zotero_mcp.tools.acquire_paper import acquire_paper
from zotero_mcp.tools.download_paper_artifact import download_paper_artifact

PDF = make_pdf("validation fixture", pages=3)
# The PDF's own prefix survives truncation, and so does a consistent hash of the truncated bytes.
TRUNCATED = PDF[: len(PDF) // 2]
URL = "https://example.com/paper.pdf"


@pytest.fixture
def downloader():
    return ArtifactDownloader(AcquisitionConfig(download=DownloadConfig(timeout_seconds=5, max_size_mb=10)))


def _resolution():
    location = AccessLocation(url=URL, access_method="oa", resolver_name="unpaywall", license="cc-by")
    return AccessResolution(
        identifier_type="doi",
        identifier_value="10.1234/test",
        locations=[location],
        best_location=location,
        metadata={"title": "A paper"},
    )


# --- validator ------------------------------------------------------------------


def test_valid_pdf_passes():
    assert pdf_validation.validate_pdf_bytes(PDF) == 3


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"%PDF", id="four-byte-prefix"),
        pytest.param(TRUNCATED, id="truncated-half"),
        pytest.param(PDF[:-7], id="eof-marker-cut"),
        pytest.param(b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Size 1>>\n%%EOF", id="no-pages"),
        pytest.param(b"<html>login</html>", id="html"),
    ],
)
def test_invalid_pdfs_rejected(body):
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(body)
    assert exc.value.code == pdf_validation.INVALID_PDF


def test_validator_unavailable_fails_closed(monkeypatch):
    real_import = builtins.__import__

    def no_pymupdf(name, *args, **kwargs):
        if name == "pymupdf":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_pymupdf)
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.PDF_VALIDATOR_UNAVAILABLE


# --- HTTP ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_rejects_206(httpx_mock: HTTPXMock):
    httpx_mock.add_response(status_code=206, content=b"%PDF", headers={"Content-Range": "bytes 0-3/9999"})
    result = await fetch_with_retry(URL, max_retries=1, retry_delay=0)
    assert result.success is False
    assert result.content == b""


@pytest.mark.asyncio
async def test_fetch_rejects_content_range_on_200(httpx_mock: HTTPXMock):
    httpx_mock.add_response(status_code=200, content=PDF, headers={"Content-Range": "bytes 0-10/99999"})
    result = await fetch_with_retry(URL, max_retries=1, retry_delay=0)
    assert result.success is False


@pytest.mark.asyncio
async def test_download_206_is_partial_content(downloader, httpx_mock: HTTPXMock, tmp_path):
    httpx_mock.add_response(
        status_code=206, content=b"%PDF", headers={"content-type": "application/pdf", "Content-Range": "bytes 0-3/9"}
    )
    result = await downloader.download(URL, dest_dir=tmp_path)
    assert isinstance(result, PipelineError)
    assert result.code == "PARTIAL_CONTENT"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_download_truncated_pdf_rejected(downloader, httpx_mock: HTTPXMock, tmp_path):
    httpx_mock.add_response(content=TRUNCATED, headers={"content-type": "application/pdf"})
    result = await downloader.download(URL, dest_dir=tmp_path)
    assert isinstance(result, PipelineError)
    assert result.code == pdf_validation.INVALID_PDF
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_unsupported_expected_type_rejected_before_request(downloader, httpx_mock: HTTPXMock, tmp_path):
    result = await downloader.download(URL, expected_type="application/zip", dest_dir=tmp_path)
    assert isinstance(result, PipelineError)
    assert result.code == "UNSUPPORTED_EXPECTED_TYPE"
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_download_tool_reports_unsupported_type_as_failure(httpx_mock: HTTPXMock):
    text = await download_paper_artifact(URL, expected_type="image/png")
    assert text.startswith("Download failed: [UNSUPPORTED_EXPECTED_TYPE]")
    assert "validated" not in text
    assert httpx_mock.get_requests() == []


@pytest.mark.asyncio
async def test_filename_comes_from_the_url_path_only(downloader, httpx_mock: HTTPXMock, tmp_path):
    signed = "https://user:pw@cdn.example.com/files/paper.pdf?X-Amz-Signature=SECRETSIG&token=abc#frag"
    httpx_mock.add_response(content=PDF, headers={"content-type": "application/pdf"})
    result = await downloader.download(signed, dest_dir=tmp_path)
    assert result.file_path.name == "paper.pdf"
    query_only = "https://cdn.example.com/download?file=../../etc/passwd&sig=SECRETSIG"
    httpx_mock.add_response(content=PDF, headers={"content-type": "application/pdf"})
    result = await downloader.download(query_only, dest_dir=tmp_path)
    assert result.file_path.name == "download.pdf"
    assert result.file_path.parent == tmp_path


@pytest.mark.asyncio
async def test_download_tool_proxy_identity_from_hostname_only(tmp_path):
    (tmp_path / "paper.pdf").write_bytes(PDF)
    artifact = ArtifactDownload(file_path=tmp_path / "paper.pdf", content_type="application/pdf", size_bytes=len(PDF))
    with patch("zotero_mcp.acquisition.download.ArtifactDownloader.download", new=AsyncMock(return_value=artifact)):
        spoofed = await download_paper_artifact("https://example.com/x.pdf?next=https://login.mit.edu/sso")
        proxied = await download_paper_artifact("https://proxy.lib.snu.ac.kr/doi/x.pdf")
    assert "proxy_provider" not in spoofed and "mit.edu" not in spoofed.split("[Paper Ingest")[1]
    assert "proxy_provider: snu.ac.kr" in proxied


# --- acquire_paper end to end -----------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_206_four_bytes_is_not_complete_and_writes_nothing(httpx_mock: HTTPXMock):
    """Reviewer repro: HTTP 206 carrying exactly ``%PDF`` must never reach Zotero."""
    httpx_mock.add_response(
        status_code=206, content=b"%PDF", headers={"content-type": "application/pdf", "Content-Range": "bytes 0-3/9"}
    )
    zot = MagicMock()
    with (
        patch.object(acquire_module, "resolve_access", new=AsyncMock(return_value=_resolution())),
        patch.object(acquire_module, "BridgeClient") as bridge_class,
        patch.object(acquire_module, "_get_write_client", return_value=(zot, zot)),
    ):
        bridge_class.return_value.configured = False
        result = await acquire_paper("10.1234/test", auto_ingest=True)
    assert result["status"] == "failed"
    assert result["error_code"] == "PARTIAL_CONTENT"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


@pytest.mark.asyncio
async def test_acquire_truncated_200_is_not_complete_and_writes_nothing(httpx_mock: HTTPXMock):
    httpx_mock.add_response(content=TRUNCATED, headers={"content-type": "application/pdf"})
    zot = MagicMock()
    with (
        patch.object(acquire_module, "resolve_access", new=AsyncMock(return_value=_resolution())),
        patch.object(acquire_module, "BridgeClient") as bridge_class,
        patch.object(acquire_module, "_get_write_client", return_value=(zot, zot)),
    ):
        bridge_class.return_value.configured = False
        result = await acquire_paper("10.1234/test", auto_ingest=True)
    assert result["status"] == "failed"
    assert result["error_code"] == pdf_validation.INVALID_PDF
    zot.create_items.assert_not_called()


@pytest.mark.asyncio
async def test_acquire_rechecks_downloaded_file_not_just_downloader_claim(tmp_path):
    # A downloader result is not trusted: the file on disk is what gets ingested.
    path = tmp_path / "paper.pdf"
    path.write_bytes(TRUNCATED)
    artifact = ArtifactDownload(file_path=path, content_type="application/pdf", size_bytes=len(TRUNCATED))
    with (
        patch.object(acquire_module, "resolve_access", new=AsyncMock(return_value=_resolution())),
        patch.object(acquire_module, "BridgeClient") as bridge_class,
        patch.object(acquire_module, "ArtifactDownloader") as downloader_class,
        patch.object(acquire_module, "ingest_paper") as ingest,
    ):
        bridge_class.return_value.configured = False
        downloader_class.return_value.download = AsyncMock(return_value=artifact)
        result = await acquire_paper("10.1234/test", auto_ingest=True)
    assert (result["status"], result["error_code"]) == ("failed", pdf_validation.INVALID_PDF)
    ingest.assert_not_called()


@pytest.mark.asyncio
async def test_bridge_truncated_pdf_with_matching_hash_is_rejected(bridge_artifact):
    result = bridge_artifact(content=TRUNCATED)  # declared sha256/size match the truncated bytes
    bridge = MagicMock(spec_set=AsyncBridgeClient)
    bridge.configured = True
    bridge.health = AsyncMock(return_value=BridgeHealthResult(True, "http://127.0.0.1:9870", "ready", "ready"))
    bridge.download = AsyncMock(return_value=result)
    with (
        patch.object(acquire_module, "resolve_access", new=AsyncMock(return_value=_resolution())),
        patch.object(acquire_module, "BridgeClient", return_value=bridge),
        patch.object(acquire_module, "ingest_paper") as ingest,
    ):
        out = await acquire_paper("10.1234/test", session_name="campus", auto_ingest=True)
    assert (out["status"], out["error_code"]) == ("failed", pdf_validation.INVALID_PDF)
    ingest.assert_not_called()


def test_durable_owned_output_rejects_truncated_pdf(tmp_path):
    owned = tmp_path / "owned.pdf"
    owned.write_bytes(TRUNCATED)
    result = SimpleNamespace(file_path=str(owned), sha256=None, size_bytes=len(TRUNCATED))
    with patch.object(acquire_module, "ingest_paper") as ingest:
        out = acquire_module._owned_bridge_output(
            None, _resolution(), "10.1234/test", result, acquire_module.ProvenanceMetadata(), "msg", True
        )
    assert (out["status"], out["error_code"]) == ("failed", pdf_validation.INVALID_PDF)
    ingest.assert_not_called()
