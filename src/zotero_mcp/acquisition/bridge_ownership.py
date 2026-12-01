"""Durably adopt a v2 bridge transfer into an explicitly configured local owner store."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator

if TYPE_CHECKING:
    from .bridge_client import BridgeDownloadResult

MAX_PDF = 10 * 1024 * 1024
BLOCK = 64 * 1024
MAX_PROOF = 4096
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")


class BridgeOwnershipError(ValueError):
    """Stable local failure, without a path or stored contents."""

    def __init__(self, code: str = "STORAGE_FAILURE"):
        super().__init__(code)
        self.code = code


def _check(ok, code="STORAGE_FAILURE"):
    if not ok:
        raise BridgeOwnershipError(code)


@dataclasses.dataclass(frozen=True)
class OwnedReceipt:
    request_id: str
    transfer_id: str
    sha256: str
    size_bytes: int
    object_path: Path
    receipt_sha256: str


def _uuid(value):
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _stamp(value):
    _check(isinstance(value, str) and _TIME.fullmatch(value))
    moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    return moment


def _utc_text(moment):
    _check(isinstance(moment, datetime) and moment.tzinfo is not None)
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _bytes(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode(
        "utf-8"
    )


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _check_time(deadline):
    _check(time.monotonic() < deadline, "TIMEOUT")


def _private(info, *, directory=False):
    _check(
        info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
    )
    _check(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))


@contextmanager
def _root(path, chain=None):
    _check(path.is_absolute() and path.parent != path and ".." not in path.parts)
    fd = os.open("/", _DIR)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            if chain is not None:
                item = os.fstat(fd)
                chain.append((item.st_dev, item.st_ino))
        _private(os.fstat(fd), directory=True)
        yield fd
        _check(_same(os.fstat(fd), path.lstat()))
    finally:
        os.close(fd)


@contextmanager
def _child(parent, name, *, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        os.fsync(parent)
    fd = os.open(name, _DIR, dir_fd=parent)
    try:
        _private(os.fstat(fd), directory=True)
        yield fd
        _check(_same(os.fstat(fd), _at(parent, name)))
    finally:
        os.close(fd)


def _at(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _same(a, b):
    return b is not None and os.path.samestat(a, b)


@contextmanager
def _open(parent, name):
    fd = os.open(name, _READ, dir_fd=parent)
    try:
        info = os.fstat(fd)
        _private(info)
        _check(info.st_nlink == 1 and _same(info, _at(parent, name)))
        yield fd, info
        current = os.fstat(fd)
        _check(
            _same(current, _at(parent, name))
            and current.st_size == info.st_size
            and current.st_mtime_ns == info.st_mtime_ns
            and current.st_ctime_ns == info.st_ctime_ns
        )
    finally:
        os.close(fd)


def _write_all(fd, chunk):
    view = memoryview(chunk)
    while view:
        sent = os.write(fd, view)
        _check(sent > 0)
        view = view[sent:]


def _pdf(parent, name, digest, size, deadline, *, copy_to=None):
    with _open(parent, name) as (fd, info):
        _check(info.st_size == size and 1 <= size <= MAX_PDF)
        hash_state = hashlib.sha256()
        count = 0
        while True:
            _check_time(deadline)
            chunk = os.read(fd, BLOCK)
            if not chunk:
                break
            if count == 0:
                _check(chunk.startswith(b"%PDF-"))
            count += len(chunk)
            _check(count <= size)
            hash_state.update(chunk)
            if copy_to is not None:
                _write_all(copy_to, chunk)
        _check(count == size and hash_state.hexdigest() == digest)
        if copy_to is None:
            os.fsync(fd)


def _proof(parent, name):
    if _at(parent, name) is None:
        return None
    with _open(parent, name) as (fd, info):
        _check(0 < info.st_size <= MAX_PROOF)
        raw = os.read(fd, MAX_PROOF + 1)
        _check(len(raw) == info.st_size)
        obj = json.loads(raw.decode("utf-8"))
        _check(isinstance(obj, dict) and _bytes(obj) == raw)
        os.fsync(fd)
        return obj, raw


def _clean_partial(partial, temp, dest, name):
    leftover = _at(partial, temp)
    if leftover is None:
        return
    _private(leftover)
    _check(leftover.st_nlink == 1 or (leftover.st_nlink == 2 and _same(leftover, _at(dest, name))))
    os.unlink(temp, dir_fd=partial)
    os.fsync(partial)


def _publish(partial, temp, dest, name, write, deadline, *, before_link=None):
    _check_time(deadline)
    fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=partial)
    try:
        info = os.fstat(fd)
        _private(info)
        write(fd)
        os.fsync(fd)
        _check_time(deadline)
        _check(_same(info, _at(partial, temp)) and os.fstat(fd).st_nlink == 1)
        if before_link is not None:
            before_link()
        os.link(temp, name, src_dir_fd=partial, dst_dir_fd=dest, follow_symlinks=False)
        os.fsync(dest)
    finally:
        os.close(fd)
        _clean_partial(partial, temp, dest, name)


def _read_view(journal, profile, policy_sha256, req, tid=None):
    sql = (
        "SELECT profile_id,request_id,transfer_id,state,stage_name,sha256,size_bytes,expires_at,policy_sha256 "
        "FROM transfer_adoption_v1 WHERE profile_id=? AND request_id=?"
    )
    args = (profile, req)
    if tid is not None:
        sql += " AND transfer_id=?"
        args += (tid,)
    rows = journal.execute(sql + " LIMIT 2", args).fetchall()
    _check(len(rows) <= 1)
    if not rows:
        return None
    row = dict(rows[0])
    _check(row["policy_sha256"] == policy_sha256, "INVALID_REQUEST")
    _check(row["profile_id"] == profile and row["request_id"] == req and _uuid(row["transfer_id"]))
    return row


class BridgeOwnershipStore:
    def __init__(
        self,
        producer_root: Path,
        owner_root: Path,
        profile_id: str,
        owner_store_id: str,
        *,
        now: Callable[[], datetime] | None = None,
        after_object_publish: Callable[[], None] | None = None,
        policy_sha256: str,
    ):
        self.producer_root = Path(producer_root)
        self.owner_root = Path(owner_root)
        _check(
            self.producer_root.is_absolute()
            and self.owner_root.is_absolute()
            and ".." not in self.producer_root.parts + self.owner_root.parts
            and not self.producer_root.is_relative_to(self.owner_root)
            and not self.owner_root.is_relative_to(self.producer_root),
            "INVALID_REQUEST",
        )
        _check(
            all(isinstance(k, str) and _NAME.fullmatch(k) for k in (profile_id, owner_store_id)),
            "INVALID_REQUEST",
        )
        _check(
            isinstance(policy_sha256, str) and _DIGEST.fullmatch(policy_sha256),
            "INVALID_REQUEST",
        )
        self.profile_id = profile_id
        self.owner_store_id = owner_store_id
        self.policy_sha256 = policy_sha256
        self._clock = now or (lambda: datetime.now(timezone.utc))
        self._after_object_publish = after_object_publish

    @contextmanager
    def _roots(self):
        producer_chain, owner_chain = [], []
        with (
            _root(self.producer_root, producer_chain) as src,
            _root(self.owner_root, owner_chain) as owner,
        ):
            # APFS can resolve names with different casing to the same directory tree.
            _check(
                producer_chain[-1] not in owner_chain and owner_chain[-1] not in producer_chain,
                "INVALID_REQUEST",
            )
            yield src, owner

    @contextmanager
    def requests_directory(self) -> Iterator[int]:
        try:
            with self._roots() as (_, root), _child(root, "requests", create=True) as child:
                yield child
        except BridgeOwnershipError:
            raise
        except OSError:
            raise BridgeOwnershipError() from None

    @contextmanager
    def _session(self):
        deadline = time.monotonic() + 30
        try:
            with ExitStack() as stack:
                src, owner = stack.enter_context(self._roots())

                def database(name, mode):
                    # SQLite needs a pathname for its rollback journal. Pin the original regular
                    # file across open and check the private directory and inode before using it.
                    fd = os.open(name, _READ, dir_fd=src)
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                    _private(info)
                    path = self.producer_root / name
                    _check(
                        info.st_nlink == 1
                        and _same(info, path.lstat())
                        and _same(os.fstat(src), path.parent.stat())
                    )
                    url = path.as_uri() + "?mode=" + mode
                    ms = max(1, min(2000, math.floor(1000 * (deadline - time.monotonic()))))
                    db = stack.enter_context(
                        closing(
                            sqlite3.connect(url, uri=True, timeout=ms / 1000, isolation_level=None)
                        )
                    )
                    db.execute(f"PRAGMA busy_timeout={ms}")
                    _check(_same(info, path.lstat()) and _same(info, _at(src, name)))
                    return db

                gate_deadline = min(deadline, time.monotonic() + 2)
                gate = database("transfer-gate-v1.sqlite3", "rw")
                _check(gate.execute("PRAGMA journal_mode").fetchone()[0] == "delete")
                wait_ms = math.floor(1000 * (gate_deadline - time.monotonic()))
                _check(wait_ms > 0)
                gate.execute(f"PRAGMA busy_timeout={wait_ms}")
                gate.execute("BEGIN IMMEDIATE")
                try:
                    _check(time.monotonic() <= gate_deadline)
                    _check(gate.execute("SELECT id FROM gate_v1 LIMIT 2").fetchall() == [(1,)])
                    journal = database("transfers-v1.sqlite3", "ro")
                    journal.execute("PRAGMA query_only=ON")
                    journal.row_factory = sqlite3.Row
                    _check_time(deadline)
                    yield src, owner, journal, deadline
                    _check_time(deadline)
                    gate.execute("COMMIT")
                finally:
                    if gate.in_transaction:
                        gate.execute("ROLLBACK")
        except BridgeOwnershipError:
            raise
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            OverflowError,
            TypeError,
            KeyError,
            RecursionError,
        ):
            raise BridgeOwnershipError() from None

    def lookup_transfer_id(self, request_id: str) -> str | None:
        _check(_uuid(request_id), "INVALID_REQUEST")
        with self._session() as (_, __, journal, ___):
            row = _read_view(journal, self.profile_id, self.policy_sha256, request_id)
            return row["transfer_id"] if row else None

    def resume_if_admitted(self, request_id: str) -> OwnedReceipt | None:
        _check(_uuid(request_id), "INVALID_REQUEST")
        with self._session() as (src, owner, journal, deadline):
            row = _read_view(journal, self.profile_id, self.policy_sha256, request_id)
            if row is None:
                return None
            return self._adopt(src, owner, row, None, deadline, optional=True)

    def resume_adoption(self, profile_id: str, request_id: str, transfer_id: str) -> OwnedReceipt:
        _check(profile_id == self.profile_id, "TRANSFER_NOT_FOUND")
        _check(_uuid(request_id) and _uuid(transfer_id), "INVALID_REQUEST")
        with self._session() as (src, owner, journal, deadline):
            row = _read_view(journal, profile_id, self.policy_sha256, request_id, transfer_id)
            _check(row is not None, "TRANSFER_NOT_FOUND")
            receipt = self._adopt(src, owner, row, None, deadline)
            assert receipt is not None
            return receipt

    def adopt(self, result: BridgeDownloadResult) -> OwnedReceipt:
        _check(_uuid(result.request_id) and _uuid(result.transfer_id), "INVALID_REQUEST")
        with self._session() as (src, owner, journal, deadline):
            row = _read_view(
                journal, self.profile_id, self.policy_sha256, result.request_id, result.transfer_id
            )
            _check(row is not None, "TRANSFER_NOT_FOUND")
            receipt = self._adopt(src, owner, row, result, deadline)
            assert receipt is not None
            return receipt

    def _adopt(self, src, owner, row, result, deadline, *, optional=False):
        req, tid = row["request_id"], row["transfer_id"]
        pdf = tid + ".pdf"
        proof = tid + ".json"
        with ExitStack() as stack:
            folders = {
                name: stack.enter_context(_child(owner, name, create=True))
                for name in ("intents", "receipts", "objects", "partial")
            }
            partial = folders["partial"]
            temps = {
                "intents": tid + ".intent.part",
                "receipts": tid + ".receipt.part",
                "objects": tid + ".pdf.part",
            }
            for folder, temp in temps.items():
                _clean_partial(
                    partial, temp, folders[folder], pdf if folder == "objects" else proof
                )
            intent = _proof(folders["intents"], proof)
            receipt = _proof(folders["receipts"], proof)
            has_object = _at(folders["objects"], pdf) is not None
            if intent is None:
                _check(not receipt and not has_object)
                if optional:
                    return None
            state = row["state"]
            _check(state != "rejected", "ACK_CONFLICT")
            _check(state != "expired", "TRANSFER_EXPIRED")
            _check(state in ("staged", "accepted"))
            digest, size, expiry = row["sha256"], row["size_bytes"], row["expires_at"]
            _check(
                isinstance(digest, str)
                and _DIGEST.fullmatch(digest)
                and type(size) is int
                and 1 <= size <= MAX_PDF
                and row["stage_name"] == pdf
            )
            expires = _stamp(expiry)
            if result is not None:
                _check(
                    result.contract_version == "2.0.0"
                    and result.status == "complete"
                    and result.auth_state == "ready"
                    and result.ack_required is True
                    and result.content_type == "application/pdf"
                    and result.error_code is None
                    and result.file_path == str(self.producer_root / "stage" / pdf)
                    and result.expires_at == expiry
                    and result.sha256 == digest
                    and type(result.size_bytes) is int
                    and result.size_bytes == size
                )
            common = dict(
                version=1,
                profile_id=self.profile_id,
                owner_store_id=self.owner_store_id,
                request_id=req,
                transfer_id=tid,
                sha256=digest,
                size_bytes=size,
            )

            def unexpired():
                _check(_stamp(_utc_text(self._clock())) < expires, "TRANSFER_EXPIRED")

            if intent is None:
                now = _utc_text(self._clock())
                _check(result is not None and state == "staged")
                _check(_stamp(now) < expires, "TRANSFER_EXPIRED")
                body = _bytes(
                    dict(common, kind="adoption_intent", expires_at=expiry, admitted_at=now)
                )
                _publish(
                    partial,
                    temps["intents"],
                    folders["intents"],
                    proof,
                    lambda fd: _write_all(fd, body),
                    deadline,
                    before_link=unexpired,
                )
                intent = _proof(folders["intents"], proof)
            _check(intent is not None)
            admitted = intent[0]["admitted_at"]
            _check(
                _stamp(admitted) < expires
                and intent[1]
                == _bytes(
                    dict(common, kind="adoption_intent", expires_at=expiry, admitted_at=admitted)
                )
            )
            os.fsync(folders["intents"])
            expected = _bytes(dict(common, kind="owned_pdf", intent_sha256=_hash(intent[1])))
            if receipt:
                _check(receipt[1] == expected and has_object)
            _check(state != "accepted" or receipt is not None)
            if not has_object:
                unexpired()
                with _child(src, "stage") as stage:
                    _publish(
                        partial,
                        temps["objects"],
                        folders["objects"],
                        pdf,
                        lambda fd: _pdf(stage, pdf, digest, size, deadline, copy_to=fd),
                        deadline,
                    )
                if self._after_object_publish:
                    self._after_object_publish()
            _pdf(folders["objects"], pdf, digest, size, deadline)
            os.fsync(folders["objects"])

            def check_owner_paths():
                _check(_same(os.fstat(owner), self.owner_root.lstat()))
                for name, fd in folders.items():
                    _check(_same(os.fstat(fd), _at(owner, name)))

            if receipt is None:
                _publish(
                    partial,
                    temps["receipts"],
                    folders["receipts"],
                    proof,
                    lambda fd: _write_all(fd, expected),
                    deadline,
                    before_link=check_owner_paths,
                )
                receipt = _proof(folders["receipts"], proof)
            _check(receipt is not None and receipt[1] == expected)
            os.fsync(folders["receipts"])
            _check_time(deadline)
            return OwnedReceipt(
                req, tid, digest, size, self.owner_root / "objects" / pdf, _hash(expected)
            )
