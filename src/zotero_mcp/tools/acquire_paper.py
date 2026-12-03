from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from fastmcp import Context

from zotero_mcp._app import mcp
from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient as BridgeClient
from zotero_mcp.acquisition.bridge_client import (
    ARTIFACT_SNAPSHOT_FAILED,
    BRIDGE_AUTH_INVALID,
    BRIDGE_HEALTH_INVALID,
    BRIDGE_NOT_CONFIGURED,
    BRIDGE_RESPONSE_INVALID,
    BridgeDownloadRequest,
    snapshot_bridge_artifact,
)
from zotero_mcp.acquisition.config import load_acquisition_config
from zotero_mcp.acquisition.download import ArtifactDownloader
from zotero_mcp.acquisition.ingest import ingest_paper
from zotero_mcp.acquisition.resolver import resolve_access
from zotero_mcp.acquisition.types import (
    AccessLocation,
    AccessResolution,
    IngestResult,
    PipelineError,
    ProvenanceMetadata,
)
from zotero_mcp.tools._helpers import _get_write_client

if TYPE_CHECKING:
    from zotero_mcp.acquisition.verified_bridge import VerifiedBridgeAcquisition

logger = logging.getLogger(__name__)

_EXPLICIT_PAYWALL_CODES = {"AUTH_REQUIRED", "HTML_LANDING", "ACCESS_DENIED", "DOMAIN_BLOCKED"}
# UNAUTHORIZED means the bridge rejected our bearer token and
# BRIDGE_AUTH_INVALID means a configured bridge has no usable token.
_BRIDGE_AUTH_FAILURE_CODES = {"UNAUTHORIZED", BRIDGE_AUTH_INVALID}
# A configured bridge needs a browser session to act for the caller.
BRIDGE_SESSION_REQUIRED = "BRIDGE_SESSION_REQUIRED"


def _run_auto_ingest(ctx, resolution, file_path, identifier):
    meta = resolution.metadata or {}
    title = meta.get("title")
    if not title:
        logger.warning("auto_ingest: skipping — no title in metadata for %s", identifier)
        return None

    prov = ProvenanceMetadata(
        access_source=resolution.best_location.access_method if resolution.best_location else None,
    )

    doi = resolution.identifier_value if resolution.identifier_type == "doi" else None

    try:
        read_zot, write_zot = _get_write_client(ctx)
    except Exception as exc:
        logger.warning("auto_ingest: skipping — cannot get write client: %s", exc)
        return PipelineError(
            step="ingest", code="ZOTERO_WRITE_UNAVAILABLE",
            message="Could not obtain a Zotero write client.", recoverable=True,
        )

    result = ingest_paper(
        write_zot=write_zot,
        read_zot=read_zot,
        title=title,
        doi=doi,
        arxiv_id=resolution.identifier_value if resolution.identifier_type == "arxiv" else None,
        authors=meta.get("authors"),
        journal=meta.get("journal"),
        year=meta.get("year"),
        abstract=meta.get("abstract"),
        file_path=Path(file_path) if file_path else None,
        provenance=prov,
    )

    if isinstance(result, PipelineError):
        logger.warning("auto_ingest: ingest failed [%s]: %s", result.code, result.message)
    return result


def _report_auto_ingest(out: dict, result: IngestResult | PipelineError | None) -> None:
    if result is None:
        return
    if isinstance(result, PipelineError):
        out["zotero_ingest"] = {"status": "failed", "error": result.to_dict()}
        return
    out["zotero_item_key"] = result.item_key
    out["zotero_ingest"] = {
        **result.to_dict(),
        "status": "partial" if result.attachment_error else "complete",
    }


def _bridge_doi(identifier: str, resolution) -> str:
    return resolution.identifier_value if resolution.identifier_type == "doi" else identifier


def _is_explicit_paywall(result) -> bool:
    return result.status == "auth_required" or result.error_code in _EXPLICIT_PAYWALL_CODES


def _should_try_direct_before_libproxy(config, resolution, location, session_name: str | None) -> bool:
    inst = config.institutional_access
    return (
        bool(session_name)
        and resolution.identifier_type == "doi"
        and location.requires_session
        and location.session_kind == "libproxy"
        and inst.enabled
        and inst.provider == "libproxy"
        and _is_explicit_libproxy_url(config, location)
    )


def _is_explicit_libproxy_url(config, location) -> bool:
    inst = config.institutional_access
    if not inst.enabled or inst.provider != "libproxy" or not inst.libproxy_base_url:
        return False
    try:
        candidate = urlparse(location.url)
        libproxy = urlparse(inst.libproxy_base_url)
    except Exception:
        return False
    return bool(candidate.netloc and candidate.netloc == libproxy.netloc)


def _bridge_artifact_failure(error_code: str) -> dict:
    logger.warning("bridge artifact rejected [%s]", error_code)
    return {
        "status": "failed",
        "error_code": error_code,
        "message": f"[{error_code}] Bridge artifact failed integrity verification",
    }


_BRIDGE_AUTH_FAILURE_MESSAGES = {
    "UNAUTHORIZED": "Bridge rejected the configured authentication",
    BRIDGE_AUTH_INVALID: "Bridge is configured but its authentication is missing or malformed",
}


def _bridge_auth_failure(error_code: str) -> dict:
    return {
        "status": "failed",
        "error_code": error_code,
        "message": f"[{error_code}] {_BRIDGE_AUTH_FAILURE_MESSAGES[error_code]}",
    }


def _bridge_failure(error_code: str, message: str) -> dict:
    return {"status": "failed", "error_code": error_code, "message": f"[{error_code}] {message}"}


async def _complete_bridge_download(
    ctx, resolution, identifier: str, result, session_name: str, access_source: str, message: str, auto_ingest: bool
) -> dict:
    # Fail closed before reporting or ingesting a bridge artifact whose staged
    # bytes do not match the bridge-declared sha256 and size_bytes. The staged
    # path stays owned by the bridge, which may replace or expire it after
    # verification, so both ingest and the caller use one private verified
    # copy that the caller owns and that outlives this call.
    artifact_dir = tempfile.mkdtemp(prefix="zotero-mcp-bridge-artifact-")
    try:
        error_code, snapshot_path = await asyncio.to_thread(snapshot_bridge_artifact, result, artifact_dir)
        if error_code is not None or snapshot_path is None:
            shutil.rmtree(artifact_dir, ignore_errors=True)
            return _bridge_artifact_failure(error_code or ARTIFACT_SNAPSHOT_FAILED)
        out = _build_bridge_output(session_name, access_source, message, file_path=str(snapshot_path))
        if auto_ingest:
            _report_auto_ingest(out, _run_auto_ingest(ctx, resolution, snapshot_path, identifier))
        return out
    except BaseException:
        # No result reaches the caller, so nobody else owns the copy.
        shutil.rmtree(artifact_dir, ignore_errors=True)
        raise


def _build_bridge_output(session_name: str, access_source: str, message: str, file_path: str) -> dict:
    return {
        "status": "complete",
        "file_path": file_path,
        "provenance": {
            "bridge_session": session_name,
            "access_source": access_source,
        },
        "message": message,
    }


@mcp.tool()
async def acquire_paper(
    identifier: str,
    session_name: str | None = None,
    auto_ingest: bool | None = None,
    ctx: Context | None = None,
    bridge_job_id: str | None = None,
    verified_institutional: bool = False,
) -> dict:
    """Acquire a paper. A durable bridge job uses the same lowercase UUID across retries."""
    config = load_acquisition_config()
    if verified_institutional:
        if os.name != "posix":
            return _bridge_failure("CAPABILITY_UNAVAILABLE", "Verified transfer requires POSIX")
        from zotero_mcp.acquisition.verified_institutional import acquire_verified_institutional

        return await acquire_verified_institutional(
            identifier, session_name, bridge_job_id, auto_ingest is True, config, BridgeClient()
        )
    effective_auto_ingest = config.auto_ingest if auto_ingest is None else auto_ingest
    bridge = None
    owner = None
    identity = None
    if bridge_job_id is not None:
        bridge = BridgeClient()
        if not bridge.configured:
            return _bridge_failure(BRIDGE_NOT_CONFIGURED, "Durable jobs require a configured bridge")
        if not session_name:
            return _bridge_failure(BRIDGE_SESSION_REQUIRED, "A durable job requires a bridge session")
        if os.name != "posix" or not all(hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")):
            return _bridge_failure("CAPABILITY_UNAVAILABLE", "Local durable bridge transfer is unavailable")
        try:
            from zotero_mcp.acquisition.bridge_requests import tool_job_identity
        except ModuleNotFoundError as exc:
            if exc.name != "fcntl":
                raise
            return _bridge_failure("CAPABILITY_UNAVAILABLE", "Local durable bridge transfer is unavailable")
        from zotero_mcp.acquisition.bridge_ownership import BridgeOwnershipError
        from zotero_mcp.acquisition.verified_bridge import VerifiedBridgeAcquisition

        try:
            owner = VerifiedBridgeAcquisition.from_environment(bridge)
            identity = tool_job_identity(
                owner.store, bridge_job_id, identifier, session_name, auto_ingest, effective_auto_ingest
            )
            replay = await owner.resume_tool(identity, effective_auto_ingest)
        except BridgeOwnershipError as exc:
            return _bridge_failure(exc.code, "Durable bridge job verification failed")
        if replay is not None:
            result, role, metadata = replay
            if result.status != "complete":
                return _bridge_download_failure(result)
            resolution = _ingest_resolution(metadata) if effective_auto_ingest else None
            message = _bridge_message(role, session_name)
            return _owned_bridge_output(
                ctx, resolution, identifier, result, session_name, role, message, effective_auto_ingest
            )

    resolution = await resolve_access(identifier, config)
    if not resolution or not resolution.best_location:
        return {"status": "failed", "message": f"Could not resolve: {identifier}"}
    location = resolution.best_location
    if owner is not None:
        return await _acquire_via_bridge(
            ctx,
            bridge,
            config,
            resolution,
            location,
            identifier,
            session_name,
            effective_auto_ingest,
            owner=owner,
            job_id=bridge_job_id,
            identity=identity,
        )
    bridge = BridgeClient()
    if bridge.configured:
        # A configured bridge is the only acquisition channel: every failure
        # below is terminal, and the direct HTTP downloader is never used.
        return await _acquire_via_bridge(
            ctx, bridge, config, resolution, location, identifier, session_name, effective_auto_ingest
        )

    downloader = ArtifactDownloader(config)
    dest_dir = Path(tempfile.mkdtemp(prefix="zotero-mcp-acquire-"))
    download_result = await downloader.download(location.url, dest_dir=dest_dir)

    if isinstance(download_result, PipelineError):
        return {"status": "failed", "message": f"[{download_result.code}] {download_result.message}"}

    out = {
        "status": "complete",
        "file_path": str(download_result.file_path),
        "provenance": {"access_source": location.access_method or "url"},
        "message": "Downloaded via HTTP",
    }

    if effective_auto_ingest:
        _report_auto_ingest(out, _run_auto_ingest(ctx, resolution, download_result.file_path, identifier))

    return out


async def _acquire_via_bridge(
    ctx,
    bridge,
    config,
    resolution,
    location,
    identifier: str,
    session_name: str | None,
    auto_ingest: bool,
    *,
    owner: VerifiedBridgeAcquisition | None = None,
    job_id: str | None = None,
    identity: dict | None = None,
) -> dict:
    if not session_name:
        return _bridge_failure(BRIDGE_SESSION_REQUIRED, "Bridge is configured; a session_name is required")
    if owner is None:
        health = await bridge.health()
        if health.error_code in _BRIDGE_AUTH_FAILURE_CODES:
            return _bridge_auth_failure(health.error_code)
        if not health.available:
            return _bridge_failure(health.error_code or BRIDGE_HEALTH_INVALID, "Bridge is not available")

    bridge_identifier = _bridge_doi(identifier, resolution)
    primary = BridgeDownloadRequest(doi=bridge_identifier, candidate_url=location.url, session_name=session_name)
    direct_first = _should_try_direct_before_libproxy(config, resolution, location, session_name)
    candidates = []
    if direct_first:
        direct = BridgeDownloadRequest(
            doi=bridge_identifier,
            candidate_url=f"https://doi.org/{resolution.identifier_value}",
            session_name=session_name,
        )
        direct_job = str(uuid.uuid5(uuid.UUID(job_id), "direct-publisher")) if job_id is not None else None
        candidates.append((direct, direct_job, "direct", _bridge_message("direct", session_name)))
    candidates.append((primary, job_id, "institutional", _bridge_message("institutional", session_name)))

    if owner is not None:
        from zotero_mcp.acquisition.bridge_ownership import BridgeOwnershipError
        from zotero_mcp.acquisition.bridge_requests import bind_candidates

        try:
            await asyncio.to_thread(
                bind_candidates,
                owner.store,
                identity,
                candidates,
                _ingest_metadata(resolution) if auto_ingest else None,
            )
        except BridgeOwnershipError as exc:
            return _bridge_failure(exc.code, "Durable bridge job verification failed")

    for request, candidate_job, access_source, message in candidates:
        result = await owner.acquire(candidate_job, request) if owner is not None else await bridge.download(request)
        if result.status == "complete" and result.file_path:
            if owner is not None:
                return _owned_bridge_output(
                    ctx, resolution, identifier, result, session_name, access_source, message, auto_ingest
                )
            return await _complete_bridge_download(
                ctx, resolution, identifier, result, session_name, access_source, message, auto_ingest
            )
        if access_source != "direct" or not _is_explicit_paywall(result):
            return _bridge_download_failure(result)
    raise AssertionError("Expected a terminal bridge candidate")


def _bridge_message(role: str, session: str) -> str:
    return "Downloaded via direct browser access" if role == "direct" else f"Downloaded via bridge session '{session}'"


def _ingest_metadata(resolution) -> dict:
    metadata = resolution.metadata or {}
    return {
        "identifier_type": resolution.identifier_type,
        "identifier_value": resolution.identifier_value,
        "access_method": resolution.best_location.access_method,
        "metadata": {
            key: metadata[key] for key in ("title", "authors", "journal", "year", "abstract") if key in metadata
        },
    }


def _ingest_resolution(saved: dict) -> AccessResolution:
    return AccessResolution(
        identifier_type=saved["identifier_type"],
        identifier_value=saved["identifier_value"],
        metadata=saved["metadata"],
        best_location=AccessLocation(url="", access_method=saved["access_method"]),
    )


def _owned_bridge_output(ctx, resolution, identifier, result, session_name, access_source, message, auto_ingest):
    # The owner reopens and hashes the final file and the producer verifies it again before accepted ACK.
    out = _build_bridge_output(session_name, access_source, message, result.file_path)
    if auto_ingest:
        _report_auto_ingest(out, _run_auto_ingest(ctx, resolution, result.file_path, identifier))
    return out


def _bridge_download_failure(result) -> dict:
    if result.error_code in _BRIDGE_AUTH_FAILURE_CODES:
        return _bridge_auth_failure(result.error_code)
    return _bridge_failure(result.error_code or BRIDGE_RESPONSE_INVALID, "Bridge download failed")
