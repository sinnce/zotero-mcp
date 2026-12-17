"""One operator-enrolled DOI through an institutional route and a v2 owner store.

Profile v1 names an EZproxy route; profile v2 names ``publisher_direct``, where the
publisher itself shows the institution's entitlement on an operator-listed host.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import bridge_policy
from .bridge_client import BridgeDownloadRequest, BridgeDownloadResult
from .bridge_ownership import MAX_PDF, BridgeOwnershipError, _child, _open, _private, _root
from .bridge_requests import _encode, _record, _unique_keys, bind_candidates, tool_job_identity
from .institutional import build_ezproxy_url
from .institutional_identity import (
    ArticleIdentityError,
    require_identity_capability,
    validate_subject_citation,
    verify_article,
)
from .institutional_library import LibraryVerificationError
from .pdf_validation import PDF_VALIDATION_LIMIT, PdfValidationError, verify_pdf
from .remote_ownership import dispatch_record_name
from .verified_bridge import VerifiedBridgeAcquisition, transfer_mode
from .worker_lease import to_thread, worker_lease


def _require(condition, code):
    if not condition:
        raise BridgeOwnershipError(code)


_COMMON = {
    "version",
    "doi",
    "title",
    "session_name",
    "job_id",
    "rights_reference",
    "expires_at",
    "transfer_policy_sha256",
}
_V1 = _COMMON | {"publisher_pdf_url", "proxy_suffix"}
_V2 = _COMMON | {"route", "entitlement_basis", "landing_url", "expected_final_url", "allowed_hosts"}
_OPTIONAL = {"library", "subject_citation"}
DIRECT_HOSTS_ENV = "ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS"
_MAX_DIRECT_ENROLLMENT = timedelta(days=7)


def _https_path_url(value, hosts):
    """An https URL of an allowed host in its stripped form: origin and pathname only."""
    if not isinstance(value, str) or "?" in value or "#" in value or not bridge_policy.is_printable_ascii(value):
        return False
    url = urlsplit(value)
    return (
        url.scheme == "https"
        and url.netloc == url.hostname
        and url.hostname in hosts
        and url.path.startswith("/")
        and len(url.path) > 1
        and not url.query
        and not url.fragment
        and not url.username
        and value == "https://" + url.hostname + url.path
        and bridge_policy.is_valid_final_url(value)
    )


def _direct_route(spec, config):
    """Profile v2: the publisher shows the institution's entitlement on its own host.

    Two parties must agree on every host: the enrolled profile and the operator
    list in ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS. Any mismatch stops before
    any bridge, SSH or publisher call.
    """
    hosts = spec["allowed_hosts"]
    operator = {h.strip() for h in os.environ.get(DIRECT_HOSTS_ENV, "").split(",") if h.strip()}
    _require(
        spec["route"] == "publisher_direct" and spec["entitlement_basis"] == "publisher_displayed_institution",
        "INVALID_REQUEST",
    )
    _require(
        isinstance(hosts, list)
        and 1 <= len(hosts) <= 4
        and len(set(hosts)) == len(hosts)
        and all(isinstance(h, str) and bridge_policy.is_valid_domain(h) and h == h.lower() for h in hosts),
        "INVALID_REQUEST",
    )
    expiry = datetime.strptime(spec["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    _require(expiry <= datetime.now(timezone.utc) + _MAX_DIRECT_ENROLLMENT, "INVALID_REQUEST")
    _require(
        config.institutional_access.enabled
        and all(h in operator for h in hosts)
        and _https_path_url(spec["landing_url"], hosts)
        and _https_path_url(spec["expected_final_url"], hosts)
        and not bridge_policy.destination_error(spec["doi"], spec["landing_url"], hosts),
        "INSTITUTIONAL_ROUTE_UNVERIFIED",
    )
    return spec["landing_url"], list(hosts)


def _load_scope(identifier, session, job_id, config):
    filename = os.environ.get("ZOTERO_VERIFIED_INSTITUTIONAL_PROFILE")
    _require(filename, "INSTITUTIONAL_PROFILE_REQUIRED")
    path = Path(filename)
    with _root(path.parent) as directory, _open(directory, path.name) as (fd, info):
        _require(0 < info.st_size <= 16384, "INVALID_REQUEST")
        raw = os.read(fd, info.st_size + 1)
        _require(len(raw) == info.st_size, "INVALID_REQUEST")
    spec = json.loads(raw, object_pairs_hook=_unique_keys)
    _require(
        isinstance(spec, dict) and type(spec.get("version")) is int and spec["version"] in (1, 2), "INVALID_REQUEST"
    )
    required = _V1 if spec["version"] == 1 else _V2
    _require(required <= set(spec) <= required | _OPTIONAL, "INVALID_REQUEST")
    _require(
        all(isinstance(spec[k], str) for k in required - {"version", "allowed_hosts"}),
        "INVALID_REQUEST",
    )
    if "subject_citation" in spec:
        validate_subject_citation(spec["subject_citation"])
    _require(
        isinstance(identifier, str)
        and identifier.lower() == spec["doi"]
        and re.fullmatch(r"10\.[0-9]{4,9}/[a-z0-9._();:/-]{1,200}", spec["doi"])
        and spec["title"].strip()
        and len(spec["title"]) <= 512
        and spec["title"].isprintable()
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", spec["rights_reference"])
        and re.fullmatch(r"[0-9a-f]{64}", spec["transfer_policy_sha256"])
        and session
        and session == spec["session_name"]
        and job_id == spec["job_id"]
        and bridge_policy.is_zod_uuid(job_id)
        and job_id == job_id.lower(),
        "INVALID_REQUEST",
    )
    _require(
        re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", spec["expires_at"]), "INVALID_REQUEST"
    )
    expiry = datetime.strptime(spec["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    _require(datetime.now(timezone.utc) < expiry, "INSTITUTIONAL_SCOPE_EXPIRED")
    if spec["version"] == 2:
        url, hosts = _direct_route(spec, config)
        return spec, url, hosts
    inst = config.institutional_access
    suffix = spec["proxy_suffix"]
    publisher = urlsplit(spec["publisher_pdf_url"])
    _require(
        inst.enabled
        and inst.provider == "ezproxy"
        and inst.ezproxy_prefix == suffix
        and bridge_policy.is_valid_domain(suffix)
        and suffix == suffix.lower()
        and "." in suffix
        and publisher.scheme == "https"
        and publisher.netloc == publisher.hostname
        and bridge_policy.is_valid_domain(publisher.hostname)
        and "." in publisher.hostname
        and not publisher.query
        and not publisher.fragment
        and not publisher.username
        and publisher.path.startswith("/")
        and len(publisher.path) > 1
        and not bridge_policy.destination_error(spec["doi"], spec["publisher_pdf_url"], [publisher.hostname]),
        "INSTITUTIONAL_ROUTE_UNVERIFIED",
    )
    url = build_ezproxy_url(spec["publisher_pdf_url"], suffix)
    return spec, url, [urlsplit(url).hostname]


def _event(store, job, kind, proposed=None):
    with (
        store.requests_directory() as directory,
        _record(directory, job + ".institutional-" + kind + ".json", proposed, 16384) as saved,
    ):
        if kind not in _COMPARED_BY_CALLER and proposed is not None:
            _require(saved == proposed, "STORAGE_FAILURE")
        return saved


# Create-once records whose first value wins and whose callers compare it themselves.
_COMPARED_BY_CALLER = ("dispatch", "destination", "transport")


def _destination(zot):
    """The library a job reads for its DOI preflight and writes its PDF to."""
    dest = {k: str(getattr(zot, k, "") or "") for k in ("endpoint", "library_type", "library_id")}
    _require(all(dest.values()), "ZOTERO_LIBRARY_UNAVAILABLE")
    return dest


def _read_owned(store, receipt):
    with (
        _root(store.owner_root) as owner,
        _child(owner, "objects") as objects,
        _open(objects, receipt.transfer_id + ".pdf") as (fd, info),
    ):
        _require(0 < receipt.size_bytes <= MAX_PDF and info.st_size == receipt.size_bytes, "ARTIFACT_SIZE_MISMATCH")
        with os.fdopen(os.dup(fd), "rb") as handle:
            body = handle.read(MAX_PDF + 1)
        _require(
            len(body) == receipt.size_bytes and hashlib.sha256(body).hexdigest() == receipt.sha256,
            "ARTIFACT_HASH_MISMATCH",
        )
        return body


async def _one_response(bridge, store, job, request, expected_final_url, hosts, before_dispatch):
    """The request's one recorded response; ``before_dispatch`` runs before any browser work."""
    saved = await to_thread(_event, store, job, "response")
    if saved is None:
        recovers = getattr(bridge, "recovers_dispatch", False)
        if recovers:
            # The SSH bridge keeps its own per-request claim and lock: after a lost
            # reply it asks lookup, and dispatches again only for an absent row,
            # running ``before_dispatch`` first; a staged recovery skips it.
            reply = await bridge.download(request, before_dispatch=before_dispatch)
        else:
            # A recorded claim without a response may already have run the browser.
            _require(await to_thread(_event, store, job, "dispatch") is None, "BRIDGE_DISPATCH_UNCERTAIN")
            await to_thread(before_dispatch)
            # Reserve before transport. A lost reply cannot authorize a second browser download.
            claim = {"request_id": request.request_id, "nonce": str(uuid.uuid4())}
            winner = await to_thread(_event, store, job, "dispatch", claim)
            _require(winner == claim, "BRIDGE_DISPATCH_UNCERTAIN")
            reply = await bridge.download(request)
        if reply.status == "complete":
            saved = asdict(reply)
            saved.pop("message")
        else:
            code = reply.error_code or "BRIDGE_RESPONSE_INVALID"
            if recovers and not await to_thread(bridge.answered, request.request_id):
                # The bridge recorded no final answer (nothing is known about the
                # remote row yet): never record this failure as the job's answer.
                raise BridgeOwnershipError(code)
            saved = {"error_code": code}
        await to_thread(_event, store, job, "response", saved)
    if set(saved) == {"error_code"}:
        raise BridgeOwnershipError(saved["error_code"])
    result = BridgeDownloadResult(**saved)
    final = urlsplit(result.final_url) if isinstance(result.final_url, str) else None
    _require(
        result.request_id == request.request_id
        and final is not None
        and result.final_url == expected_final_url
        and final.hostname in hosts,
        "INSTITUTIONAL_ROUTE_UNVERIFIED",
    )
    return result


# Verdicts about the bytes themselves. Anything else (a missing parser, a worker
# timeout or crash) says nothing about the document and is never final.
TERMINAL_VERDICTS = frozenset({"ARTICLE_IDENTITY_MISMATCH", "ARTICLE_IDENTITY_UNVERIFIED", "INVALID_PDF"})


def _verify_bytes(body, spec):
    """The one verifier for a new download and for a stored duplicate.

    Bounded structural validation (``pdf_validation`` worker), then the enrolled
    article identity (``institutional_identity`` worker).
    """
    verify_pdf(body)
    return verify_article(body, spec["doi"], spec["title"], subject_citation=spec.get("subject_citation"))


def _stored_verifier(spec):
    from .ingest import ExistingPdfUnverified

    def verify(body):
        if len(body) > MAX_PDF:
            # The institutional limit, before any worker: deterministic, never a duplicate.
            raise ExistingPdfUnverified("The stored PDF exceeds the institutional size limit")
        try:
            return _verify_bytes(body, spec)
        except (ArticleIdentityError, PdfValidationError) as exc:
            if exc.code in TERMINAL_VERDICTS or exc.code == PDF_VALIDATION_LIMIT:
                raise ExistingPdfUnverified(exc.code) from None
            raise

    return verify


# Aggregate bound on the Zotero inventory scan held under the DOI lock (pages and
# stored-file reads). One in-flight HTTP request and the verifier workers keep
# their own limits on top of it.
PREFLIGHT_DEADLINE_S = 120.0


def _preflight(zot, spec):
    """A verified stored PDF for the DOI (a duplicate), ``None``, or a typed refusal."""
    import time

    from .ingest import ExistingPdfUnverified, PreflightTimeout, verified_pdf_preflight

    try:
        deadline = time.monotonic() + PREFLIGHT_DEADLINE_S
        return verified_pdf_preflight(zot, spec["doi"], _stored_verifier(spec), deadline, MAX_PDF)
    except PreflightTimeout:
        raise _IngestFailure("DUPLICATE_CHECK_TIMEOUT") from None
    except ExistingPdfUnverified:
        # A stored PDF that is not verifiably this article: no publisher request, no write.
        raise BridgeOwnershipError("EXISTING_PDF_UNVERIFIED") from None
    except (ArticleIdentityError, PdfValidationError):
        raise  # The local verifier itself is unavailable: its own code.
    except Exception:
        raise _IngestFailure("DUPLICATE_CHECK_FAILED") from None


class _Duplicate(Exception):
    """The pre-dispatch preflight found the DOI's verified PDF: stop before any dispatch."""

    def __init__(self, found):
        super().__init__("duplicate")
        self.found = found


class _IngestFailure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _doi_filename(doi):
    return re.sub(r"[^A-Za-z0-9._-]", "_", doi) + ".pdf"


@contextmanager
def _ingest_copy(owner_root, receipt, name, body):
    """A private copy of the owned bytes under a deterministic name for the attachment.

    It lives at ``<owner_root>/ingest/<transfer_id>/<doi>.pdf`` (never in TMPDIR),
    so a process killed during the Zotero write leaves nothing a retry cannot find.
    The owned object keeps a single link.
    """
    tid = receipt.transfer_id
    # Every step is relative to pinned private directories (no path lookups); the
    # path is only handed to the Zotero upload, which opens it by name.
    with _root(Path(owner_root)) as root, _child(root, "ingest", create=True) as base:
        try:
            with _child(base, tid, create=True) as folder:
                for leftover in os.listdir(folder):
                    os.unlink(leftover, dir_fd=folder)
                try:
                    # Creation and every write are inside the cleanup scope: a failed
                    # write, flush or fsync leaves no copy behind.
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
                    with os.fdopen(fd, "wb") as handle:
                        _private(os.fstat(handle.fileno()))
                        handle.write(body)
                        handle.flush()
                        os.fsync(handle.fileno())
                    yield Path(owner_root) / "ingest" / tid / name
                finally:
                    try:
                        os.unlink(name, dir_fd=folder)
                    except FileNotFoundError:
                        pass
        finally:
            # Best effort: never masks the original error; a leftover empty
            # folder is cleaned by the next copy for this transfer.
            try:
                os.rmdir(tid, dir_fd=base)
            except OSError:
                pass


def _ingest(clients, spec, receipt, body, note_lines, owner_root):
    """Store the verified bytes once under the DOI's parent; Linux is the only Zotero writer."""
    from .ingest import ensure_provenance_note, ingest_paper, single_pdf_readback
    from .types import PipelineError, ProvenanceMetadata

    read_zot, write_zot = clients
    with _ingest_copy(owner_root, receipt, _doi_filename(spec["doi"]), body) as path:
        result = ingest_paper(
            write_zot,
            read_zot,
            title=spec["title"],
            doi=spec["doi"],
            file_path=path,
            provenance=ProvenanceMetadata(
                access_source="institutional",
                artifact_type="pdf",
                sha256=receipt.sha256,
                byte_count=receipt.size_bytes,
            ),
            artifact_type="pdf",
        )
    if isinstance(result, PipelineError):
        raise _IngestFailure(result.code)
    if result.attachment_status != "stored" or result.attachment_error or not result.attachment_key:
        raise _IngestFailure(result.attachment_error.code if result.attachment_error else "ATTACHMENT_NOT_VERIFIED")
    try:
        note = ensure_provenance_note(write_zot, result.item_key, receipt.sha256, note_lines)
        single_pdf_readback(write_zot, result.item_key, result.attachment_key, receipt.sha256, receipt.size_bytes)
    except Exception:
        raise _IngestFailure("ZOTERO_LIBRARY_UNVERIFIED") from None
    return {
        "zotero_item_key": result.item_key,
        "zotero_attachment_key": result.attachment_key,
        "zotero_provenance_note_key": note,
        "sha256": receipt.sha256,
        "size_bytes": receipt.size_bytes,
    }


def _note_lines(spec, proof):
    lines = [
        "[Verified Institutional Provenance]",
        f"doi: {spec['doi']}",
        f"sha256: {proof['sha256']}",
        f"byte_count: {proof['size_bytes']}",
        "access_source: institutional",
        f"route: {proof['route']}",
        f"rights_reference: {spec['rights_reference']}",
    ]
    if spec["version"] == 2:
        lines += [
            f"entitlement_basis: {proof['entitlement_basis']}",
            f"entitlement_evidence: {proof['entitlement_evidence']}",
            f"final_url_host: {proof['final_url_host']}",
            f"final_url_sha256: {proof['final_url_sha256']}",
        ]
    return lines + [f"article_doi_source: {proof['article']['doi_source']}"]


def _utcnow():
    return datetime.now(timezone.utc)


async def _cleanup_after_expiry(bridge, store, job, receipt, expires_at):
    """Cleanup only after the ACK is recorded and the transfer expired; named transfer only."""
    if not hasattr(bridge, "cleanup") or await to_thread(_event, store, job, "cleanup") is not None:
        return
    expiry = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    if _utcnow() < expiry:
        return
    try:
        reply = await bridge.cleanup(receipt.request_id, receipt.transfer_id)
    except Exception:  # Best effort; a later replay retries.
        return
    # Before the producer's own clock passes expires_at it only preserves the stage.
    if reply.get("state") in ("accepted", "expired") and reply.get("preserved") == 0:
        record = {"request_id": receipt.request_id, "transfer_id": receipt.transfer_id, "state": reply["state"]}
        await to_thread(_event, store, job, "cleanup", record)


async def _identity_failed(bridge, store, job, verdict, result):
    """Design 4: the owned PDF failed identity. Quarantine it, never ingest it, and still
    acknowledge durable ownership to the Mac so its stage does not wait for an ACK.

    The verdict is already persisted. Each step is idempotent, so a replay finishes
    whatever a killed call left (quarantine, then the ACK if it is still pending) and
    returns the same failure. Once the ACK is recorded, a replay at or after
    ``expires_at`` also cleans the named stage on the Mac, as a completed job does.
    The local v1 bridge keeps its stage unacknowledged.
    """
    out = {"status": "failed", "error_code": verdict["error_code"]}
    if not getattr(bridge, "recovers_dispatch", False):
        return out
    rid, tid = verdict["request_id"], verdict["transfer_id"]
    await to_thread(store.quarantine, rid, tid)
    binding = {"request_id": rid, "transfer_id": tid, "outcome": "accepted"}
    prior = await to_thread(_event, store, job, "ack")
    if prior is not None:
        _require(prior == binding, "STORAGE_FAILURE")
    else:
        ack = await bridge.ack(rid, tid, "accepted")
        if not (
            ack.status == "acknowledged"
            and ack.request_id == rid
            and ack.transfer_id == tid
            and ack.outcome == "accepted"
        ):
            out["ack_pending"] = True  # The verdict stands; a replay retries only the ACK.
            return out
        await to_thread(_event, store, job, "ack", binding)
    await _cleanup_after_expiry(bridge, store, job, SimpleNamespace(request_id=rid, transfer_id=tid), result.expires_at)
    return out


async def _drain(task):
    """Wait for ``task`` to finish, through any further cancellation of the caller."""
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            continue
    if not task.cancelled():
        task.exception()  # Retrieved: the cancelled caller never sees this result.


def _ssh_dispatch_evidence(store, request_id):
    """An SSH claim or answer for the request, read from the owner requests directory
    both stores share, whichever transfer mode is selected now."""
    with store.requests_directory() as directory:
        for kind in ("claim", "answer"):
            with _record(directory, dispatch_record_name(request_id, kind), None, 16384) as saved:
                if saved is not None:
                    return True
    return False


def _transport_conflict(store, job, request_id, mode):
    """Dispatch evidence of the other transport: an SSH claim or answer seen in local
    mode, or a local dispatch claim seen in SSH mode. Either may have run the browser."""
    if mode == "ssh":
        return _event(store, job, "dispatch") is not None
    return _ssh_dispatch_evidence(store, request_id)


def _has_prior_evidence(store, job, request_id):
    """Any dispatch, claim, response, ownership or ACK record of this job or its request.

    SSH claims and answers live in the owner requests directory both stores
    share, so they count whichever transfer mode is selected now.
    """
    if any(
        _event(store, job, kind) is not None
        for kind in ("dispatch", "response", "article", "verdict", "ack", "library", "cleanup")
    ):
        return True
    if _ssh_dispatch_evidence(store, request_id):
        return True
    return bool(hasattr(store, "lookup_transfer_id") and store.lookup_transfer_id(request_id))


async def acquire_verified_institutional(identifier, session_name, job_id, ingest, config, bridge, zotero=None):
    """A transfer ACK certifies the owner copy; a library receipt is a separate result.

    ``zotero`` returns the ``(read, target)`` Zotero clients; ``target`` is the
    library the DOI is checked in and, with ``ingest``, written to. Every job
    needs it, acquisition-only ones too: the duplicate check is separate from
    write authorization, and no browser work starts without a fresh DOI
    preflight there. The DOI stays under one lock until the verified PDF is
    stored and read back.
    """
    try:
        spec, url, hosts = _load_scope(identifier, session_name, job_id, config)
        mode = transfer_mode()
        # SSH serves only the publisher_direct (v2) route, whose two-party host gate
        # bounds what the Mac browser may open; an EZproxy (v1) profile stays local.
        _require(mode != "ssh" or spec["version"] == 2, "SSH_ROUTE_PUBLISHER_DIRECT_ONLY")
        _require(mode == "ssh" or bridge.configured, "BRIDGE_NOT_CONFIGURED")
        try:
            clients = zotero() if zotero is not None else None
        except Exception:
            clients = None
        # No readable target library: refuse before any SSH or publisher traffic.
        _require(clients is not None, "ZOTERO_WRITE_UNAVAILABLE" if ingest else "ZOTERO_LIBRARY_UNAVAILABLE")
        owner = VerifiedBridgeAcquisition.from_environment(bridge, allow_ssh=spec["version"] == 2)
        _require(owner.store.policy_sha256 == spec["transfer_policy_sha256"], "INSTITUTIONAL_ROUTE_UNVERIFIED")
        with ExitStack() as held:
            from .ingest import LockBusy, exclusive_lock

            zot = clients[1]
            try:
                held.enter_context(
                    exclusive_lock(
                        [
                            "verified-institutional-doi",
                            str(getattr(zot, "endpoint", "")),
                            str(getattr(zot, "library_type", "")),
                            str(getattr(zot, "library_id", "")),
                            spec["doi"],
                        ]
                    )
                )
            except LockBusy:
                raise BridgeOwnershipError("ZOTERO_LIBRARY_BUSY") from None
            # The DOI lock outlives every worker thread of this call (preflight,
            # dispatch, fetch, ACK or ingest), whatever happens to the tasks: the
            # lease releases it only after this scope has exited and the last such
            # thread has returned. A cancelled caller also waits for the task, and
            # the work stops at its next checkpoint, before any new dispatch or ingest.
            cancelled = threading.Event()
            with worker_lease(held.pop_all().close):
                work = asyncio.ensure_future(
                    _acquire(owner, spec, url, hosts, session_name, job_id, identifier, clients, ingest, cancelled)
                )
                work.add_done_callback(lambda task: task.cancelled() and cancelled.set())
                try:
                    return await asyncio.shield(work)
                except asyncio.CancelledError:
                    cancelled.set()
                    await _drain(work)
                    raise
    except (
        BridgeOwnershipError,
        ArticleIdentityError,
        LibraryVerificationError,
        _IngestFailure,
        PdfValidationError,
    ) as exc:
        return {"status": "failed", "error_code": exc.code}
    except (OSError, ValueError, TypeError, RecursionError):
        # Never echo a publisher response, filesystem path, API key or operator profile.
        return {"status": "failed", "error_code": "INSTITUTIONAL_EVIDENCE_INVALID"}


async def _acquire(owner, spec, url, hosts, session_name, job_id, identifier, clients, ingest, cancelled):
    store, bridge = owner.store, owner.bridge

    def checkpoint():
        # After a cancelled caller: finish nothing new (no dispatch, fetch or ingest).
        _require(not cancelled.is_set(), "CANCELLED")

    capable = []

    def require_capability():
        # Only where bytes are verified or a download can start; a recorded
        # terminal verdict replays without the parser.
        if not capable:
            require_identity_capability()
            capable.append(True)

    direct = spec["version"] == 2
    # A profile "library" must name the actual destination; the legacy local
    # instance block (port, server ID, collection, storage root) cannot, so it is
    # refused (not migrated) before any job state is written.
    dest = _destination(clients[1])
    if "library" in spec:
        _require(spec["library"] == dest, "ZOTERO_DESTINATION_MISMATCH")
    identity = tool_job_identity(store, job_id, identifier, session_name, None, False)
    scope_hash = hashlib.sha256(_encode(spec)).hexdigest()
    label = "verified_institutional_v2" if direct else "verified_institutional_v1"
    identity["input_sha256"] = hashlib.sha256(_encode([label, scope_hash])).hexdigest()
    request = BridgeDownloadRequest(spec["doi"], url, session_name, allowed_domains=hosts)
    binding = await to_thread(bind_candidates, store, identity, [(request, job_id, "institutional", "")], None)
    request.request_id = binding["candidates"][0]["request_id"]
    # The job's library is bound durably before any dispatch or ingest. A replay
    # against another library is refused, never written there.
    fresh = []
    bound = await to_thread(_event, store, job_id, "destination")
    if bound is None:
        # A job with earlier evidence but no binding (written before bindings
        # existed) has an unknown library: refuse, never ingest, never guess.
        _require(
            not await to_thread(_has_prior_evidence, store, job_id, request.request_id),
            "ZOTERO_DESTINATION_UNKNOWN",
        )
        # Commit the destination only after it was read successfully: a failed
        # read leaves the job free to bind a corrected library. A successful one
        # binds it, a duplicate result included, before anything is returned.
        await to_thread(require_capability)
        found = await to_thread(_preflight, clients[1], spec)
        checkpoint()
        bound = await to_thread(_event, store, job_id, "destination", dest)
        _require(bound == dest, "ZOTERO_DESTINATION_CHANGED")
        if found is not None:
            return {"status": "duplicate", "zotero_preflight": found}
        fresh.append(True)  # This call just checked the DOI under the same lock.
    _require(bound == dest, "ZOTERO_DESTINATION_CHANGED")
    # The job's transport is bound too, before any dispatch: the SSH and local
    # routes keep separate dispatch records, so a switch could run the browser
    # again. Evidence of the other route refuses even a job bound before this
    # record existed.
    transport = {"mode": "ssh" if getattr(bridge, "recovers_dispatch", False) else "local"}
    _require(
        not await to_thread(_transport_conflict, store, job_id, request.request_id, transport["mode"]),
        "BRIDGE_TRANSPORT_CHANGED",
    )
    _require(await to_thread(_event, store, job_id, "transport", transport) == transport, "BRIDGE_TRANSPORT_CHANGED")

    def before_dispatch():
        # A fresh DOI preflight, under the per-DOI lock, immediately before any
        # operation that can start browser work (never cached from an earlier call;
        # the binding check of this same call, under the same lock, counts).
        checkpoint()
        if fresh:
            fresh.clear()
            return
        require_capability()
        found = _preflight(clients[1], spec)
        if found is not None:
            raise _Duplicate(found)
        checkpoint()

    expected_final = spec["expected_final_url"] if direct else request.candidate_url
    try:
        result = await _one_response(bridge, store, job_id, request, expected_final, hosts, before_dispatch)
    except _Duplicate as found:
        # Already stored once and verified: no browser, SSH download or publisher request.
        return {"status": "duplicate", "zotero_preflight": found.found}
    # A terminal negative verdict is final: a replay never re-adopts, re-reads or re-verifies.
    verdict = await to_thread(_event, store, job_id, "verdict")
    if verdict is None:
        checkpoint()
        await to_thread(require_capability)
        receipt = await to_thread(store.adopt, result)
        body = await to_thread(_read_owned, store, receipt)
        try:
            article = await to_thread(_verify_bytes, body, spec)
        except (ArticleIdentityError, PdfValidationError) as exc:
            if exc.code not in TERMINAL_VERDICTS:
                raise  # Not a verdict about these bytes (a missing parser, a worker timeout).
            verdict = {
                "request_id": receipt.request_id,
                "transfer_id": receipt.transfer_id,
                "sha256": receipt.sha256,
                "size_bytes": receipt.size_bytes,
                "outcome": "identity_failed",
                "error_code": exc.code,
            }
            await to_thread(_event, store, job_id, "verdict", verdict)
    if verdict is not None:
        _require(
            verdict["request_id"] == result.request_id and verdict["transfer_id"] == result.transfer_id,
            "STORAGE_FAILURE",
        )
        return await _identity_failed(bridge, store, job_id, verdict, result)
    proof = {
        "scope_sha256": scope_hash,
        "job_id": job_id,
        "doi": spec["doi"],
        "article": article,
        "access_source": "institutional",
        "route": "publisher_direct" if direct else "ezproxy",
        "rights_reference": spec["rights_reference"],
        "request_id": receipt.request_id,
        "transfer_id": receipt.transfer_id,
        "sha256": receipt.sha256,
        "size_bytes": receipt.size_bytes,
        "content_type": result.content_type,
        "owner_receipt_sha256": receipt.receipt_sha256,
    }
    if direct:
        # The URL itself is not provenance: it can carry session or proxy state.
        proof |= {
            "entitlement_basis": spec["entitlement_basis"],
            "entitlement_evidence": "enrolled_assertion",
            "enrollment_sha256": scope_hash,
            "allowed_hosts": list(hosts),
            "final_url_host": urlsplit(result.final_url).hostname,
            "final_url_sha256": hashlib.sha256(result.final_url.encode()).hexdigest(),
            "session_name": session_name,
        }
    await to_thread(_event, store, job_id, "article", proof)
    ack_binding = {"request_id": receipt.request_id, "transfer_id": receipt.transfer_id, "outcome": "accepted"}
    prior = await to_thread(_event, store, job_id, "ack")
    if prior is None:
        ack = await bridge.ack(receipt.request_id, receipt.transfer_id, "accepted")
        _require(
            ack.status == "acknowledged"
            and ack.request_id == receipt.request_id
            and ack.transfer_id == receipt.transfer_id
            and ack.outcome == "accepted",
            ack.error_code or "BRIDGE_RESPONSE_INVALID",
        )
        await to_thread(_event, store, job_id, "ack", ack_binding)
    else:
        _require(prior == ack_binding, "STORAGE_FAILURE")
    await _cleanup_after_expiry(bridge, store, job_id, receipt, result.expires_at)
    out = {
        "status": "complete",
        "file_path": str(receipt.object_path),
        "provenance": proof,
        "ack_boundary": "verified_owner_pdf",
    }
    if ingest:
        library = await to_thread(_event, store, job_id, "library")
        if library is None:
            checkpoint()
            library = await to_thread(_ingest, clients, spec, receipt, body, _note_lines(spec, proof), store.owner_root)
            library["library"] = dest
            # The verified library receipt is durable: a replay returns it unchanged.
            await to_thread(_event, store, job_id, "library", library)
        _require(library["library"] == dest and library["sha256"] == receipt.sha256, "STORAGE_FAILURE")
        out["library_receipt"] = library
    return out
