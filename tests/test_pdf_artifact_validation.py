"""Acquired PDFs must be complete, parseable documents before they are reported or ingested."""

from __future__ import annotations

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


def _repaired_middle_page(pages=3):
    """A PDF whose middle page object header is damaged without changing the file length.

    The header, trailer, page count and first/last pages are intact; MuPDF only
    repairs the document when the damaged page is loaded.
    """
    import re

    import pymupdf

    with pymupdf.open(stream=PDF if pages == 3 else make_pdf("repair", pages), filetype="pdf") as document:
        xref = document[pages // 2].xref
    body = PDF if pages == 3 else make_pdf("repair", pages)
    match = re.search(rb"\n%d 0 obj" % xref, body)
    damaged = body[: match.start() + 1] + b"%d 0 xbj" % xref + body[match.end() :]
    assert len(damaged) == len(body)
    return damaged


def test_document_repaired_while_loading_a_middle_page_is_rejected():
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(_repaired_middle_page())
    assert exc.value.code == pdf_validation.INVALID_PDF


def _damaged_content_stream():
    """Reviewer repro: the middle page's content-stream object header is damaged, length preserved."""
    import re

    import pymupdf

    with pymupdf.open(stream=PDF, filetype="pdf") as document:
        (xref,) = document[1].get_contents()
    match = re.search(rb"\n%d 0 obj" % xref, PDF)
    damaged = PDF[: match.start() + 1] + b"%d 0 xbj" % xref + PDF[match.end() :]
    assert len(damaged) == len(PDF)
    return damaged


def test_damaged_page_content_stream_is_rejected():
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(_damaged_content_stream())
    assert exc.value.code == pdf_validation.INVALID_PDF


def test_corrupt_compressed_content_stream_is_rejected():
    import pymupdf

    with pymupdf.open(stream=PDF, filetype="pdf") as document:
        (xref,) = document[1].get_contents()
        document.update_stream(xref, b"BT /F1 12 Tf 72 72 Td (x) Tj ET" * 20, compress=True)
        body = document.tobytes(no_new_id=True)
    with pymupdf.open(stream=body, filetype="pdf") as document:
        (xref,) = document[1].get_contents()
        raw = document.xref_stream_raw(xref)
    start = body.index(raw)
    damaged = body[: start + 4] + bytes(b ^ 0xFF for b in raw[4:12]) + body[start + 12 :]
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(damaged)
    assert exc.value.code == pdf_validation.INVALID_PDF


@pytest.fixture
def fresh_verdicts(monkeypatch):
    monkeypatch.setattr(pdf_validation, "_VERDICTS", type(pdf_validation._VERDICTS)())


def _fake_worker(monkeypatch, code):
    import sys

    monkeypatch.setattr(pdf_validation, "_worker_argv", lambda check_parser: [sys.executable, "-I", "-c", code])


def test_parser_never_runs_in_the_server_process(monkeypatch, fresh_verdicts):
    def in_process(*args, **kwargs):
        raise AssertionError("native PDF parsing must run in the worker")

    monkeypatch.setattr(pdf_validation, "_inspect", in_process)
    assert pdf_validation.validate_pdf_bytes(PDF) == 3


def test_validator_unavailable_fails_closed(monkeypatch, fresh_verdicts):
    _fake_worker(monkeypatch, 'import sys; sys.stdout.write(\'{"error": "PDF_VALIDATOR_UNAVAILABLE"}\')')
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.PDF_VALIDATOR_UNAVAILABLE
    assert pdf_validation.pdf_validator_available() is False


def test_worker_without_pymupdf_reports_unavailable(monkeypatch, fresh_verdicts):
    import shutil
    import subprocess

    python = shutil.which("python3", path="/usr/bin:/bin")
    if python is None or subprocess.run([python, "-I", "-c", "import pymupdf"], capture_output=True).returncode == 0:
        pytest.skip("needs a system python without PyMuPDF")
    script = str(pdf_validation.Path(pdf_validation.__file__).resolve())
    monkeypatch.setattr(pdf_validation, "_worker_argv", lambda check_parser: [python, "-I", "-B", script])
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.PDF_VALIDATOR_UNAVAILABLE


def test_missing_worker_executable_is_unavailable(monkeypatch, fresh_verdicts):
    monkeypatch.setattr(pdf_validation, "_worker_argv", lambda check_parser: ["/nonexistent/python"])
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.PDF_VALIDATOR_UNAVAILABLE


def test_hung_worker_is_killed_at_the_deadline(monkeypatch, fresh_verdicts):
    import time

    monkeypatch.setattr(pdf_validation, "_WALL_SECONDS", 1)
    _fake_worker(monkeypatch, "import time; time.sleep(30)")
    started = time.monotonic()
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.PDF_VALIDATION_LIMIT
    assert time.monotonic() - started < 10


def test_crashed_worker_is_contained(monkeypatch, fresh_verdicts):
    _fake_worker(monkeypatch, "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)")
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.PDF_VALIDATION_LIMIT


@pytest.mark.parametrize(
    "code",
    [
        'import sys; sys.stdout.write(\'{"error": "anything else"}\')',
        "import sys; sys.stdout.write('not json')",
        "import sys; sys.stdout.write('{\"pages\": 0}')",
        "import sys; sys.stdout.write('{\"pages\": 2}'); sys.exit(3)",
    ],
    ids=["unknown-code", "garbage", "zero-pages", "nonzero-exit"],
)
def test_worker_answers_map_to_fixed_codes(monkeypatch, fresh_verdicts, code):
    _fake_worker(monkeypatch, code)
    with pytest.raises(pdf_validation.PdfValidationError) as exc:
        pdf_validation.validate_pdf_bytes(PDF)
    assert exc.value.code == pdf_validation.INVALID_PDF


def test_verdict_is_bound_to_the_digest_and_reused(monkeypatch, fresh_verdicts):
    import hashlib

    runs = []
    real = pdf_validation._run_worker
    monkeypatch.setattr(pdf_validation, "_run_worker", lambda body, **kw: runs.append(body) or real(body, **kw))
    verdict = pdf_validation.verify_pdf(PDF)
    assert (verdict.sha256, verdict.byte_count, verdict.pages) == (hashlib.sha256(PDF).hexdigest(), len(PDF), 3)
    assert pdf_validation.verify_pdf(PDF) == verdict
    other = make_pdf("other bytes", pages=2)
    assert pdf_validation.verify_pdf(other).pages == 2
    assert runs == [PDF, other]


def test_rejections_are_never_cached(monkeypatch, fresh_verdicts):
    with pytest.raises(pdf_validation.PdfValidationError):
        pdf_validation.verify_pdf(_repaired_middle_page())
    assert not pdf_validation._VERDICTS


def test_parser_available_in_test_environment():
    assert pdf_validation.pdf_validator_available() is True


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


async def test_http_acquisition_parses_the_artifact_once_and_binds_its_digest(
    httpx_mock: HTTPXMock, monkeypatch, fresh_verdicts
):
    import hashlib

    body = make_pdf("parse once", pages=2)
    httpx_mock.add_response(content=body, headers={"content-type": "application/pdf"})
    runs = []
    real = pdf_validation._run_worker
    monkeypatch.setattr(pdf_validation, "_run_worker", lambda data, **kw: runs.append(data) or real(data, **kw))
    with (
        patch.object(acquire_module, "resolve_access", new=AsyncMock(return_value=_resolution())),
        patch.object(acquire_module, "BridgeClient") as bridge_class,
    ):
        bridge_class.return_value.configured = False
        result = await acquire_paper("10.1234/test", auto_ingest=False)
    assert result["status"] == "complete"
    assert result["provenance"]["sha256"] == hashlib.sha256(body).hexdigest()
    assert runs == [body]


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


async def test_durable_owned_output_rejects_truncated_pdf(tmp_path):
    owned = tmp_path / "owned.pdf"
    owned.write_bytes(TRUNCATED)
    result = SimpleNamespace(file_path=str(owned), sha256=None, size_bytes=len(TRUNCATED))
    with patch.object(acquire_module, "ingest_paper") as ingest:
        out = await acquire_module._owned_bridge_output(
            None, _resolution(), "10.1234/test", result, acquire_module.ProvenanceMetadata(), "msg", True
        )
    assert (out["status"], out["error_code"]) == ("failed", pdf_validation.INVALID_PDF)
    ingest.assert_not_called()
