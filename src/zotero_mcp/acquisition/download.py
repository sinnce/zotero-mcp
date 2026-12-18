from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from .config import AcquisitionConfig
from .http_client import PARTIAL_CONTENT_MESSAGE, fetch_with_retry, validate_content_type
from .pdf_validation import PdfValidationError, verify_pdf
from .types import ArtifactDownload, PipelineError, ProvenanceMetadata

logger = logging.getLogger(__name__)


def _normalize_expected_type(expected_type: str) -> str:
    normalized = expected_type.split(";")[0].strip().lower()
    if normalized in {"html", "text/html", "application/xhtml+xml"}:
        return "text/html"
    if normalized in {"pdf", "application/pdf"}:
        return "application/pdf"
    return normalized


SUPPORTED_EXPECTED_TYPES = frozenset({"application/pdf", "text/html"})


def _url_filename(url: str, extension: str) -> str:
    """A safe local filename from the URL path only; query, fragment and userinfo never leak in."""
    try:
        name = PurePosixPath(unquote(urlsplit(url).path)).name
    except ValueError:
        name = ""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")[:120]
    if not name:
        name = "download"
    if not name.lower().endswith(extension):
        name += extension
    return name


def _is_html_content_type(content_type: str) -> bool:
    normalized = content_type.split(";")[0].strip().lower()
    return normalized in {"text/html", "application/xhtml+xml"}


def _artifact_extension(expected_type: str) -> tuple[str, str]:
    if expected_type == "text/html":
        return ".html", "html"
    return ".pdf", "pdf"


class ArtifactDownloader:
    def __init__(self, config: AcquisitionConfig):
        self._config = config

    async def download(
        self,
        url: str,
        *,
        expected_type: str = "application/pdf",
        dest_dir: Path | None = None,
    ) -> ArtifactDownload | PipelineError:
        dl_config = self._config.download
        max_bytes = dl_config.max_size_mb * 1024 * 1024
        normalized_expected_type = _normalize_expected_type(expected_type)
        if normalized_expected_type not in SUPPORTED_EXPECTED_TYPES:
            return PipelineError(
                step="download",
                code="UNSUPPORTED_EXPECTED_TYPE",
                message="expected_type must be application/pdf or text/html",
                recoverable=False,
            )

        http_result = await fetch_with_retry(
            url,
            timeout=float(dl_config.timeout_seconds),
            max_retries=3,
        )

        if not http_result.success and http_result.error_message == PARTIAL_CONTENT_MESSAGE:
            return PipelineError(
                step="download",
                code="PARTIAL_CONTENT",
                message="The server returned only part of the artifact",
                recoverable=False,
            )
        if not http_result.success:
            return PipelineError(
                step="download",
                code="HTTP_ERROR",
                message=f"Download failed: {http_result.error_message}",
                recoverable=True,
            )

        content = http_result.content
        content_type_header = http_result.content_type.split(";")[0].strip()

        if len(content) > max_bytes:
            return PipelineError(
                step="download",
                code="SIZE_LIMIT_EXCEEDED",
                message=f"Content size {len(content)} bytes exceeds limit {max_bytes} bytes",
                recoverable=False,
            )

        if normalized_expected_type == "application/pdf":
            if not validate_content_type(content_type_header, "application/pdf"):
                return PipelineError(
                    step="download",
                    code="WRONG_CONTENT_TYPE",
                    message=f"Expected application/pdf but got {content_type_header!r}",
                    recoverable=False,
                )
            try:
                # Parsed in a bounded worker process, off the event loop.
                await asyncio.to_thread(verify_pdf, content)
            except PdfValidationError as exc:
                return PipelineError(step="download", code=exc.code, message=exc.message, recoverable=False)
        elif normalized_expected_type == "text/html":
            if not _is_html_content_type(content_type_header):
                return PipelineError(
                    step="download",
                    code="WRONG_CONTENT_TYPE",
                    message=f"Expected text/html but got {content_type_header!r}",
                    recoverable=False,
                )

        if dest_dir is None:
            dest_dir = Path(tempfile.mkdtemp())
        dest_dir.mkdir(parents=True, exist_ok=True)

        extension, artifact_type = _artifact_extension(normalized_expected_type)
        file_path = dest_dir / _url_filename(url, extension)
        file_path.write_bytes(content)

        return ArtifactDownload(
            file_path=file_path,
            content_type=content_type_header or normalized_expected_type,
            size_bytes=len(content),
            provenance=ProvenanceMetadata(artifact_type=artifact_type),
        )
