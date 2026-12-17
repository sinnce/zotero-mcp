"""URLs shown to callers never carry userinfo, fragments or query values."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pytest_httpx import HTTPXMock

from zotero_mcp.acquisition.config import AcquisitionConfig, DownloadConfig
from zotero_mcp.acquisition.download import ArtifactDownloader
from zotero_mcp.acquisition.types import AccessLocation, AccessResolution
from zotero_mcp.acquisition.url_redaction import redact_url
from zotero_mcp.tools.resolve_paper_access import resolve_paper_access

SECRET = "SECRETSIG"


@pytest.mark.parametrize(
    "url, shown",
    [
        ("https://example.org/a/paper.pdf", "https://example.org/a/paper.pdf"),
        (
            f"https://user:{SECRET}@cdn.example.org:8443/p.pdf?X-Amz-Signature={SECRET}&download=1#frag",
            "https://cdn.example.org:8443/p.pdf?X-Amz-Signature=REDACTED&download=REDACTED",
        ),
        ("http://[::1]:9870/x?token=abc", "http://[::1]:9870/x?token=REDACTED"),
        (f"not a url {SECRET}", "<invalid url>"),
        ("https://[bad", "<invalid url>"),
    ],
)
def test_redact_url(url, shown):
    assert redact_url(url) == shown


@pytest.mark.asyncio
async def test_resolver_display_redacts_signed_urls():
    signed = f"https://user:pw@cdn.example.org/p.pdf?sig={SECRET}"
    location = AccessLocation(url=signed, access_method="oa", resolver_name="unpaywall")
    resolution = AccessResolution("url", signed, [location], location, {"title": "T"})
    with patch("zotero_mcp.acquisition.resolver.resolve_access", new=AsyncMock(return_value=resolution)):
        text = await resolve_paper_access(signed, ctx=None)
    assert SECRET not in text and "pw" not in text.split("Title")[0]
    assert "Best URL: https://cdn.example.org/p.pdf?sig=REDACTED" in text


@pytest.mark.asyncio
async def test_download_failure_message_has_no_url(httpx_mock: HTTPXMock, tmp_path):
    url = f"https://cdn.example.org/p.pdf?sig={SECRET}"
    httpx_mock.add_exception(httpx.ConnectError(f"cannot reach {url}"), is_reusable=True)
    downloader = ArtifactDownloader(AcquisitionConfig(download=DownloadConfig(timeout_seconds=1, max_size_mb=1)))
    with patch("zotero_mcp.acquisition.http_client.asyncio.sleep", new=AsyncMock()):
        result = await downloader.download(url, dest_dir=tmp_path)
    assert result.code == "HTTP_ERROR"
    assert SECRET not in result.message
