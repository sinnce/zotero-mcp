from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import make_pdf

from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult, BridgeHealthResult
from zotero_mcp.acquisition.config import AcquisitionConfig, InstitutionalConfig
from zotero_mcp.acquisition.types import (
    AccessLocation,
    AccessResolution,
    ArtifactDownload,
    IngestResult,
    PipelineError,
)
from zotero_mcp.tools.acquire_paper import acquire_paper

READY_HEALTH = BridgeHealthResult(True, "http://127.0.0.1:9870", "ready", "Bridge is ready.")

_SYNTHETIC_PDF = make_pdf("synthetic offline test artifact")
_ARTIFACT_DIR: dict = {}


@pytest.fixture(autouse=True)
def _synthetic_artifact_dir(tmp_path):
    _ARTIFACT_DIR["path"] = tmp_path
    yield
    _ARTIFACT_DIR.pop("path", None)


def synthetic_file(name="paper.pdf", content=_SYNTHETIC_PDF) -> str:
    path = _ARTIFACT_DIR["path"] / name
    path.write_bytes(content)
    return str(path)


@pytest.fixture
def mock_ctx():
    ctx = MagicMock()
    ctx.info = MagicMock()
    ctx.warning = MagicMock()
    return ctx


def make_resolution(metadata=None, requires_session=False, identifier_type="doi"):
    location = AccessLocation(
        url="https://example.com/paper.pdf",
        access_method="oa",
        requires_session=requires_session,
        resolver_name="unpaywall",
    )
    return AccessResolution(
        identifier_type=identifier_type,
        identifier_value="10.1234/test",
        locations=[location],
        best_location=location,
        metadata=metadata or {},
    )


def make_download_result(file_path=None):
    if file_path is None:
        file_path = synthetic_file()
    return ArtifactDownload(
        file_path=Path(file_path),
        content_type="application/pdf",
        size_bytes=Path(file_path).stat().st_size,
    )


def make_mock_zotero(item_key="NEW_ITEM_KEY"):
    zot = MagicMock()
    zot.item_template.return_value = {
        "itemType": "journalArticle",
        "title": "",
        "DOI": "",
        "date": "",
        "publicationTitle": "",
        "abstractNote": "",
        "creators": [],
        "extra": "",
    }
    zot.request.headers = {}
    zot.top.return_value = []
    zot.create_items.side_effect = lambda items: {
        "successful": {"0": {"key": items[0].get("key", item_key)}},
        "failed": {},
    }
    zot.children.return_value = []
    # Store uploaded bytes so the ingest's readback can verify the attachment.
    uploaded: dict[str, bytes] = {}

    def _upload(attachments, basedir):
        for attachment in attachments:
            uploaded[attachment["key"]] = (Path(basedir) / attachment["filename"]).read_bytes()

    zot.upload_attachments.side_effect = _upload
    zot.file.side_effect = lambda key: uploaded[key]
    return zot


@pytest.mark.asyncio
class TestAcquireIngest:
    async def test_auto_ingest_with_metadata(self, mock_ctx):
        metadata = {
            "title": "Test Paper Title",
            "authors": "Smith J, Jones K",
            "abstract": "An abstract.",
            "year": "2024",
            "journal": "Nature",
        }
        resolution = make_resolution(metadata=metadata)
        download = make_download_result()
        ingest_result = IngestResult(item_key="NEW_ITEM_KEY", attachment_status="stored")
        mock_zot = make_mock_zotero()

        with (
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper._get_write_client", return_value=(mock_zot, mock_zot)),
            patch("zotero_mcp.tools.acquire_paper.ingest_paper", return_value=ingest_result) as mock_ingest,
        ):
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", auto_ingest=True, ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["zotero_item_key"] == "NEW_ITEM_KEY"
        mock_ingest.assert_called_once()
        call_kwargs = mock_ingest.call_args[1]
        assert call_kwargs["title"] == "Test Paper Title"
        assert call_kwargs["doi"] == "10.1234/test"
        assert call_kwargs["authors"] == "Smith J, Jones K"
        assert call_kwargs["abstract"] == "An abstract."
        assert call_kwargs["year"] == "2024"
        assert call_kwargs["journal"] == "Nature"

    async def test_no_auto_ingest(self, mock_ctx):
        resolution = make_resolution(metadata={"title": "Test Paper"})
        download = make_download_result()

        with (
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper.ingest_paper") as mock_ingest,
        ):
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", auto_ingest=False, ctx=mock_ctx)

        assert result["status"] == "complete"
        assert "file_path" in result
        assert "provenance" in result
        assert "message" in result
        assert "zotero_item_key" not in result
        mock_ingest.assert_not_called()

    async def test_skip_ingest_no_title(self, mock_ctx):
        resolution = make_resolution(metadata={"authors": "Smith J"})
        download = make_download_result()

        with (
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper.ingest_paper") as mock_ingest,
        ):
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", auto_ingest=True, ctx=mock_ctx)

        # The download succeeded but nothing reached Zotero, so the call is not a success.
        assert result["status"] == "partial"
        assert result["download_status"] == "complete"
        assert result["zotero_ingest"]["status"] == "skipped"
        assert result["zotero_ingest"]["error"]["code"] == "INGEST_METADATA_MISSING"
        assert "zotero_item_key" not in result
        assert "file_path" in result
        assert "zotero_item_key" not in result
        mock_ingest.assert_not_called()

    async def test_provenance_format(self, mock_ctx):
        metadata = {"title": "Provenance Test Paper"}
        resolution = make_resolution(metadata=metadata)
        download = make_download_result()
        mock_zot = make_mock_zotero()

        with (
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper._get_write_client", return_value=(mock_zot, mock_zot)),
        ):
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", auto_ingest=True, ctx=mock_ctx)

        assert result["status"] == "complete"
        assert "zotero_item_key" in result
        # The first write is the parent item; the second is its attachment.
        template = mock_zot.create_items.call_args_list[0][0][0][0]
        assert "[Paper Ingest Provenance]" in template.get("extra", "")

    async def test_partial_metadata(self, mock_ctx):
        metadata = {"title": "Partial Metadata Paper"}
        resolution = make_resolution(metadata=metadata)
        download = make_download_result()
        ingest_result = IngestResult(item_key="PARTIAL_KEY", attachment_status="stored")
        mock_zot = make_mock_zotero("PARTIAL_KEY")

        with (
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper._get_write_client", return_value=(mock_zot, mock_zot)),
            patch("zotero_mcp.tools.acquire_paper.ingest_paper", return_value=ingest_result) as mock_ingest,
        ):
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", auto_ingest=True, ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["zotero_item_key"] == "PARTIAL_KEY"
        mock_ingest.assert_called_once()
        call_kwargs = mock_ingest.call_args[1]
        assert call_kwargs["title"] == "Partial Metadata Paper"
        assert call_kwargs.get("authors") is None
        assert call_kwargs.get("abstract") is None
        assert call_kwargs.get("year") is None
        assert call_kwargs.get("journal") is None

    async def test_auto_ingest_default_false(self, mock_ctx):
        resolution = make_resolution(metadata={"title": "Default Test"})
        download = make_download_result()

        with (
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper.ingest_paper") as mock_ingest,
        ):
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", ctx=mock_ctx)

        assert result["status"] == "complete"
        assert "zotero_item_key" not in result
        mock_ingest.assert_not_called()

    async def test_auto_ingest_inherits_config_when_omitted(self, mock_ctx):
        resolution = make_resolution(metadata={"title": "Config Enabled"})
        download = make_download_result()
        ingest_result = IngestResult(item_key="CONFIG_KEY", attachment_status="stored")
        mock_zot = make_mock_zotero("CONFIG_KEY")

        with (
            patch("zotero_mcp.tools.acquire_paper.load_acquisition_config") as mock_load_config,
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper._get_write_client", return_value=(mock_zot, mock_zot)),
            patch("zotero_mcp.tools.acquire_paper.ingest_paper", return_value=ingest_result) as mock_ingest,
        ):
            from zotero_mcp.acquisition.config import AcquisitionConfig

            mock_load_config.return_value = AcquisitionConfig(auto_ingest=True)
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["zotero_item_key"] == "CONFIG_KEY"
        mock_ingest.assert_called_once()

    async def test_explicit_false_overrides_config_auto_ingest(self, mock_ctx):
        resolution = make_resolution(metadata={"title": "Config Disabled"})
        download = make_download_result()

        with (
            patch("zotero_mcp.tools.acquire_paper.load_acquisition_config") as mock_load_config,
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as mock_dl_cls,
            patch("zotero_mcp.tools.acquire_paper.ingest_paper") as mock_ingest,
        ):
            from zotero_mcp.acquisition.config import AcquisitionConfig

            mock_load_config.return_value = AcquisitionConfig(auto_ingest=True)
            mock_dl_cls.return_value.download = AsyncMock(return_value=download)
            result = await acquire_paper("10.1234/test", auto_ingest=False, ctx=mock_ctx)

        assert result["status"] == "complete"
        assert "zotero_item_key" not in result
        mock_ingest.assert_not_called()

    async def test_direct_browser_access_precedes_libproxy_fallback(self, mock_ctx, bridge_artifact):
        resolution = make_resolution(metadata={"title": "Campus Access"}, requires_session=True)
        resolution.best_location.url = "https://libproxy.snu.ac.kr/link.n2s?url=https%3A%2F%2Fdoi.org%2F10.1234%2Ftest"
        resolution.best_location.session_kind = "libproxy"

        config = AcquisitionConfig(
            institutional_access=InstitutionalConfig(
                enabled=True,
                provider="libproxy",
                libproxy_base_url="https://libproxy.snu.ac.kr/link.n2s",
            )
        )

        direct_result = bridge_artifact("direct.pdf")

        with (
            patch("zotero_mcp.tools.acquire_paper.load_acquisition_config", return_value=config),
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.BridgeClient") as MockBridge,
        ):
            mock_bridge = MagicMock()
            mock_bridge.configured = True
            mock_bridge.health = AsyncMock(return_value=READY_HEALTH)
            mock_bridge.download = AsyncMock(return_value=direct_result)
            MockBridge.return_value = mock_bridge

            result = await acquire_paper("10.1234/test", session_name="libproxy-snu", ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["message"] == "Downloaded via direct browser access"
        assert result["provenance"]["access_source"] == "direct"
        mock_bridge.download.assert_awaited_once()
        direct_request = mock_bridge.download.call_args[0][0]
        assert direct_request.candidate_url == "https://doi.org/10.1234/test"

    async def test_libproxy_fallback_only_after_explicit_paywall(self, mock_ctx, bridge_artifact):
        resolution = make_resolution(metadata={"title": "Fallback Access"}, requires_session=True)
        resolution.best_location.url = "https://libproxy.snu.ac.kr/link.n2s?url=https%3A%2F%2Fdoi.org%2F10.1234%2Ftest"
        resolution.best_location.session_kind = "libproxy"

        config = AcquisitionConfig(
            institutional_access=InstitutionalConfig(
                enabled=True,
                provider="libproxy",
                libproxy_base_url="https://libproxy.snu.ac.kr/link.n2s",
            )
        )

        direct_result = BridgeDownloadResult(
            status="auth_required",
            auth_state="expired",
            error_code="AUTH_REQUIRED",
            message="Login form detected",
        )
        proxy_result = bridge_artifact("proxy.pdf")

        with (
            patch("zotero_mcp.tools.acquire_paper.load_acquisition_config", return_value=config),
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.BridgeClient") as MockBridge,
        ):
            mock_bridge = MagicMock()
            mock_bridge.configured = True
            mock_bridge.health = AsyncMock(return_value=READY_HEALTH)
            mock_bridge.download = AsyncMock(side_effect=[direct_result, proxy_result])
            MockBridge.return_value = mock_bridge

            result = await acquire_paper("10.1234/test", session_name="libproxy-snu", ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["provenance"]["access_source"] == "institutional"
        assert mock_bridge.download.call_count == 2
        first_request = mock_bridge.download.call_args_list[0][0][0]
        second_request = mock_bridge.download.call_args_list[1][0][0]
        assert first_request.candidate_url == "https://doi.org/10.1234/test"
        assert second_request.candidate_url == resolution.best_location.url

    async def test_domain_blocked_direct_browser_access_falls_back_to_libproxy(self, mock_ctx, bridge_artifact):
        resolution = make_resolution(metadata={"title": "Blocked Direct Access"}, requires_session=True)
        resolution.best_location.url = "https://libproxy.snu.ac.kr/link.n2s?url=https%3A%2F%2Fdoi.org%2F10.1234%2Ftest"
        resolution.best_location.session_kind = "libproxy"
        config = AcquisitionConfig(
            institutional_access=InstitutionalConfig(
                enabled=True,
                provider="libproxy",
                libproxy_base_url="https://libproxy.snu.ac.kr/link.n2s",
            )
        )
        direct_result = BridgeDownloadResult(
            status="failed",
            auth_state="ready",
            error_code="DOMAIN_BLOCKED",
            message="Candidate domain denied",
        )
        proxy_result = bridge_artifact("proxy.pdf")

        with (
            patch("zotero_mcp.tools.acquire_paper.load_acquisition_config", return_value=config),
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.BridgeClient") as MockBridge,
        ):
            mock_bridge = MagicMock()
            mock_bridge.configured = True
            mock_bridge.health = AsyncMock(return_value=READY_HEALTH)
            mock_bridge.download = AsyncMock(side_effect=[direct_result, proxy_result])
            MockBridge.return_value = mock_bridge

            result = await acquire_paper("10.1234/test", session_name="libproxy-snu", ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["provenance"]["access_source"] == "institutional"
        assert mock_bridge.download.call_count == 2

    async def test_explicit_libproxy_url_uses_bridge_with_session_name(self, mock_ctx, bridge_artifact):
        resolution = make_resolution(identifier_type="url")
        resolution.best_location.url = "https://libproxy.snu.ac.kr/link.n2s?url=https%3A%2F%2Fexample.com%2Fpaper"
        resolution.best_location.access_method = "direct"
        resolution.best_location.requires_session = False

        config = AcquisitionConfig(
            institutional_access=InstitutionalConfig(
                enabled=True,
                provider="libproxy",
                libproxy_base_url="https://libproxy.snu.ac.kr/link.n2s",
            )
        )

        bridge_result = bridge_artifact("libproxy-url.pdf")

        with (
            patch("zotero_mcp.tools.acquire_paper.load_acquisition_config", return_value=config),
            patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
            patch("zotero_mcp.tools.acquire_paper.BridgeClient") as MockBridge,
        ):
            mock_bridge = MagicMock()
            mock_bridge.configured = True
            mock_bridge.health = AsyncMock(return_value=READY_HEALTH)
            mock_bridge.download = AsyncMock(return_value=bridge_result)
            MockBridge.return_value = mock_bridge

            result = await acquire_paper(resolution.best_location.url, session_name="libproxy-snu", ctx=mock_ctx)

        assert result["status"] == "complete"
        assert result["provenance"]["bridge_session"] == "libproxy-snu"
        assert result["provenance"]["access_source"] == "institutional"
        mock_bridge.download.assert_awaited_once()
        request = mock_bridge.download.call_args[0][0]
        assert request.candidate_url == resolution.best_location.url


@pytest.mark.asyncio
async def test_auto_ingest_preserves_download_on_quota_failure(mock_ctx, tmp_path):
    from pyzotero.errors import RequestEntityTooLargeError

    resolution = make_resolution(metadata={"title": "An arXiv paper"}, identifier_type="arxiv")
    resolution.identifier_value = "2401.12345"
    path = tmp_path / "article.pdf"
    path.write_bytes(make_pdf("arxiv synthetic"))
    zot = make_mock_zotero()
    zot.upload_attachments.side_effect = RequestEntityTooLargeError()

    with (
        patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
        patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as downloader,
        patch("zotero_mcp.tools.acquire_paper._get_write_client", return_value=(zot, zot)),
    ):
        downloader.return_value.download = AsyncMock(return_value=make_download_result(path))
        result = await acquire_paper("2401.12345", auto_ingest=True, ctx=mock_ctx)

    # Download and Zotero persistence are separate outcomes; a partial ingest is
    # never reported as overall success.
    assert result["status"] == "partial"
    assert result["download_status"] == "complete"
    assert result["file_path"] == str(path)
    ingest = result["zotero_ingest"]
    assert ingest["status"] == "partial"
    assert ingest["item_key"] == result["zotero_item_key"]
    assert ingest["attachment_key"]
    assert ingest["attachment_error"]["code"] == "ATTACHMENT_QUOTA_EXCEEDED"
    parent = zot.create_items.call_args_list[0].args[0][0]
    assert parent["extra"].startswith("arXiv: 2401.12345\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ingest_outcome", "ingest_status"),
    [
        (IngestResult(item_key="STORED01", attachment_status="stored"), "complete"),
        (IngestResult(item_key="NOFILE01"), "partial"),
        (
            PipelineError(step="ingest", code="CREATE_ERROR", message="Could not confirm Zotero item creation."),
            "failed",
        ),
    ],
)
async def test_overall_status_is_complete_only_when_ingest_stored_the_file(mock_ctx, ingest_outcome, ingest_status):
    resolution = make_resolution(metadata={"title": "Separate outcomes"})
    with (
        patch("zotero_mcp.tools.acquire_paper.resolve_access", new=AsyncMock(return_value=resolution)),
        patch("zotero_mcp.tools.acquire_paper.ArtifactDownloader") as downloader,
        patch("zotero_mcp.tools.acquire_paper._get_write_client", return_value=(MagicMock(), MagicMock())),
        patch("zotero_mcp.tools.acquire_paper.ingest_paper", return_value=ingest_outcome),
    ):
        downloader.return_value.download = AsyncMock(return_value=make_download_result())
        result = await acquire_paper("10.1234/test", auto_ingest=True, ctx=mock_ctx)

    assert result["download_status"] == "complete"
    assert Path(result["file_path"]).is_file()
    assert result["zotero_ingest"]["status"] == ingest_status
    assert result["status"] == ("complete" if ingest_status == "complete" else "partial")
