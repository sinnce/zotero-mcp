"""download_paper_artifact MCP tool — thin wrapper around acquisition.download."""

from __future__ import annotations

from fastmcp import Context

from zotero_mcp._app import mcp


@mcp.tool()
async def download_paper_artifact(
    url: str,
    expected_type: str = "application/pdf",
    ctx: Context = None,
) -> str:
    """Download a paper artifact from a URL, validating content type and integrity.

    Returns a formatted string with file path, size, and validation status.
    """
    import tempfile
    from pathlib import Path

    from zotero_mcp.acquisition.config import load_acquisition_config
    from zotero_mcp.acquisition.download import ArtifactDownloader
    from zotero_mcp.acquisition.types import PipelineError

    config = load_acquisition_config()
    downloader = ArtifactDownloader(config)
    dest_dir = Path(tempfile.mkdtemp(prefix="zotero-mcp-dl-"))

    result = await downloader.download(url, expected_type=expected_type, dest_dir=dest_dir)

    if isinstance(result, PipelineError):
        return f"Download failed: [{result.code}] {result.message}"

    import re

    lines = [
        f"Downloaded: {result.file_path}",
        f"Content type: {result.content_type}",
        f"Size: {result.size_bytes:,} bytes",
        "Status: validated ✓",
    ]

    lines.append("")
    lines.append("[Paper Ingest Provenance - download step]")
    for key, value in result.provenance.to_dict().items():
        if value is not None:
            lines.append(f"{key}: {value}")
    # Proxy identity comes from the hostname only, never the path, query or userinfo.
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    proxy_match = re.search(r"(?:^|\.)([a-z0-9-]+\.edu|[a-z0-9-]+\.ac\.[a-z]+)$", host)
    if proxy_match:
        lines.append(f"proxy_provider: {proxy_match.group(1)}")

    return "\n".join(lines)
