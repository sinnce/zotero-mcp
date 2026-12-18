"""Durable request identity for the opt-in local bridge handoff."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace

from . import bridge_policy
from .bridge_client import BridgeDownloadRequest, bridge_request_payload
from .bridge_ownership import BridgeOwnershipError, BridgeOwnershipStore


def _unique_keys(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate request field")
    return obj


def _read_bytes(directory: int, name: str, limit: int) -> bytes | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise BridgeOwnershipError("STORAGE_FAILURE")
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise BridgeOwnershipError("STORAGE_FAILURE")
    return raw


def _decode(raw: bytes) -> dict:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(obj, dict) or _encode(obj) != raw:
        raise BridgeOwnershipError("STORAGE_FAILURE")
    return obj


def _read_record(directory: int, name: str, limit: int = 4096) -> dict | None:
    raw = _read_bytes(directory, name, limit)
    return None if raw is None else _decode(raw)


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


def _stat_record(directory: int, name: str) -> os.stat_result | None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise BridgeOwnershipError("STORAGE_FAILURE")
    return info


@contextmanager
def _requests_lock(directory: int):
    deadline = time.monotonic() + 2
    while True:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise BridgeOwnershipError("STORAGE_FAILURE") from None
            time.sleep(0.01)
    try:
        yield
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


def _publication_names(directory, final, part, fence):
    entries = [_stat_record(directory, entry) for entry in (final, part, fence)]
    present = [entry for entry in entries if entry is not None]
    if present and (
        present[0].st_nlink != len(present) or not all(os.path.samestat(present[0], entry) for entry in present)
    ):
        raise BridgeOwnershipError("STORAGE_FAILURE")
    if entries[2] and not (entries[1] or entries[0]):
        raise BridgeOwnershipError("STORAGE_FAILURE")
    return entries


@contextmanager
def _record(directory: int, name: str, proposed: dict | None, limit: int = 4096):
    """Reconcile one job's create-once record while holding the pinned directory lock."""
    part = "." + name + ".part"
    fence = "." + name + ".fence"
    with _requests_lock(directory):
        final, pending, enrolled = _publication_names(directory, name, part, fence)
        incomplete = False
        if final:
            value = _read_record(directory, name, limit)
            if value is None:
                raise BridgeOwnershipError("STORAGE_FAILURE")
        elif pending:
            raw = _read_bytes(directory, part, limit)
            if raw is None:
                raise BridgeOwnershipError("STORAGE_FAILURE")
            try:
                value = _decode(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                # No payload byte is written until the two private names attest the same
                # inode. An empty first allocation can also be retried before enrollment.
                if raw and not enrolled:
                    raise BridgeOwnershipError("STORAGE_FAILURE") from None
                incomplete = True
                value = proposed
        else:
            value = proposed
        if value is not None and len(_encode(value)) > limit:
            raise BridgeOwnershipError("REQUEST_TOO_LARGE")
        yield value  # Validate job identity, inputs and candidate commitments before publishing.
        if value is None and not incomplete:
            return
        if final is None:
            if pending is None:
                fd = os.open(part, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            else:
                fd = os.open(part, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "r+b") as handle:
                created = os.fstat(handle.fileno())
                if pending and not os.path.samestat(created, pending):
                    raise BridgeOwnershipError("STORAGE_FAILURE")
                if value is not None and enrolled is None:
                    os.link(part, fence, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                    os.fsync(directory)
                _, staged, claim = _publication_names(directory, name, part, fence)
                if not staged or not os.path.samestat(created, staged) or (value is not None and not claim):
                    raise BridgeOwnershipError("STORAGE_FAILURE")
                if incomplete or pending is None:
                    # A crash during deletion must leave either an enrolled inode or an
                    # empty unclaimed allocation. Never truncate a linked final record.
                    handle.truncate(0)
                    if value is not None:
                        handle.write(_encode(value))
                    handle.flush()
                os.fsync(handle.fileno())
            if value is not None:
                if _read_bytes(directory, part, limit) != _encode(value):
                    raise BridgeOwnershipError("STORAGE_FAILURE")
                os.link(part, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        final, pending, enrolled = _publication_names(directory, name, part, fence)
        if value is not None and not final:
            raise BridgeOwnershipError("STORAGE_FAILURE")
        # Sync the winning final name before releasing either temporary link.
        os.fsync(directory)
        if enrolled:
            os.unlink(fence, dir_fd=directory)
        if pending:
            os.unlink(part, dir_fd=directory)
        if enrolled or pending:
            os.fsync(directory)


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
        with (
            store.requests_directory() as directory,
            _record(directory, name, None if existing_only else record) as saved,
        ):
            if saved is None:
                return None
            if set(saved) != set(record) or type(saved["version"]) is not int or saved["version"] != 1:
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
        candidate = {**expected, **proposed} if proposed is not None else None
        with store.requests_directory() as directory, _record(directory, name, candidate, 65536) as current:
            if current is None:
                return None
            base = set(expected) | {"candidates", "ingest"}
            # "selected" (the chosen candidate's access method, resolver and
            # license) is optional so records written before it still replay.
            if set(current) not in (base, base | {"selected"}):
                raise BridgeOwnershipError("STORAGE_FAILURE")
            if any(current[k] != v or type(current[k]) is not type(v) for k, v in expected.items()):
                raise BridgeOwnershipError("INVALID_REQUEST")
            if proposed is not None and current["candidates"] != proposed["candidates"]:
                raise BridgeOwnershipError("INVALID_REQUEST")
            selected = current.get("selected")
            if "selected" in current and not _valid_selected(selected):
                raise BridgeOwnershipError("STORAGE_FAILURE")
            if proposed is not None and "selected" in current and "selected" in proposed:
                if proposed["selected"] != selected:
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


_SELECTED_KEYS = frozenset({"access_method", "resolver_name", "license"})


def _valid_selected(selected) -> bool:
    return (
        isinstance(selected, dict)
        and set(selected) == _SELECTED_KEYS
        and all(value is None or (isinstance(value, str) and 0 < len(value) <= 200) for value in selected.values())
    )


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


def bind_candidates(
    store: BridgeOwnershipStore, expected: dict, candidates: list, ingest: dict | None, selected: dict | None = None
) -> dict:
    refs = []
    for request, candidate_job, role, _ in candidates:
        pinned = load_or_create_request(store, candidate_job, request)
        assert pinned is not None
        record, _ = _request_record(candidate_job, store.profile_id, pinned)
        refs.append({k: record[k] for k in ("job_id", "request_id", "request_sha256")} | {"role": role})
    proposed = {"candidates": refs, "ingest": ingest}
    if selected is not None:
        if not _valid_selected(selected):
            raise BridgeOwnershipError("INVALID_REQUEST")
        proposed["selected"] = selected
    result = acquisition_binding(store, expected["job_id"], expected, proposed)
    assert result is not None
    return result
