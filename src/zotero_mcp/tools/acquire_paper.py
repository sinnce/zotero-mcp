from __future__ import annotations

import asyncio
import contextlib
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
    ARTIFACT_HASH_MISMATCH,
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
from zotero_mcp.acquisition.ingest import LockBusy, exclusive_lock, ingest_paper
from zotero_mcp.acquisition.pdf_validation import (
    INVALID_PDF,
    PDF_VALIDATION_LIMIT,
    PDF_VALIDATOR_UNAVAILABLE,
    PdfValidationError,
    verify_pdf,
)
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
# Another call holds the durable job; nothing was done by this call.
BRIDGE_JOB_BUSY = "BRIDGE_JOB_BUSY"

# Resolver identity for a bridge download that succeeded via the direct
# doi.org browser route (not the resolved institutional candidate).
BRIDGE_DIRECT_BROWSER_RESOLVER = "doi_direct_browser"

# Stable, bounded provenance failure codes.
PROVENANCE_IDENTITY_MISSING = "PROVENANCE_IDENTITY_MISSING"
ARTIFACT_FILE_MISSING = "ARTIFACT_FILE_MISSING"
ARTIFACT_READ_ERROR = "ARTIFACT_READ_ERROR"
ARTIFACT_SIZE_MISSING = "ARTIFACT_SIZE_MISSING"
ARTIFACT_SIZE_MISMATCH = "ARTIFACT_SIZE_MISMATCH"
PROVENANCE_FAILURE_CODES = frozenset(
    {
        PROVENANCE_IDENTITY_MISSING,
        ARTIFACT_FILE_MISSING,
        ARTIFACT_READ_ERROR,
        ARTIFACT_SIZE_MISSING,
        ARTIFACT_SIZE_MISMATCH,
        INVALID_PDF,
        PDF_VALIDATOR_UNAVAILABLE,
        PDF_VALIDATION_LIMIT,
    }
)


class _ProvenanceFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _bind_artifact(file_path, expected_size=None, *, require_size: bool = False) -> tuple[str, int]:
    """Hash and validate the real PDF on disk and return ``(sha256_hex, byte_count)``.

    Raises ``_ProvenanceFailure`` if the file is missing/unreadable, if a
    required size is missing, if the on-disk size differs from the size
    reported by the downloader, or if the bytes are not a structurally valid
    PDF (truncated, damaged, encrypted, no pages, or no parser available).
    """
    if not file_path:
        raise _ProvenanceFailure(ARTIFACT_FILE_MISSING, "Downloader returned no file path")
    path = Path(file_path)
    if not path.is_file():
        raise _ProvenanceFailure(ARTIFACT_FILE_MISSING, "Downloaded artifact file does not exist")
    if require_size and (
        expected_size is None or isinstance(expected_size, bool) or not isinstance(expected_size, int)
    ):
        raise _ProvenanceFailure(ARTIFACT_SIZE_MISSING, "Downloader did not report an integer artifact size")
    try:
        # One read: the hashed bytes and the validated bytes are the same buffer.
        body = path.read_bytes()
    except OSError as exc:
        raise _ProvenanceFailure(ARTIFACT_READ_ERROR, f"Cannot read downloaded artifact: {exc.__class__.__name__}")
    byte_count = len(body)
    if expected_size is not None and byte_count != expected_size:
        raise _ProvenanceFailure(
            ARTIFACT_SIZE_MISMATCH,
            f"Artifact size on disk ({byte_count}) differs from reported size ({expected_size})",
        )
    try:
        # The verdict is bound to this buffer's digest; bytes already validated in
        # this acquisition (same digest) are not parsed a second time.
        verdict = verify_pdf(body)
    except PdfValidationError as exc:
        raise _ProvenanceFailure(exc.code, exc.message) from None
    return verdict.sha256, verdict.byte_count


def _bind_receipt(file_path, result) -> tuple[str, int]:
    """Bind the file and require it to equal the bridge's declared sha256 and size."""
    sha256, byte_count = _bind_artifact(file_path, getattr(result, "size_bytes", None))
    declared = getattr(result, "sha256", None)
    if declared is not None and declared != sha256:
        raise _ProvenanceFailure(ARTIFACT_HASH_MISMATCH, "Artifact bytes differ from the bridge receipt")
    return sha256, byte_count


def _provenance_dict(provenance: ProvenanceMetadata) -> dict:
    # Every field is reported; ``None`` (JSON null) means "not established".
    return provenance.to_dict()


def _proxy_provider(config, location) -> str | None:
    if location is None:
        return None
    if location.session_kind:
        return location.session_kind
    return "libproxy" if _is_explicit_libproxy_url(config, location) else None


def _selected_candidate(config, location) -> dict:
    """The chosen candidate's own identity, persisted with a durable job for replay.

    A candidate reached through an institutional proxy or session is
    ``institutional``; any other candidate keeps its own access method (an OA
    copy fetched through the bridge stays ``oa``).
    """
    access = "institutional" if _proxy_provider(config, location) else getattr(location, "access_method", None)
    return {
        "access_method": access or None,
        "resolver_name": getattr(location, "resolver_name", None) or None,
        "license": getattr(location, "license", None) or None,
    }


def _bridge_provenance(
    config,
    location,
    session_name: str,
    role: str,
    fallback_reason: str | None,
    selected: dict | None = None,
    *,
    default_access: str | None = "institutional",
):
    """Provenance for a bridge download, taken only from the candidate that produced the file.

    The primary candidate keeps its own access method (an OA candidate fetched
    through the bridge is still ``oa``), resolver and license. A durable replay
    passes the ``selected`` record persisted with the job.
    """
    if role == "direct":
        # Direct browser route: do not borrow the institutional candidate's resolver/license.
        return ProvenanceMetadata(
            access_source="direct",
            resolver_name=BRIDGE_DIRECT_BROWSER_RESOLVER,
            bridge_session=session_name,
        )
    if selected is None:
        selected = _selected_candidate(config, location) if location is not None else {}
    proxy_provider = _proxy_provider(config, location)
    return ProvenanceMetadata(
        access_source=selected.get("access_method") or default_access,
        resolver_name=selected.get("resolver_name"),
        proxy_provider=proxy_provider,
        fallback_reason=fallback_reason,
        license=selected.get("license"),
        bridge_session=session_name,
    )


def _run_auto_ingest(ctx, resolution, file_path, identifier, provenance: ProvenanceMetadata):
    meta = resolution.metadata or {}
    title = meta.get("title")
    if not title:
        logger.warning("auto_ingest: skipping — no title in metadata for %s", identifier)
        return None

    doi = resolution.identifier_value if resolution.identifier_type == "doi" else None

    try:
        read_zot, write_zot = _get_write_client(ctx)
    except Exception as exc:
        logger.warning("auto_ingest: skipping — cannot get write client: %s", exc)
        return PipelineError(
            step="ingest",
            code="ZOTERO_WRITE_UNAVAILABLE",
            message="Could not obtain a Zotero write client.",
            recoverable=True,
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
        provenance=provenance,
        # Every acquisition path validated the file as a PDF before ingest.
        artifact_type="pdf",
    )

    if isinstance(result, PipelineError):
        logger.warning("auto_ingest: ingest failed [%s]: %s", result.code, result.message)
    return result


INGEST_METADATA_MISSING = "INGEST_METADATA_MISSING"
# A replayed durable job without a DOI or arXiv id cannot find the item an
# earlier attempt may have created, so it never creates another one.
INGEST_REPLAY_UNRECONCILED = "INGEST_REPLAY_UNRECONCILED"


def _report_auto_ingest(out: dict, result: IngestResult | PipelineError | None) -> None:
    """Report Zotero persistence separately from the download.

    The download outcome stays in ``download_status``. The overall ``status``
    is ``complete`` only when the requested ingest stored and verified the
    attachment; any other ingest outcome makes it ``partial``.
    """
    if result is None:
        # Ingest was requested but could not start (no title in the metadata).
        out["zotero_ingest"] = {
            "status": "skipped",
            "error": PipelineError(
                step="ingest",
                code=INGEST_METADATA_MISSING,
                message="Resolved metadata has no title; nothing was written to Zotero.",
                recoverable=False,
            ).to_dict(),
        }
    elif isinstance(result, PipelineError):
        out["zotero_ingest"] = {"status": "failed", "error": result.to_dict()}
    else:
        out["zotero_item_key"] = result.item_key
        stored = result.attachment_status == "stored" and not result.attachment_error
        out["zotero_ingest"] = {
            **result.to_dict(),
            "status": "complete" if stored else "partial",
        }
    if out["zotero_ingest"]["status"] != "complete":
        out["status"] = "partial"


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
    ctx, resolution, identifier: str, result, provenance: ProvenanceMetadata, message: str, auto_ingest: bool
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
        try:
            # Bind the exact verified copy that is returned and ingested.
            provenance.sha256, provenance.byte_count = await asyncio.to_thread(_bind_receipt, snapshot_path, result)
        except _ProvenanceFailure as exc:
            shutil.rmtree(artifact_dir, ignore_errors=True)
            return _bridge_failure(exc.code, exc.message)
        out = _build_bridge_output(provenance, message, file_path=str(snapshot_path))
        if auto_ingest:
            _report_auto_ingest(out, _run_auto_ingest(ctx, resolution, snapshot_path, identifier, provenance))
        return out
    except BaseException:
        # No result reaches the caller, so nobody else owns the copy.
        shutil.rmtree(artifact_dir, ignore_errors=True)
        raise


def _build_bridge_output(provenance: ProvenanceMetadata, message: str, file_path: str) -> dict:
    return {
        "status": "complete",
        "download_status": "complete",
        "file_path": file_path,
        "provenance": _provenance_dict(provenance),
        "message": message,
    }


def _institutional_library(ctx, write: bool):
    """``(read, target)`` clients for a verified institutional job.

    The target is the library a verified PDF is written to. Without a writer
    (local-only mode) an acquisition-only job checks the local library instead;
    an ingest job needs the writer.
    """
    try:
        return _get_write_client(ctx)
    except ValueError:
        if write:
            raise
        from zotero_mcp import client as zotero_client

        read = zotero_client.get_zotero_client()
        return read, read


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

        ingest = config.auto_ingest if auto_ingest is None else auto_ingest is True
        return await acquire_verified_institutional(
            identifier,
            session_name,
            bridge_job_id,
            ingest,
            config,
            BridgeClient(),
            zotero=lambda: _institutional_library(ctx, ingest),
        )
    if bridge_job_id is None:
        return await _acquire_paper(ctx, config, identifier, session_name, auto_ingest, None)
    # One call at a time per durable job, from the replay check through ingest:
    # concurrent calls must not both miss the replay and both ingest.
    held = contextlib.ExitStack()
    try:
        held.enter_context(exclusive_lock(["durable-bridge-job", str(bridge_job_id)]))
    except LockBusy:
        return _bridge_failure(BRIDGE_JOB_BUSY, "Another call is running this durable job; retry after it finishes")
    except OSError:
        return _bridge_failure("CAPABILITY_UNAVAILABLE", "The durable job lock could not be acquired")
    with held:
        return await _acquire_paper(ctx, config, identifier, session_name, auto_ingest, bridge_job_id)


async def _acquire_paper(ctx, config, identifier, session_name, auto_ingest, bridge_job_id) -> dict:
    effective_auto_ingest = config.auto_ingest if auto_ingest is None else auto_ingest
    bridge = None
    owner = None
    identity = None
    if bridge_job_id is not None:
        # SSH transfer serves only the enrolled verified-institutional path (no
        # operator host gate, DOI preflight or identity check here): refuse before
        # any bridge, owner-store or SSH work, whatever bridge variables are set.
        # Read directly: the transfer modules need fcntl. Another unknown mode is
        # refused by VerifiedBridgeAcquisition.from_environment below.
        if os.environ.get("ZOTERO_BRIDGE_TRANSFER_MODE") == "ssh":
            return _bridge_failure(
                "SSH_ROUTE_INSTITUTIONAL_ONLY", "SSH transfer serves only verified institutional jobs"
            )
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
            result, role, metadata, selected = replay
            if result.status != "complete":
                return _bridge_download_failure(result)
            resolution = _ingest_resolution(metadata) if effective_auto_ingest else None
            message = _bridge_message(role, session_name)
            if selected is None:
                # Jobs bound before "selected" was persisted: the saved ingest metadata
                # still records the candidate's access method; resolver and license are unknown.
                selected = {"access_method": (metadata or {}).get("access_method")}
            provenance = _bridge_provenance(config, None, session_name, role, None, selected, default_access=None)
            if resolution is not None and resolution.identifier_type not in ("doi", "arxiv"):
                out = await _owned_bridge_output(ctx, None, identifier, result, provenance, message, False)
                if out["status"] == "complete":
                    out["zotero_ingest"] = {
                        "status": "skipped",
                        "error": PipelineError(
                            step="ingest",
                            code=INGEST_REPLAY_UNRECONCILED,
                            message="Replayed job has no DOI or arXiv id to find an earlier Zotero item; "
                            "nothing was written. Ingest the returned file once, explicitly.",
                            recoverable=False,
                        ).to_dict(),
                    }
                    out["status"] = "partial"
                return out
            return await _owned_bridge_output(
                ctx, resolution, identifier, result, provenance, message, effective_auto_ingest
            )

    resolution = await resolve_access(identifier, config)
    if not resolution or not resolution.best_location:
        from zotero_mcp.acquisition.url_redaction import redact_identifier

        return {"status": "failed", "message": f"Could not resolve: {redact_identifier(identifier)}"}
    location = resolution.best_location
    # Provenance must come from THIS acquisition's actually selected location.
    if not getattr(location, "resolver_name", None) or not getattr(location, "url", None):
        return _bridge_failure(PROVENANCE_IDENTITY_MISSING, "Selected access location has no resolver identity")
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
        return {
            "status": "failed",
            "error_code": download_result.code,
            "message": f"[{download_result.code}] {download_result.message}",
        }

    try:
        sha256, byte_count = await asyncio.to_thread(
            _bind_artifact,
            getattr(download_result, "file_path", None),
            getattr(download_result, "size_bytes", None),
            require_size=True,
        )
    except _ProvenanceFailure as exc:
        return _bridge_failure(exc.code, exc.message)

    dl_prov = getattr(download_result, "provenance", None)
    prov = ProvenanceMetadata(
        access_source=location.access_method or "url",
        resolver_name=location.resolver_name,
        artifact_type=getattr(dl_prov, "artifact_type", None),
        license=location.license,
        sha256=sha256,
        byte_count=byte_count,
    )

    out = {
        "status": "complete",
        "download_status": "complete",
        "file_path": str(download_result.file_path),
        "provenance": _provenance_dict(prov),
        "message": "Downloaded via HTTP",
    }

    if effective_auto_ingest:
        _report_auto_ingest(out, _run_auto_ingest(ctx, resolution, download_result.file_path, identifier, prov))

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
                _selected_candidate(config, location),
            )
        except BridgeOwnershipError as exc:
            return _bridge_failure(exc.code, "Durable bridge job verification failed")

    fallback_reason = None
    for request, candidate_job, access_source, message in candidates:
        result = await owner.acquire(candidate_job, request) if owner is not None else await bridge.download(request)
        if result.status == "complete" and result.file_path:
            provenance = _bridge_provenance(config, location, session_name, access_source, fallback_reason)
            if owner is not None:
                return await _owned_bridge_output(ctx, resolution, identifier, result, provenance, message, auto_ingest)
            return await _complete_bridge_download(
                ctx, resolution, identifier, result, provenance, message, auto_ingest
            )
        if access_source != "direct" or not _is_explicit_paywall(result):
            return _bridge_download_failure(result)
        fallback_reason = result.error_code or result.status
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


async def _owned_bridge_output(ctx, resolution, identifier, result, provenance, message, auto_ingest):
    # The owner reopens and hashes the final file and the producer verifies it again before accepted ACK.
    # The digest must equal the durable receipt; ingest then refuses any other bytes.
    try:
        provenance.sha256, provenance.byte_count = await asyncio.to_thread(_bind_receipt, result.file_path, result)
    except _ProvenanceFailure as exc:
        return _bridge_failure(exc.code, exc.message)
    out = _build_bridge_output(provenance, message, result.file_path)
    if auto_ingest:
        _report_auto_ingest(out, _run_auto_ingest(ctx, resolution, result.file_path, identifier, provenance))
    return out


def _bridge_download_failure(result) -> dict:
    if result.error_code in _BRIDGE_AUTH_FAILURE_CODES:
        return _bridge_auth_failure(result.error_code)
    return _bridge_failure(result.error_code or BRIDGE_RESPONSE_INVALID, "Bridge download failed")
