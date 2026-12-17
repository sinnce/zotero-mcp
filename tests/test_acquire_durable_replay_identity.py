"""Durable replay never duplicates items and keeps the selected candidate's identity."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import make_pdf

from zotero_mcp.acquisition import bridge_requests, verified_bridge
from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient
from zotero_mcp.acquisition.bridge_client import BridgeDownloadRequest, BridgeDownloadResult, BridgeHealthResult
from zotero_mcp.acquisition.bridge_ownership import BridgeOwnershipError, BridgeOwnershipStore
from zotero_mcp.acquisition.bridge_requests import acquisition_binding, bind_candidates, tool_job_identity
from zotero_mcp.acquisition.config import AcquisitionConfig
from zotero_mcp.acquisition.types import AccessLocation, AccessResolution, IngestResult, ProvenanceMetadata
from zotero_mcp.tools import acquire_paper as acquire_module
from zotero_mcp.tools.acquire_paper import acquire_paper

JOB = "11111111-1111-4111-8111-111111111110"
PDF = make_pdf("durable replay fixture")
SELECTED = {"access_method": "oa", "resolver_name": "unpaywall", "license": "cc-by"}


def _store(root):
    for name in ("producer", "owner"):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    return BridgeOwnershipStore(root / "producer", root / "owner", "fixture", "test-owner", policy_sha256="a" * 64)


def _replayed(tmp_path, ingest_meta, selected):
    import hashlib

    owned = tmp_path / "owned.pdf"
    owned.write_bytes(PDF)
    result = BridgeDownloadResult(
        "complete",
        "ready",
        file_path=str(owned),
        sha256=hashlib.sha256(PDF).hexdigest(),
        size_bytes=len(PDF),
        content_type="application/pdf",
    )
    owner = SimpleNamespace(
        store=MagicMock(), resume_tool=AsyncMock(return_value=(result, "institutional", ingest_meta, selected))
    )
    return owner


async def _replay(tmp_path, monkeypatch, ingest_meta, selected=SELECTED, auto_ingest=True):
    owner = _replayed(tmp_path, ingest_meta, selected)
    bridge = MagicMock(spec_set=AsyncBridgeClient)
    bridge.configured = True
    ingest = MagicMock(return_value=IngestResult(item_key="ITEM0001", attachment_status="stored"))
    monkeypatch.setattr(acquire_module, "BridgeClient", lambda: bridge)
    monkeypatch.setattr(acquire_module, "ingest_paper", ingest)
    monkeypatch.setattr(acquire_module, "_get_write_client", lambda ctx: (MagicMock(), MagicMock()))
    monkeypatch.setattr(
        verified_bridge.VerifiedBridgeAcquisition, "from_environment", classmethod(lambda cls, b: owner)
    )
    monkeypatch.setattr(bridge_requests, "tool_job_identity", lambda *args: {"job_id": JOB})
    resolve = AsyncMock()
    monkeypatch.setattr(acquire_module, "resolve_access", resolve)
    out = await acquire_paper(
        "https://example.org/article", session_name="campus", auto_ingest=auto_ingest, bridge_job_id=JOB
    )
    resolve.assert_not_called()
    return out, ingest


def _meta(identifier_type, value):
    return {
        "identifier_type": identifier_type,
        "identifier_value": value,
        "access_method": "oa",
        "metadata": {"title": "Translated title"},
    }


# --- P1-7 -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_url_only_replay_never_creates_another_item(tmp_path, monkeypatch):
    out, ingest = await _replay(tmp_path, monkeypatch, _meta("url", "https://example.org/article"))
    ingest.assert_not_called()
    assert out["status"] == "partial"
    assert out["download_status"] == "complete"
    assert out["zotero_ingest"]["status"] == "skipped"
    assert out["zotero_ingest"]["error"]["code"] == "INGEST_REPLAY_UNRECONCILED"
    assert out["file_path"].endswith("owned.pdf")


@pytest.mark.asyncio
async def test_doi_replay_still_reconciles_through_deterministic_keys(tmp_path, monkeypatch):
    out, ingest = await _replay(tmp_path, monkeypatch, _meta("doi", "10.1234/x"))
    ingest.assert_called_once()
    assert ingest.call_args.kwargs["doi"] == "10.1234/x"
    assert out["status"] == "complete"


# --- P2: durable resolver and license ---------------------------------------------


@pytest.mark.asyncio
async def test_replay_carries_persisted_resolver_and_license(tmp_path, monkeypatch):
    out, _ = await _replay(tmp_path, monkeypatch, _meta("doi", "10.1234/x"))
    assert out["provenance"]["access_source"] == "oa"
    assert out["provenance"]["resolver_name"] == "unpaywall"
    assert out["provenance"]["license"] == "cc-by"


@pytest.mark.asyncio
async def test_legacy_replay_without_selection_reports_null_identity(tmp_path, monkeypatch):
    out, _ = await _replay(tmp_path, monkeypatch, _meta("doi", "10.1234/x"), selected=None)
    # The saved ingest metadata recorded an OA candidate; it is not relabeled institutional.
    assert out["provenance"]["access_source"] == "oa"
    assert out["provenance"]["resolver_name"] is None
    assert out["provenance"]["license"] is None


def test_selected_candidate_is_persisted_and_pinned(tmp_path):
    store = _store(tmp_path)
    identity = tool_job_identity(store, JOB, "10.5555/x", "synthetic", True, True)
    req = BridgeDownloadRequest("10.5555/x", "https://fixture.example/p.pdf", "synthetic")
    bind_candidates(store, identity, [(req, JOB, "institutional", "")], None, SELECTED)

    assert acquisition_binding(store, JOB, identity)["selected"] == SELECTED
    # Re-binding the same job with another selection is refused.
    with pytest.raises(BridgeOwnershipError) as exc:
        bind_candidates(store, identity, [(req, JOB, "institutional", "")], None, {**SELECTED, "license": "other"})
    assert exc.value.code == "INVALID_REQUEST"


def test_record_without_selection_still_loads(tmp_path):
    store = _store(tmp_path)
    identity = tool_job_identity(store, JOB, "10.5555/x", "synthetic", False, False)
    req = BridgeDownloadRequest("10.5555/x", "https://fixture.example/p.pdf", "synthetic")
    bind_candidates(store, identity, [(req, JOB, "institutional", "")], None)
    assert "selected" not in acquisition_binding(store, JOB, identity)


@pytest.mark.parametrize(
    "selected",
    [{"access_method": "oa"}, {**SELECTED, "license": 3}, {**SELECTED, "license": ""}, {**SELECTED, "extra": "x"}],
)
def test_malformed_selection_is_refused(tmp_path, selected):
    store = _store(tmp_path)
    identity = tool_job_identity(store, JOB, "10.5555/x", "synthetic", False, False)
    req = BridgeDownloadRequest("10.5555/x", "https://fixture.example/p.pdf", "synthetic")
    with pytest.raises(BridgeOwnershipError):
        bind_candidates(store, identity, [(req, JOB, "institutional", "")], None, selected)


# --- P2: candidate labeling --------------------------------------------------------


def _resolution(location):
    return AccessResolution("doi", "10.1234/x", [location], location, {"title": "T"})


@pytest.mark.asyncio
async def test_oa_candidate_through_bridge_is_not_labeled_institutional(bridge_artifact):
    location = AccessLocation(
        url="https://oa.example/p.pdf", access_method="oa", resolver_name="unpaywall", license="cc-by"
    )
    bridge = MagicMock(spec_set=AsyncBridgeClient)
    bridge.configured = True
    bridge.health = AsyncMock(return_value=BridgeHealthResult(True, "http://127.0.0.1:9870", "ready", "ready"))
    bridge.download = AsyncMock(return_value=bridge_artifact())
    with (
        patch.object(acquire_module, "resolve_access", new=AsyncMock(return_value=_resolution(location))),
        patch.object(acquire_module, "BridgeClient", return_value=bridge),
    ):
        out = await acquire_paper("10.1234/x", session_name="campus", auto_ingest=False)
    assert out["status"] == "complete"
    assert out["provenance"]["access_source"] == "oa"
    assert out["provenance"]["resolver_name"] == "unpaywall"
    assert out["provenance"]["proxy_provider"] is None


def test_proxied_candidate_is_institutional():
    location = AccessLocation(
        url="https://libproxy.example/x", access_method="oa", session_kind="libproxy", resolver_name="institutional"
    )
    selected = acquire_module._selected_candidate(AcquisitionConfig(), location)
    assert selected["access_method"] == "institutional"


def test_absent_provenance_fields_are_null_not_missing():
    out = acquire_module._provenance_dict(ProvenanceMetadata(resolver_name="unpaywall"))
    assert set(out) == set(ProvenanceMetadata().to_dict())
    assert out["license"] is None and out["resolver_name"] == "unpaywall"
    json.dumps(out)


@pytest.mark.asyncio
async def test_legacy_replay_without_any_saved_access_method_is_null(tmp_path, monkeypatch):
    # A legacy job bound without ingest has no saved candidate identity at all.
    out, _ = await _replay(tmp_path, monkeypatch, None, selected=None, auto_ingest=False)
    assert out["status"] == "complete"
    assert out["provenance"]["access_source"] is None


# --- P1-7: concurrent calls for one durable job ------------------------------------


def _fresh_durable(tmp_path, monkeypatch, identifier_type="url", value="https://example.org/article"):
    """A durable job with no admitted receipt yet: every call misses the replay first."""
    import asyncio
    import hashlib

    owned = tmp_path / "owned.pdf"
    owned.write_bytes(PDF)
    done = BridgeDownloadResult(
        "complete",
        "ready",
        file_path=str(owned),
        sha256=hashlib.sha256(PDF).hexdigest(),
        size_bytes=len(PDF),
        content_type="application/pdf",
    )
    release = asyncio.Event()
    started = asyncio.Event()
    admitted = []

    async def acquire(job, request):
        started.set()
        await release.wait()
        admitted.append(job)
        return done

    async def resume_tool(identity, auto_ingest):
        # After an admitted receipt, a later call replays it.
        if admitted:
            return done, "institutional", _meta(identifier_type, value), SELECTED
        return None

    owner = SimpleNamespace(store=MagicMock(), resume_tool=resume_tool, acquire=acquire)
    location = AccessLocation(url=value, access_method="oa", resolver_name="unpaywall", license="cc-by")
    resolution = AccessResolution(identifier_type, value, [location], location, {"title": "T"})
    bridge = MagicMock(spec_set=AsyncBridgeClient)
    bridge.configured = True
    ingest = MagicMock(return_value=IngestResult(item_key="ITEM0001", attachment_status="stored"))
    monkeypatch.setattr(acquire_module, "BridgeClient", lambda: bridge)
    monkeypatch.setattr(acquire_module, "ingest_paper", ingest)
    monkeypatch.setattr(acquire_module, "_get_write_client", lambda ctx: (MagicMock(), MagicMock()))
    monkeypatch.setattr(acquire_module, "resolve_access", AsyncMock(return_value=resolution))
    monkeypatch.setattr(
        verified_bridge.VerifiedBridgeAcquisition, "from_environment", classmethod(lambda cls, b: owner)
    )
    monkeypatch.setattr(bridge_requests, "tool_job_identity", lambda *args: {"job_id": JOB})
    monkeypatch.setattr(bridge_requests, "bind_candidates", MagicMock())
    return ingest, release, started


def _call(value="https://example.org/article"):
    return acquire_paper(value, session_name="campus", auto_ingest=True, bridge_job_id=JOB)


@pytest.mark.asyncio
async def test_concurrent_calls_for_one_job_ingest_at_most_once(tmp_path, monkeypatch):
    """Reviewer repro: two same-job calls both miss resume_tool() before a receipt is admitted."""
    import asyncio

    ingest, release, started = _fresh_durable(tmp_path, monkeypatch)
    first = asyncio.create_task(_call())
    await started.wait()
    try:
        second = await asyncio.wait_for(_call(), 5)
    finally:
        release.set()
    assert (second["status"], second["error_code"]) == ("failed", "BRIDGE_JOB_BUSY")
    assert (await first)["status"] == "complete"
    assert ingest.call_count == 1

    # A later retry replays the admitted receipt; URL-only replay still refuses to ingest.
    third = await _call()
    assert third["zotero_ingest"]["error"]["code"] == "INGEST_REPLAY_UNRECONCILED"
    assert ingest.call_count == 1


@pytest.mark.asyncio
async def test_job_lock_is_released_after_the_call(tmp_path, monkeypatch):
    ingest, release, _ = _fresh_durable(tmp_path, monkeypatch, "doi", "10.1234/x")
    release.set()
    assert (await _call("10.1234/x"))["status"] == "complete"
    assert (await _call("10.1234/x"))["status"] == "complete"  # replay, not BRIDGE_JOB_BUSY


@pytest.mark.asyncio
async def test_job_lock_is_held_across_processes(tmp_path, monkeypatch):
    import asyncio
    import subprocess
    import sys
    import textwrap

    _fresh_durable(tmp_path, monkeypatch)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import sys, time
                from zotero_mcp.acquisition.ingest import exclusive_lock
                with exclusive_lock(["durable-bridge-job", {JOB!r}]):
                    print("held", flush=True)
                    time.sleep(30)
                """
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        out = await asyncio.wait_for(_call(), 5)
        assert out["error_code"] == "BRIDGE_JOB_BUSY"
    finally:
        holder.kill()
        holder.wait()
