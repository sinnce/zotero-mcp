"""PKB37 N1 — canonical owner acquisition provenance (offline, fake-only).

All network, config and Zotero client dependencies are mocked. Artifacts are
synthetic PDF bytes written under pytest's ``tmp_path``.
"""

from __future__ import annotations

import hashlib
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import make_pdf

import zotero_mcp.acquisition.resolver as resolver_mod
from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult, BridgeHealthResult
from zotero_mcp.acquisition.config import AcquisitionConfig, InstitutionalConfig
from zotero_mcp.acquisition.ingest import ingest_paper
from zotero_mcp.acquisition.types import (
    AccessLocation,
    AccessResolution,
    ArtifactDownload,
    IngestResult,
    PipelineError,
    ProvenanceMetadata,
)
from zotero_mcp.tools.acquire_paper import acquire_paper
from zotero_mcp.tools.resolve_paper_access import resolve_paper_access

DOI = "10.1234/prov.test"
SYNTHETIC_PDF = make_pdf("synthetic offline provenance artifact")

ACQ = "zotero_mcp.tools.acquire_paper"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_normalize(value: str):
    if value.startswith("http"):
        return SimpleNamespace(type="url", value=value)
    if value.startswith("arxiv:"):
        return SimpleNamespace(type="arxiv", value=value[len("arxiv:") :])
    return SimpleNamespace(type="doi", value=value)


def _res(locations=None, best=None, metadata=None, identifier_type="doi", value=DOI):
    return AccessResolution(
        identifier_type=identifier_type,
        identifier_value=value,
        locations=list(locations or []),
        best_location=best,
        metadata=dict(metadata or {}),
    )


def _source_cls(result):
    cls = MagicMock()
    cls.return_value.resolve = AsyncMock(return_value=result if result is not None else _res())
    return cls


def _resolver_config(institutional=False):
    return SimpleNamespace(
        unpaywall_email="offline@example.invalid",
        institutional_access=SimpleNamespace(enabled=institutional),
    )


@contextmanager
def patched_sources(unpaywall=None, s2=None, pmc=None, arxiv=None, inst=None, translation_item=None):
    """Patch every network-backed resolver source used by resolve_access."""
    translators = MagicMock()
    translators.translate = AsyncMock(side_effect=lambda canonical: canonical)
    with ExitStack() as stack:
        mocks = {
            "unpaywall": stack.enter_context(patch.object(resolver_mod, "UnpaywallClient", _source_cls(unpaywall))),
            "s2": stack.enter_context(patch.object(resolver_mod, "SemanticScholarResolver", _source_cls(s2))),
            "pmc": stack.enter_context(patch.object(resolver_mod, "PMCOAResolver", _source_cls(pmc))),
            "arxiv": stack.enter_context(patch.object(resolver_mod, "ArxivResolver", _source_cls(arxiv))),
            "inst": stack.enter_context(patch.object(resolver_mod, "InstitutionalResolver", _source_cls(inst))),
        }
        stack.enter_context(patch.object(resolver_mod, "normalize", side_effect=_fake_normalize))
        stack.enter_context(patch.object(resolver_mod, "_URL_TRANSLATORS", translators))
        stack.enter_context(
            patch.object(resolver_mod, "_translation_server_item_for_url", return_value=translation_item)
        )
        yield mocks


def _fake_downloader_cls(tmp_path, content=SYNTHETIC_PDF, *, size_override="auto", write=True, error=None):
    """ArtifactDownloader stand-in that materializes synthetic bytes like the real one."""
    cls = MagicMock()

    async def _download(url, *, expected_type="application/pdf", dest_dir=None):
        if error is not None:
            return error
        path = tmp_path / "downloaded.pdf"
        if write:
            path.write_bytes(content)
        size = len(content) if size_override == "auto" else size_override
        return ArtifactDownload(
            file_path=path,
            content_type="application/pdf",
            size_bytes=size,
            provenance=ProvenanceMetadata(artifact_type="pdf"),
        )

    cls.return_value.download = AsyncMock(side_effect=_download)
    return cls


def _mock_zotero(item_key="NEWKEY"):
    """Fake write client for the keyed ingest: an empty library that stores uploads."""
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
    uploaded: dict[str, bytes] = {}

    def _upload(attachments, basedir):
        for attachment in attachments:
            uploaded[attachment["key"]] = (Path(basedir) / attachment["filename"]).read_bytes()

    zot.upload_attachments.side_effect = _upload
    zot.file.side_effect = lambda key: uploaded[key]
    return zot


def _parent_key(zot) -> str:
    return zot.create_items.call_args_list[0][0][0][0]["key"]


def _libproxy_config():
    return AcquisitionConfig(
        institutional_access=InstitutionalConfig(
            enabled=True,
            provider="libproxy",
            libproxy_base_url="https://libproxy.example.edu/link.n2s",
        )
    )


def _loc(url, resolver=None, license=None, access_method="oa", **kw):
    return AccessLocation(url=url, access_method=access_method, license=license, resolver_name=resolver, **kw)


# ---------------------------------------------------------------------------
# types: additive / positional compatibility
# ---------------------------------------------------------------------------


def test_access_location_resolver_identity_is_additive_and_positional_compatible():
    loc = AccessLocation("https://x/p.pdf", "oa", "cc-by", "published", True, "libproxy")
    assert loc.license == "cc-by"
    assert loc.session_kind == "libproxy"
    assert loc.resolver_name is None
    assert loc.to_dict()["resolver_name"] is None


def test_provenance_binding_fields_default_none():
    prov = ProvenanceMetadata("oa", "unpaywall")
    d = prov.to_dict()
    assert d["access_source"] == "oa" and d["resolver_name"] == "unpaywall"
    assert d["sha256"] is None and d["byte_count"] is None
    assert "source_url" not in d


# ---------------------------------------------------------------------------
# resolver orchestration identity stamping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestResolverIdentity:
    async def test_doi_fallback_to_semantic_scholar(self):
        s2_loc = _loc("https://s2.example/paper.pdf")
        pmc_loc = _loc("https://pmc.example/paper.pdf", license="cc-by")
        with patched_sources(
            unpaywall=_res(metadata={"title": "T"}),
            s2=_res([s2_loc], s2_loc),
            pmc=_res([pmc_loc], pmc_loc),
        ):
            result = await resolver_mod.resolve_access(DOI, _resolver_config())
        assert result.best_location is s2_loc
        assert result.best_location.resolver_name == "semantic_scholar"
        assert result.best_location.license is None
        assert [loc.resolver_name for loc in result.locations] == ["semantic_scholar", "pmc_oa"]

    async def test_doi_fallback_to_pmc(self):
        pmc_loc = _loc("https://pmc.example/paper.pdf", license="cc-by")
        with patched_sources(unpaywall=_res(), s2=_res(), pmc=_res([pmc_loc], pmc_loc)):
            result = await resolver_mod.resolve_access(DOI, _resolver_config())
        assert result.best_location.url == "https://pmc.example/paper.pdf"
        assert result.best_location.resolver_name == "pmc_oa"
        assert result.best_location.license == "cc-by"

    async def test_priority_unchanged_unpaywall_first(self):
        up_loc = _loc("https://oa.example/up.pdf", license="cc-by")
        s2_loc = _loc("https://s2.example/paper.pdf")
        pmc_loc = _loc("https://pmc.example/paper.pdf")
        with patched_sources(
            unpaywall=_res([up_loc], up_loc),
            s2=_res([s2_loc], s2_loc),
            pmc=_res([pmc_loc], pmc_loc),
        ):
            result = await resolver_mod.resolve_access(DOI, _resolver_config())
        assert result.best_location is up_loc
        assert result.best_location.resolver_name == "unpaywall"
        assert [loc.url for loc in result.locations] == [up_loc.url, s2_loc.url, pmc_loc.url]
        assert [loc.resolver_name for loc in result.locations] == ["unpaywall", "semantic_scholar", "pmc_oa"]

    async def test_best_location_absent_from_locations_is_stamped(self):
        up_best = _loc("https://oa.example/best-only.pdf")
        with patched_sources(unpaywall=_res([], up_best)):
            result = await resolver_mod.resolve_access(DOI, _resolver_config())
        assert result.best_location is up_best
        assert result.best_location.resolver_name == "unpaywall"

    async def test_arxiv_identity(self):
        ax = _loc("https://arxiv.org/pdf/2301.00001.pdf")
        with patched_sources(arxiv=_res([ax], ax, identifier_type="arxiv", value="2301.00001")):
            result = await resolver_mod.resolve_access("arxiv:2301.00001", _resolver_config())
        assert result.best_location.resolver_name == "arxiv"

    async def test_institutional_identity_only_after_oa_sources_empty(self):
        inst_loc = _loc(
            "https://libproxy.example.edu/link.n2s?url=x",
            access_method="institutional",
            requires_session=True,
            session_kind="libproxy",
        )
        with patched_sources(inst=_res([inst_loc], inst_loc)):
            result = await resolver_mod.resolve_access(DOI, _resolver_config(institutional=True))
        assert result.best_location is inst_loc
        assert result.best_location.resolver_name == "institutional"

    async def test_institutional_does_not_preempt_oa(self):
        s2_loc = _loc("https://s2.example/paper.pdf")
        inst_loc = _loc("https://libproxy.example.edu/x", access_method="institutional")
        with patched_sources(s2=_res([s2_loc], s2_loc), inst=_res([inst_loc], inst_loc)):
            result = await resolver_mod.resolve_access(DOI, _resolver_config(institutional=True))
        assert result.best_location.resolver_name == "semantic_scholar"
        assert result.locations[-1].resolver_name == "institutional"

    async def test_direct_url_identity(self):
        url = "https://publisher.example/article/1"
        with patched_sources(translation_item=None):
            result = await resolver_mod.resolve_access(url, _resolver_config())
        assert result.best_location.url == url
        assert result.best_location.access_method == "direct"
        assert result.best_location.resolver_name == "direct_url"

    async def test_translation_server_identity_on_url_with_doi(self):
        url = "https://publisher.example/article/2"
        item = {
            "DOI": DOI,
            "title": "Translated",
            "attachments": [{"url": "https://publisher.example/article/2.pdf", "mimeType": "application/pdf"}],
        }
        with patched_sources(translation_item=item):
            result = await resolver_mod.resolve_access(url, _resolver_config())
        assert result.identifier_type == "doi"
        assert result.best_location.url == "https://publisher.example/article/2.pdf"
        assert result.best_location.resolver_name == "translation_server"
        direct = [loc for loc in result.locations if loc.access_method == "direct"]
        assert direct and direct[0].resolver_name == "direct_url"


# ---------------------------------------------------------------------------
# resolve tool display
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestResolveDisplay:
    async def test_display_uses_actual_fallback_identity_and_unknown_license(self):
        s2_loc = _loc("https://s2.example/paper.pdf")
        with (
            patched_sources(unpaywall=_res(metadata={"title": "T"}), s2=_res([s2_loc], s2_loc)),
            patch("zotero_mcp.acquisition.config.load_acquisition_config", return_value=_resolver_config()),
        ):
            text = await resolve_paper_access(DOI, MagicMock())
        assert "resolver_name: semantic_scholar" in text
        assert "Unpaywall" not in text
        assert "license: unknown" in text
        assert "source_url" not in text

    async def test_display_pmc_license(self):
        pmc_loc = _loc("https://pmc.example/p.pdf", license="cc-by")
        with (
            patched_sources(pmc=_res([pmc_loc], pmc_loc)),
            patch("zotero_mcp.acquisition.config.load_acquisition_config", return_value=_resolver_config()),
        ):
            text = await resolve_paper_access(DOI, MagicMock())
        assert "resolver_name: pmc_oa" in text
        assert "license: cc-by" in text

    async def test_display_missing_identity_is_unknown_not_inferred(self):
        loc = _loc("https://example.com/p.pdf")  # no resolver identity
        res = _res([loc], loc)
        with (
            patch("zotero_mcp.acquisition.resolver.resolve_access", new=AsyncMock(return_value=res)),
            patch("zotero_mcp.acquisition.config.load_acquisition_config", return_value=_resolver_config()),
        ):
            text = await resolve_paper_access(DOI, MagicMock())
        assert "resolver_name: unknown" in text
        assert "Unpaywall" not in text


# ---------------------------------------------------------------------------
# acquire: HTTP path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAcquireHttpProvenance:
    async def test_independent_acquisition_uses_its_own_selected_source(self, tmp_path):
        # An earlier resolve saw Unpaywall; the acquisition's own resolve sees
        # only S2. Provenance must reflect the acquisition's selection.
        up_loc = _loc("https://oa.example/up.pdf", license="cc-by")
        with (
            patched_sources(unpaywall=_res([up_loc], up_loc)),
            patch("zotero_mcp.acquisition.config.load_acquisition_config", return_value=_resolver_config()),
        ):
            earlier = await resolve_paper_access(DOI, MagicMock())
        assert "resolver_name: unpaywall" in earlier

        s2_loc = _loc("https://s2.example/paper.pdf")
        dl_cls = _fake_downloader_cls(tmp_path)
        with (
            patched_sources(unpaywall=_res(metadata={"title": "T"}), s2=_res([s2_loc], s2_loc)),
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
        ):
            out = await acquire_paper(DOI, auto_ingest=False, ctx=MagicMock())

        assert out["status"] == "complete"
        dl_cls.return_value.download.assert_awaited_once()
        assert dl_cls.return_value.download.call_args[0][0] == "https://s2.example/paper.pdf"
        prov = out["provenance"]
        assert prov["resolver_name"] == "semantic_scholar"
        assert "source_url" not in prov
        assert prov.get("license") is None
        assert prov["access_source"] == "oa"
        assert prov["sha256"] == _sha(SYNTHETIC_PDF)
        assert prov["byte_count"] == len(SYNTHETIC_PDF)
        assert _sha(Path(out["file_path"]).read_bytes()) == prov["sha256"]

    async def test_real_downloader_bytes_hashed(self, tmp_path):
        loc = _loc("https://pmc.example/real.pdf", resolver="pmc_oa", license="cc-by")
        res = _res([loc], loc)
        http_result = SimpleNamespace(
            success=True,
            content=SYNTHETIC_PDF,
            content_type="application/pdf",
            error_message=None,
            status_code=200,
        )
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=res)),
            patch("zotero_mcp.acquisition.download.fetch_with_retry", new=AsyncMock(return_value=http_result)),
            patch(f"{ACQ}.tempfile.mkdtemp", return_value=str(tmp_path / "dl")),
        ):
            out = await acquire_paper(DOI, auto_ingest=False, ctx=MagicMock())
        assert out["status"] == "complete", out
        assert out["provenance"]["sha256"] == _sha(SYNTHETIC_PDF)
        assert out["provenance"]["byte_count"] == len(SYNTHETIC_PDF)
        assert out["provenance"]["resolver_name"] == "pmc_oa"
        assert out["provenance"]["license"] == "cc-by"
        assert out["provenance"]["artifact_type"] == "pdf"

    async def test_exact_provenance_propagates_to_auto_ingest(self, tmp_path):
        pmc_loc = _loc("https://pmc.example/paper.pdf", license="cc-by")
        dl_cls = _fake_downloader_cls(tmp_path)
        with (
            patched_sources(unpaywall=_res(metadata={"title": "PMC Paper"}), pmc=_res([pmc_loc], pmc_loc)),
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
            patch(f"{ACQ}._get_write_client", return_value=(MagicMock(), MagicMock())),
            patch(
                f"{ACQ}.ingest_paper", return_value=IngestResult(item_key="K1", attachment_status="stored")
            ) as mock_ingest,
        ):
            out = await acquire_paper(DOI, auto_ingest=True, ctx=MagicMock())

        assert out["status"] == "complete"
        assert out["zotero_item_key"] == "K1"
        passed = mock_ingest.call_args[1]["provenance"]
        assert isinstance(passed, ProvenanceMetadata)
        assert {k: v for k, v in passed.to_dict().items() if v is not None} == out["provenance"]
        assert passed.resolver_name == "pmc_oa"
        assert passed.license == "cc-by"
        assert passed.sha256 == _sha(SYNTHETIC_PDF)
        assert passed.byte_count == len(SYNTHETIC_PDF)
        assert mock_ingest.call_args[1]["file_path"] == Path(out["file_path"])

    async def test_auto_ingest_persists_binding_in_extra(self, tmp_path):
        s2_loc = _loc("https://s2.example/paper.pdf")
        dl_cls = _fake_downloader_cls(tmp_path)
        zot = _mock_zotero("PERSISTED")
        with (
            patched_sources(unpaywall=_res(metadata={"title": "S2 Paper"}), s2=_res([s2_loc], s2_loc)),
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
            patch(f"{ACQ}._get_write_client", return_value=(zot, zot)),
        ):
            out = await acquire_paper(DOI, auto_ingest=True, ctx=MagicMock())

        assert out["status"] == "complete"
        assert out["zotero_ingest"]["status"] == "complete"
        assert out["zotero_item_key"] == _parent_key(zot)
        extra = zot.create_items.call_args_list[0][0][0][0]["extra"]
        assert "resolver_name: semantic_scholar" in extra
        assert f"sha256: {_sha(SYNTHETIC_PDF)}" in extra
        assert f"byte_count: {len(SYNTHETIC_PDF)}" in extra
        assert "license:" not in extra  # unknown license is not fabricated

    async def test_signed_url_downloaded_exactly_but_not_reported_in_provenance(self, tmp_path):
        marker = "SYNTHETIC-SECRET-MARKER-0000"
        signed_url = f"https://user:{marker}@cdn.example/paper.pdf?X-Amz-Signature={marker}&token={marker}"
        loc = _loc(signed_url, resolver="unpaywall", license="cc-by")
        res = _res([loc], loc, {"title": "Signed"})
        dl_cls = _fake_downloader_cls(tmp_path)
        zot = _mock_zotero("SIGNED")
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=res)),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
            patch(f"{ACQ}._get_write_client", return_value=(zot, zot)),
        ):
            out = await acquire_paper(DOI, auto_ingest=True, ctx=MagicMock())

        assert out["status"] == "complete"
        # Downloader receives the exact selected URL, unmodified.
        assert dl_cls.return_value.download.call_args[0][0] == signed_url
        prov = out["provenance"]
        assert "source_url" not in prov
        assert marker not in str(prov)
        assert marker not in str(out)
        assert prov["resolver_name"] == "unpaywall"
        assert prov["license"] == "cc-by"
        assert prov["access_source"] == "oa"
        assert prov["sha256"] == _sha(SYNTHETIC_PDF)
        assert prov["byte_count"] == len(SYNTHETIC_PDF)
        extra = zot.create_items.call_args_list[0][0][0][0]["extra"]
        assert marker not in extra

    async def test_missing_identity_fails_without_download(self, tmp_path):
        loc = _loc("https://example.com/p.pdf")  # resolver_name missing
        dl_cls = _fake_downloader_cls(tmp_path)
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=_res([loc], loc, {"title": "T"}))),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
            patch(f"{ACQ}.ingest_paper") as mock_ingest,
        ):
            out = await acquire_paper(DOI, auto_ingest=True, ctx=MagicMock())
        assert out["status"] == "failed"
        assert out["error_code"] == "PROVENANCE_IDENTITY_MISSING"
        assert "provenance" not in out
        dl_cls.return_value.download.assert_not_called()
        mock_ingest.assert_not_called()

    async def test_missing_file_fails(self, tmp_path):
        loc = _loc("https://oa.example/p.pdf", resolver="unpaywall")
        dl_cls = _fake_downloader_cls(tmp_path, write=False)
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=_res([loc], loc, {"title": "T"}))),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
            patch(f"{ACQ}.ingest_paper") as mock_ingest,
        ):
            out = await acquire_paper(DOI, auto_ingest=True, ctx=MagicMock())
        assert out["status"] == "failed"
        assert out["error_code"] == "ARTIFACT_FILE_MISSING"
        assert "provenance" not in out and "sha256" not in str(out)
        mock_ingest.assert_not_called()

    async def test_missing_size_fails(self, tmp_path):
        loc = _loc("https://oa.example/p.pdf", resolver="unpaywall")
        dl_cls = _fake_downloader_cls(tmp_path, size_override=None)
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=_res([loc], loc))),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
        ):
            out = await acquire_paper(DOI, auto_ingest=False, ctx=MagicMock())
        assert out["status"] == "failed"
        assert out["error_code"] == "ARTIFACT_SIZE_MISSING"
        assert "provenance" not in out

    async def test_size_mismatch_fails(self, tmp_path):
        loc = _loc("https://oa.example/p.pdf", resolver="unpaywall")
        dl_cls = _fake_downloader_cls(tmp_path, size_override=len(SYNTHETIC_PDF) + 1)
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=_res([loc], loc))),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
        ):
            out = await acquire_paper(DOI, auto_ingest=False, ctx=MagicMock())
        assert out["status"] == "failed"
        assert out["error_code"] == "ARTIFACT_SIZE_MISMATCH"
        assert "provenance" not in out

    async def test_download_error_has_code_and_no_proof(self, tmp_path):
        loc = _loc("https://oa.example/p.pdf", resolver="unpaywall")
        err = PipelineError(step="download", code="HTTP_ERROR", message="boom", recoverable=True)
        dl_cls = _fake_downloader_cls(tmp_path, error=err)
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=AcquisitionConfig()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=_res([loc], loc))),
            patch(f"{ACQ}.ArtifactDownloader", dl_cls),
        ):
            out = await acquire_paper(DOI, auto_ingest=False, ctx=MagicMock())
        assert out["status"] == "failed"
        assert out["error_code"] == "HTTP_ERROR"
        assert "provenance" not in out


# ---------------------------------------------------------------------------
# acquire: bridge routes
# ---------------------------------------------------------------------------


def _institutional_resolution(title="Campus"):
    loc = AccessLocation(
        url="https://libproxy.example.edu/link.n2s?url=https%3A%2F%2Fdoi.org%2F10.1234%2Fprov.test",
        access_method="institutional",
        license="publisher-tdm",
        requires_session=True,
        session_kind="libproxy",
        resolver_name="institutional",
    )
    return _res([loc], loc, {"title": title})


_READY = BridgeHealthResult(True, "http://127.0.0.1:9870", "ready", "Bridge is ready.")


def _bridge_cls(results):
    """A configured bridge double: ready health, scripted async downloads."""
    cls = MagicMock()
    bridge = MagicMock()
    bridge.configured = True
    bridge.health = AsyncMock(return_value=_READY)
    if isinstance(results, list):
        bridge.download = AsyncMock(side_effect=results)
    else:
        bridge.download = AsyncMock(return_value=results)
    cls.return_value = bridge
    return cls, bridge


@pytest.mark.asyncio
class TestBridgeRouteProvenance:
    async def test_direct_browser_route_does_not_borrow_institutional_identity(self, bridge_artifact):
        direct_bytes = SYNTHETIC_PDF + b"direct"
        res = _institutional_resolution()
        cls, bridge = _bridge_cls(bridge_artifact("direct.pdf", direct_bytes))
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=_libproxy_config()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=res)),
            patch(f"{ACQ}.BridgeClient", cls),
        ):
            out = await acquire_paper(DOI, session_name="libproxy-test", auto_ingest=False, ctx=MagicMock())

        assert out["status"] == "complete"
        prov = out["provenance"]
        assert prov["access_source"] == "direct"
        assert prov["resolver_name"] == "doi_direct_browser"
        assert prov.get("artifact_type") is None
        assert "source_url" not in prov
        assert bridge.download.call_args[0][0].candidate_url == f"https://doi.org/{DOI}"
        assert prov.get("license") is None
        assert prov.get("proxy_provider") is None
        assert prov["bridge_session"] == "libproxy-test"
        # The binding covers the verified private copy that is returned.
        assert Path(out["file_path"]).read_bytes() == direct_bytes
        assert prov["sha256"] == _sha(direct_bytes)
        assert prov["byte_count"] == len(direct_bytes)
        bridge.download.assert_awaited_once()

    async def test_institutional_route_after_paywall_binds_proxy_file(self, bridge_artifact):
        proxy_bytes = SYNTHETIC_PDF + b"proxy"
        res = _institutional_resolution()
        cls, bridge = _bridge_cls(
            [
                BridgeDownloadResult(status="auth_required", auth_state="expired", error_code="AUTH_REQUIRED"),
                bridge_artifact("proxy.pdf", proxy_bytes),
            ]
        )
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=_libproxy_config()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=res)),
            patch(f"{ACQ}.BridgeClient", cls),
            patch(f"{ACQ}._get_write_client", return_value=(MagicMock(), MagicMock())),
            patch(
                f"{ACQ}.ingest_paper", return_value=IngestResult(item_key="BR1", attachment_status="stored")
            ) as mock_ingest,
        ):
            out = await acquire_paper(DOI, session_name="libproxy-test", auto_ingest=True, ctx=MagicMock())

        assert out["status"] == "complete"
        assert Path(out["file_path"]).read_bytes() == proxy_bytes
        prov = out["provenance"]
        assert prov["access_source"] == "institutional"
        assert prov["resolver_name"] == "institutional"
        assert prov.get("artifact_type") is None
        assert "source_url" not in prov
        assert bridge.download.call_args_list[1][0][0].candidate_url == res.best_location.url
        assert prov["license"] == "publisher-tdm"
        assert prov["proxy_provider"] == "libproxy"
        assert prov["fallback_reason"] == "AUTH_REQUIRED"
        assert prov["sha256"] == _sha(proxy_bytes)
        assert prov["byte_count"] == len(proxy_bytes)
        passed = mock_ingest.call_args[1]["provenance"]
        assert {k: v for k, v in passed.to_dict().items() if v is not None} == prov
        assert mock_ingest.call_args[1]["file_path"] == Path(out["file_path"])
        assert out["zotero_item_key"] == "BR1"

    async def test_bridge_success_with_missing_file_fails(self, tmp_path):
        res = _institutional_resolution()
        cls, _ = _bridge_cls(
            [
                BridgeDownloadResult(status="auth_required", auth_state="expired", error_code="AUTH_REQUIRED"),
                BridgeDownloadResult(
                    status="complete",
                    auth_state="ready",
                    file_path=str(tmp_path / "missing.pdf"),
                    sha256=_sha(SYNTHETIC_PDF),
                    size_bytes=len(SYNTHETIC_PDF),
                    content_type="application/pdf",
                ),
            ]
        )
        with (
            patch(f"{ACQ}.load_acquisition_config", return_value=_libproxy_config()),
            patch(f"{ACQ}.resolve_access", new=AsyncMock(return_value=res)),
            patch(f"{ACQ}.BridgeClient", cls),
            patch(f"{ACQ}.ingest_paper") as mock_ingest,
        ):
            out = await acquire_paper(DOI, session_name="libproxy-test", auto_ingest=True, ctx=MagicMock())
        # Qualification's staged-artifact verification rejects the missing file first.
        assert out["status"] == "failed"
        assert out["error_code"] == "ARTIFACT_MISSING"
        assert "provenance" not in out
        mock_ingest.assert_not_called()


# ---------------------------------------------------------------------------
# ingest persistence allowlist (fake client)
# ---------------------------------------------------------------------------


def test_ingest_persists_owner_computed_sha256_and_byte_count(tmp_path):
    artifact = tmp_path / "a.pdf"
    artifact.write_bytes(SYNTHETIC_PDF)
    zot = _mock_zotero("ING1")
    prov = ProvenanceMetadata(
        access_source="oa",
        resolver_name="pmc_oa",
        license="cc-by",
        sha256=_sha(SYNTHETIC_PDF),
        byte_count=len(SYNTHETIC_PDF),
    )
    result = ingest_paper(zot, zot, title="Persist", doi=DOI, file_path=artifact, provenance=prov)
    assert isinstance(result, IngestResult)
    # The recorded binding is recomputed from the attached file and equals the acquisition's.
    assert result.provenance == prov
    extra = zot.create_items.call_args_list[0][0][0][0]["extra"]
    assert extra.startswith("[Paper Ingest Provenance]")
    assert "resolver_name: pmc_oa" in extra
    assert "license: cc-by" in extra
    assert f"sha256: {_sha(SYNTHETIC_PDF)}" in extra
    assert f"byte_count: {len(SYNTHETIC_PDF)}" in extra


def test_ingest_omits_binding_when_not_established():
    zot = _mock_zotero("ING2")
    ingest_paper(zot, zot, title="NoBinding", provenance=ProvenanceMetadata(access_source="oa"))
    extra = zot.create_items.call_args_list[0][0][0][0]["extra"]
    assert "sha256" not in extra
    assert "byte_count" not in extra
