"""Durable request identity for the opt-in local bridge handoff."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import replace

from . import bridge_policy
from .bridge_client import BridgeDownloadRequest, bridge_request_payload
from .bridge_ownership import BridgeOwnershipError, BridgeOwnershipStore


def _unique_keys(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate request field")
    return obj


def _read_record(directory: int, name: str, limit: int = 4096) -> dict | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise BridgeOwnershipError("STORAGE_FAILURE")
        raw = handle.read(limit + 1)
    if not 1 <= len(raw) <= limit:
        raise BridgeOwnershipError("STORAGE_FAILURE")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict) or _encode(obj) != raw:
        raise BridgeOwnershipError("STORAGE_FAILURE")
    return obj


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _request_record(job_id: str, profile_id: str, request: BridgeDownloadRequest) -> tuple[dict, BridgeDownloadRequest]:
    payload = bridge_request_payload(request)
    refused = bridge_policy.request_error(payload)
    if refused:
        raise BridgeOwnershipError(refused)
    domains = [domain.lower() for domain in payload["allowed_domains"]]
    request_id = payload["request_id"].lower()
    fields = [
        payload["contract_version"],
        request_id,
        payload["doi"],
        payload["candidate_url"],
        payload["session_name"],
        payload["expected_artifact"],
        domains,
        payload["timeout_ms"],
    ]
    digest = hashlib.sha256(_encode(fields)).hexdigest()
    record = {
        "version": 1,
        "kind": "download_request",
        "profile_id": profile_id,
        "job_id": job_id,
        "request_id": request_id,
        "request_sha256": digest,
    }
    return record, replace(request, request_id=request_id, allowed_domains=domains)


def _publish(directory: int, name: str, raw: bytes) -> None:
    temp = "." + name + "." + uuid.uuid4().hex + ".part"
    fd = os.open(temp, os.O_EXCL | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        except FileExistsError:
            pass  # Another caller published this job's immutable request first.
    finally:
        os.unlink(temp, dir_fd=directory)


def load_or_create_request(
    store: BridgeOwnershipStore,
    job_id: str,
    request: BridgeDownloadRequest,
    *,
    existing_only: bool = False,
) -> BridgeDownloadRequest | None:
    if not isinstance(job_id, str) or not bridge_policy.is_zod_uuid(job_id) or job_id != job_id.lower():
        raise BridgeOwnershipError("INVALID_REQUEST")
    record, pinned = _request_record(job_id, store.profile_id, request)
    name = job_id + ".json"
    try:
        with store.requests_directory() as directory:
            saved = _read_record(directory, name)
            if saved is None and existing_only:
                return None
            if saved is None:
                _publish(directory, name, _encode(record))
                saved = _read_record(directory, name)
            # This also completes a predecessor's link-before-dir-sync interruption.
            os.fsync(directory)
            if saved is None or set(saved) != set(record) or type(saved["version"]) is not int or saved["version"] != 1:
                raise BridgeOwnershipError("STORAGE_FAILURE")
            request_id = saved["request_id"]
            if (
                not isinstance(request_id, str)
                or not bridge_policy.is_zod_uuid(request_id)
                or request_id != request_id.lower()
            ):
                raise BridgeOwnershipError("STORAGE_FAILURE")
            record, pinned = _request_record(job_id, store.profile_id, replace(pinned, request_id=request_id))
            if saved != record:
                raise BridgeOwnershipError("INVALID_REQUEST")
            return pinned
    except BridgeOwnershipError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise BridgeOwnershipError("STORAGE_FAILURE") from exc


def acquisition_binding(
    store: BridgeOwnershipStore, job_id: str, expected: dict, proposed: dict | None = None
) -> dict | None:
    """Compare a tool invocation and its candidate request commitments before resolver or transport."""
    if not isinstance(job_id, str) or not bridge_policy.is_zod_uuid(job_id) or job_id != job_id.lower():
        raise BridgeOwnershipError("INVALID_REQUEST")
    name = job_id + ".acquisition.json"
    try:
        with store.requests_directory() as directory:
            current = _read_record(directory, name, limit=65536)
            if current is None and proposed is None:
                return None
            if current is None:
                raw = _encode({**expected, **proposed})
                if len(raw) > 65536:
                    raise BridgeOwnershipError("REQUEST_TOO_LARGE")
                _publish(directory, name, raw)
                current = _read_record(directory, name, limit=65536)
            os.fsync(directory)
            if current is None or set(current) != set(expected) | {"candidates", "ingest"}:
                raise BridgeOwnershipError("STORAGE_FAILURE")
            if any(current[k] != v or type(current[k]) is not type(v) for k, v in expected.items()):
                raise BridgeOwnershipError("INVALID_REQUEST")
            if proposed is not None and current["candidates"] != proposed["candidates"]:
                raise BridgeOwnershipError("INVALID_REQUEST")
            ingest = current["ingest"]
            if ingest is not None and (
                not isinstance(ingest, dict)
                or set(ingest) != {"identifier_type", "identifier_value", "access_method", "metadata"}
                or not all(isinstance(ingest[k], str) for k in ("identifier_type", "identifier_value", "access_method"))
                or not isinstance(ingest["metadata"], dict)
                or set(ingest["metadata"]) - {"title", "authors", "journal", "year", "abstract"}
            ):
                raise BridgeOwnershipError("STORAGE_FAILURE")
            candidates = current["candidates"]
            if not isinstance(candidates, list) or len(candidates) not in (1, 2):
                raise BridgeOwnershipError("STORAGE_FAILURE")
            roles = ["direct", "institutional"] if len(candidates) == 2 else ["institutional"]
            for role, candidate in zip(roles, candidates):
                if not isinstance(candidate, dict) or set(candidate) != {
                    "role",
                    "job_id",
                    "request_id",
                    "request_sha256",
                }:
                    raise BridgeOwnershipError("STORAGE_FAILURE")
                candidate_job = str(uuid.uuid5(uuid.UUID(job_id), "direct-publisher")) if role == "direct" else job_id
                if candidate["role"] != role or candidate["job_id"] != candidate_job:
                    raise BridgeOwnershipError("STORAGE_FAILURE")
                saved = _read_record(directory, candidate_job + ".json")
                if saved != {
                    "version": 1,
                    "kind": "download_request",
                    "profile_id": store.profile_id,
                    "job_id": candidate_job,
                    "request_id": candidate["request_id"],
                    "request_sha256": candidate["request_sha256"],
                }:
                    raise BridgeOwnershipError("STORAGE_FAILURE")
                rid, digest = candidate["request_id"], candidate["request_sha256"]
                if (
                    type(saved["version"]) is not int
                    or not isinstance(rid, str)
                    or not bridge_policy.is_zod_uuid(rid)
                    or rid != rid.lower()
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                ):
                    raise BridgeOwnershipError("STORAGE_FAILURE")
            return current
    except BridgeOwnershipError:
        raise
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        raise BridgeOwnershipError("STORAGE_FAILURE") from exc


def tool_job_identity(
    store: BridgeOwnershipStore,
    job_id: str,
    identifier: str,
    session: str | None,
    auto_ingest: bool | None,
    effective_auto_ingest: bool,
) -> dict:
    inputs = [identifier, session, auto_ingest, effective_auto_ingest]
    return {
        "version": 1,
        "kind": "acquisition_job",
        "job_id": job_id,
        "profile_id": store.profile_id,
        "owner_store_id": store.owner_store_id,
        "policy_sha256": store.policy_sha256,
        "input_sha256": hashlib.sha256(_encode(inputs)).hexdigest(),
    }


def bind_candidates(store: BridgeOwnershipStore, expected: dict, candidates: list, ingest: dict | None) -> dict:
    refs = []
    for request, candidate_job, role, _ in candidates:
        pinned = load_or_create_request(store, candidate_job, request)
        assert pinned is not None
        record, _ = _request_record(candidate_job, store.profile_id, pinned)
        refs.append({k: record[k] for k in ("job_id", "request_id", "request_sha256")} | {"role": role})
    result = acquisition_binding(store, expected["job_id"], expected, {"candidates": refs, "ingest": ingest})
    assert result is not None
    return result
