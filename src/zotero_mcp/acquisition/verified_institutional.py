"""One operator-enrolled DOI through a named institutional proxy and a v2 owner store."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import bridge_policy
from .bridge_client import BridgeDownloadRequest, BridgeDownloadResult
from .bridge_ownership import MAX_PDF, BridgeOwnershipError, _child, _open, _root
from .bridge_requests import _encode, _record, _unique_keys, bind_candidates, tool_job_identity
from .institutional import build_ezproxy_url
from .institutional_identity import (
    ArticleIdentityError,
    require_identity_capability,
    validate_subject_citation,
    verify_article,
)
from .institutional_library import LibraryVerificationError
from .verified_bridge import VerifiedBridgeAcquisition


def _require(condition, code):
    if not condition:
        raise BridgeOwnershipError(code)


def _load_scope(identifier, session, job_id, config):
    filename = os.environ.get("ZOTERO_VERIFIED_INSTITUTIONAL_PROFILE")
    _require(filename, "INSTITUTIONAL_PROFILE_REQUIRED")
    path = Path(filename)
    with _root(path.parent) as directory, _open(directory, path.name) as (fd, info):
        _require(0 < info.st_size <= 16384, "INVALID_REQUEST")
        raw = os.read(fd, info.st_size + 1)
        _require(len(raw) == info.st_size, "INVALID_REQUEST")
    spec = json.loads(raw, object_pairs_hook=_unique_keys)
    required = {
        "version",
        "doi",
        "title",
        "session_name",
        "job_id",
        "rights_reference",
        "expires_at",
        "publisher_pdf_url",
        "proxy_suffix",
        "transfer_policy_sha256",
    }
    _require(
        isinstance(spec, dict)
        and required <= set(spec) <= required | {"library", "subject_citation"}
        and type(spec["version"]) is int
        and spec["version"] == 1,
        "INVALID_REQUEST",
    )
    _require(all(isinstance(spec[k], str) for k in required - {"version"}), "INVALID_REQUEST")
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
    return spec, build_ezproxy_url(spec["publisher_pdf_url"], suffix)


def _event(store, job, kind, proposed=None):
    with (
        store.requests_directory() as directory,
        _record(directory, job + ".institutional-" + kind + ".json", proposed, 16384) as saved,
    ):
        if kind != "dispatch" and proposed is not None:
            _require(saved == proposed, "STORAGE_FAILURE")
        return saved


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


async def _one_response(bridge, store, job, request):
    saved = await asyncio.to_thread(_event, store, job, "response")
    if saved is None:
        # Reserve before transport. A lost reply cannot authorize a second browser download.
        claim = {"request_id": request.request_id, "nonce": str(uuid.uuid4())}
        winner = await asyncio.to_thread(_event, store, job, "dispatch", claim)
        _require(winner == claim, "BRIDGE_DISPATCH_UNCERTAIN")
        reply = await bridge.download(request)
        if reply.status == "complete":
            saved = asdict(reply)
            saved.pop("message")
        else:
            saved = {"error_code": reply.error_code or "BRIDGE_RESPONSE_INVALID"}
        await asyncio.to_thread(_event, store, job, "response", saved)
    if set(saved) == {"error_code"}:
        raise BridgeOwnershipError(saved["error_code"])
    result = BridgeDownloadResult(**saved)
    _require(
        result.request_id == request.request_id and result.final_url == request.candidate_url,
        "INSTITUTIONAL_ROUTE_UNVERIFIED",
    )
    return result


async def acquire_verified_institutional(identifier, session_name, job_id, ingest, config, bridge):
    """A transfer ACK certifies the owner copy; a library receipt is a separate result."""
    try:
        spec, url = _load_scope(identifier, session_name, job_id, config)
        _require(bridge.configured, "BRIDGE_NOT_CONFIGURED")
        if ingest:
            from .institutional_library import validate_library_spec

            validate_library_spec(spec.get("library"), spec["title"])
        await asyncio.to_thread(require_identity_capability)
        owner = VerifiedBridgeAcquisition.from_environment(bridge)
        store = owner.store
        _require(store.policy_sha256 == spec["transfer_policy_sha256"], "INSTITUTIONAL_ROUTE_UNVERIFIED")
        identity = tool_job_identity(store, job_id, identifier, session_name, None, False)
        scope_hash = hashlib.sha256(_encode(spec)).hexdigest()
        identity["input_sha256"] = hashlib.sha256(_encode(["verified_institutional_v1", scope_hash])).hexdigest()
        request = BridgeDownloadRequest(spec["doi"], url, session_name, allowed_domains=[urlsplit(url).hostname])
        binding = await asyncio.to_thread(
            bind_candidates, store, identity, [(request, job_id, "institutional", "")], None
        )
        request.request_id = binding["candidates"][0]["request_id"]
        result = await _one_response(bridge, store, job_id, request)
        receipt = await asyncio.to_thread(store.adopt, result)
        body = await asyncio.to_thread(_read_owned, store, receipt)
        article = await asyncio.to_thread(
            verify_article, body, spec["doi"], spec["title"], subject_citation=spec.get("subject_citation")
        )
        proof = {
            "scope_sha256": scope_hash,
            "job_id": job_id,
            "doi": spec["doi"],
            "article": article,
            "access_source": "institutional",
            "route": "ezproxy",
            "rights_reference": spec["rights_reference"],
            "request_id": receipt.request_id,
            "transfer_id": receipt.transfer_id,
            "sha256": receipt.sha256,
            "size_bytes": receipt.size_bytes,
            "content_type": result.content_type,
            "owner_receipt_sha256": receipt.receipt_sha256,
        }
        await asyncio.to_thread(_event, store, job_id, "article", proof)
        ack_binding = {"request_id": receipt.request_id, "transfer_id": receipt.transfer_id, "outcome": "accepted"}
        prior = await asyncio.to_thread(_event, store, job_id, "ack")
        if prior is None:
            ack = await bridge.ack(receipt.request_id, receipt.transfer_id, "accepted")
            _require(
                ack.status == "acknowledged"
                and ack.request_id == receipt.request_id
                and ack.transfer_id == receipt.transfer_id
                and ack.outcome == "accepted",
                ack.error_code or "BRIDGE_RESPONSE_INVALID",
            )
            await asyncio.to_thread(_event, store, job_id, "ack", ack_binding)
        else:
            _require(prior == ack_binding, "STORAGE_FAILURE")
        out = {
            "status": "complete",
            "file_path": str(receipt.object_path),
            "provenance": proof,
            "ack_boundary": "verified_owner_pdf",
        }
        if ingest:
            from .institutional_library import store_verified_pdf

            # The library serializes by destination and DOI under this private owner root.
            library = await asyncio.to_thread(
                store_verified_pdf, spec["library"] | {"title": spec["title"]}, spec["doi"], body, store.owner_root
            )
            out["library_receipt"] = library
        return out
    except (BridgeOwnershipError, ArticleIdentityError, LibraryVerificationError) as exc:
        return {"status": "failed", "error_code": exc.code}
    except (OSError, ValueError, TypeError, RecursionError):
        # Never echo a publisher response, filesystem path, API key or operator profile.
        return {"status": "failed", "error_code": "INSTITUTIONAL_EVIDENCE_INVALID"}
