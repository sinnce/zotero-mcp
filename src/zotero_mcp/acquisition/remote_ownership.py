"""Owner store for a producer on another host (v2.1 SSH framed transport).

The local owner layout and records are those of ``bridge_ownership``: an
``adoption_intent`` is published before any byte is fetched, the PDF streams
into ``partial/`` with a running SHA-256 and is linked into ``objects/`` only
complete, and the ``owned_pdf`` receipt follows. There is no local producer
journal: the transfer row is pinned from the producer's complete response,
create-once, under ``rows/``. The intent and receipt bytes are the canonical
records the Mac ``RemoteReceiptVerifier`` recomputes for the ACK.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .bridge_client import BridgeDownloadResult
from .bridge_ownership import (
    _DIGEST,
    _NAME,
    MAX_PDF,
    BridgeOwnershipError,
    OwnedReceipt,
    _at,
    _check,
    _child,
    _clean_partial,
    _hash,
    _pdf,
    _private,
    _proof,
    _publish,
    _root,
    _stamp,
    _utc_text,
    _uuid,
    _write_all,
)
from .bridge_requests import _record

_ROW_KEYS = ("request_id", "transfer_id", "sha256", "size_bytes", "expires_at")


def dispatch_record_name(request_id: str, kind: str) -> str:
    """The SSH claim or answer record of a request in the owner requests directory."""
    return f"{request_id}.ssh-{kind}.json"


def canonical(record: dict) -> bytes:
    """Bytes of ``canonical()`` in the Mac ``bridge-transfer-owner.ts`` for a flat record.

    ``JSON.stringify(record, sortedKeys)`` writes non-ASCII text raw, so the
    Python form is ``ensure_ascii=False`` (``bridge_ownership._bytes``); an
    ``ensure_ascii=True`` encoding differs as soon as a value is not ASCII.
    The key-list replacer would also drop nested keys, so records stay flat.
    """
    _check(all(not isinstance(v, (dict, list)) for v in record.values()), "INVALID_REQUEST")
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class RemoteOwnershipStore:
    def __init__(
        self,
        owner_root: Path,
        profile_id: str,
        owner_store_id: str,
        *,
        policy_sha256: str,
        fetch: Callable[[dict, Callable[[bytes], None]], dict] | None = None,
        now: Callable[[], datetime] | None = None,
        fetch_deadline: float = 125.0,
    ):
        self.owner_root = Path(owner_root)
        _check(self.owner_root.is_absolute() and ".." not in self.owner_root.parts, "INVALID_REQUEST")
        _check(all(isinstance(k, str) and _NAME.fullmatch(k) for k in (profile_id, owner_store_id)), "INVALID_REQUEST")
        _check(isinstance(policy_sha256, str) and _DIGEST.fullmatch(policy_sha256), "INVALID_REQUEST")
        self.profile_id = profile_id
        self.owner_store_id = owner_store_id
        self.policy_sha256 = policy_sha256
        self._fetch = fetch
        self._clock = now or (lambda: datetime.now(timezone.utc))
        self._fetch_deadline = fetch_deadline

    # Directories -----------------------------------------------------------

    @contextmanager
    def requests_directory(self) -> Iterator[int]:
        try:
            with _root(self.owner_root) as root, _child(root, "requests", create=True) as child:
                yield child
        except BridgeOwnershipError:
            raise
        except OSError:
            raise BridgeOwnershipError() from None

    @contextmanager
    def _locked(self):
        """The owner root, exclusively: one adoption at a time across processes."""
        try:
            with _root(self.owner_root) as root:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        _check(time.monotonic() < deadline, "STORAGE_FAILURE")
                        time.sleep(0.02)
                try:
                    yield root
                finally:
                    fcntl.flock(root, fcntl.LOCK_UN)
        except BridgeOwnershipError:
            raise
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise BridgeOwnershipError() from None

    # Durable per-request dispatch records (claim, answer) --------------------

    def dispatch_record(self, request_id: str, kind: str, proposed: dict | None = None) -> dict | None:
        _check(_uuid(request_id) and kind in ("claim", "answer"), "INVALID_REQUEST")
        try:
            with (
                self.requests_directory() as directory,
                _record(directory, dispatch_record_name(request_id, kind), proposed, 16384) as saved,
            ):
                return saved
        except BridgeOwnershipError:
            raise
        except (OSError, ValueError, UnicodeError):
            raise BridgeOwnershipError() from None

    def has_dispatched(self, request_id: str) -> bool:
        return self.dispatch_record(request_id, "claim") is not None

    @contextmanager
    def request_lock(self, request_id: str) -> Iterator[None]:
        """One caller per request ID on this host, across threads and processes.

        Held from the dispatch/recovery decision through the SSH call it leads
        to. Contention raises ``BRIDGE_REQUEST_BUSY`` at once (a download can
        take a minute); nothing is recorded, so a retry decides afresh. The
        lock dies with its process, never with a still-running remote.
        """
        _check(_uuid(request_id), "INVALID_REQUEST")
        try:
            with _root(self.owner_root) as root, _child(root, "locks", create=True) as locks:
                flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
                fd = os.open(request_id + ".lock", flags, 0o600, dir_fd=locks)
        except BridgeOwnershipError:
            raise
        except OSError:
            raise BridgeOwnershipError() from None
        try:
            _private(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BridgeOwnershipError("BRIDGE_REQUEST_BUSY") from None
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the lock

    # Rows --------------------------------------------------------------------

    def _row_record(self, row: dict) -> dict:
        return dict(
            version=1,
            kind="remote_transfer",
            profile_id=self.profile_id,
            owner_store_id=self.owner_store_id,
            policy_sha256=self.policy_sha256,
            **{k: row[k] for k in _ROW_KEYS},
        )

    def _pin_row(self, root, row: dict | None, request_id: str) -> dict | None:
        """Read (or create once) the pinned row. Callers hold ``_locked()``."""
        with _child(root, "rows", create=True) as rows, _child(root, "partial", create=True) as partial:
            name = request_id + ".json"
            temp = request_id + ".row.part"
            # A publish killed before its link leaves the temp (O_EXCL would refuse
            # the retry); one killed after the link leaves a second name on the row.
            _clean_partial(partial, temp, rows, name)
            saved = _proof(rows, name)
            if saved is None:
                if row is None:
                    return None
                body = canonical(self._row_record(row))
                _publish(partial, temp, rows, name, lambda fd: _write_all(fd, body), time.monotonic() + 30)
                saved = _proof(rows, name)
                _check(saved is not None)
            obj, raw = saved
            _check(set(obj) == set(self._row_record(dict.fromkeys(_ROW_KEYS))))
            _check(raw == canonical(obj) and obj == self._row_record(obj) and obj["request_id"] == request_id)
            if row is not None:
                _check(raw == canonical(self._row_record(row)), "TRANSFER_NOT_FOUND")
            return {k: obj[k] for k in _ROW_KEYS}

    @staticmethod
    def _row_of(result: BridgeDownloadResult) -> dict:
        _check(
            _uuid(result.request_id)
            and _uuid(result.transfer_id)
            and result.contract_version == "2.0.0"
            and result.status == "complete"
            and result.auth_state == "ready"
            and result.ack_required is True
            and result.content_type == "application/pdf"
            and result.error_code is None
            and isinstance(result.sha256, str)
            and _DIGEST.fullmatch(result.sha256)
            and type(result.size_bytes) is int
            and 1 <= result.size_bytes <= MAX_PDF
            # The producer's stage name is the transfer; the path itself is Mac-local.
            and isinstance(result.file_path, str)
            and result.file_path.endswith("/" + result.transfer_id + ".pdf"),
            "INVALID_REQUEST",
        )
        _stamp(result.expires_at)
        return {k: getattr(result, k) for k in _ROW_KEYS}

    # Adoption ------------------------------------------------------------------

    def adopt(self, result: BridgeDownloadResult) -> OwnedReceipt:
        row = self._row_of(result)
        with self._locked() as root:
            pinned = self._pin_row(root, row, row["request_id"])
            receipt = self._adopt(root, pinned)
            assert receipt is not None
            return receipt

    def resume_if_admitted(self, request_id: str) -> OwnedReceipt | None:
        _check(_uuid(request_id), "INVALID_REQUEST")
        with self._locked() as root:
            row = self._pin_row(root, None, request_id)
            if row is None:
                return None
            return self._adopt(root, row, optional=True)

    def quarantine(self, request_id: str, transfer_id: str) -> None:
        """Move an owned object that failed identity out of ``objects/`` (idempotent).

        The intent and receipt stay, so the ACK proof of durable ownership can
        still be sent; nothing ingests from ``quarantine/``.
        """
        _check(_uuid(request_id) and _uuid(transfer_id), "INVALID_REQUEST")
        with self._locked() as root:
            row = self._pin_row(root, None, request_id)
            _check(row is not None and row["transfer_id"] == transfer_id, "TRANSFER_NOT_FOUND")
            name = transfer_id + ".pdf"
            with _child(root, "objects", create=True) as objects, _child(root, "quarantine", create=True) as held:
                if _at(objects, name) is not None:
                    _check(_at(held, name) is None)
                    os.rename(name, name, src_dir_fd=objects, dst_dir_fd=held)
                _check(_at(held, name) is not None)
                # Every call syncs both directories: finding the object in quarantine/
                # does not prove an interrupted rename reached the disk.
                os.fsync(held)
                os.fsync(objects)

    def lookup_transfer_id(self, request_id: str) -> str | None:
        _check(_uuid(request_id), "INVALID_REQUEST")
        with self._locked() as root:
            row = self._pin_row(root, None, request_id)
            return row["transfer_id"] if row else None

    def proof(self, request_id: str, transfer_id: str) -> tuple[bytes, bytes]:
        """The canonical intent and receipt bytes for the ACK of an owned transfer."""
        _check(_uuid(request_id) and _uuid(transfer_id), "INVALID_REQUEST")
        with self._locked() as root:
            row = self._pin_row(root, None, request_id)
            _check(row is not None and row["transfer_id"] == transfer_id, "TRANSFER_NOT_FOUND")
            with _child(root, "intents") as intents, _child(root, "receipts") as receipts:
                intent = _proof(intents, transfer_id + ".json")
                receipt = _proof(receipts, transfer_id + ".json")
                _check(intent is not None and receipt is not None)
                common = self._common(row)
                _check(
                    intent[1]
                    == canonical(
                        dict(
                            common,
                            kind="adoption_intent",
                            expires_at=row["expires_at"],
                            admitted_at=intent[0]["admitted_at"],
                        )
                    )
                    and receipt[1] == canonical(dict(common, kind="owned_pdf", intent_sha256=_hash(intent[1])))
                )
                return intent[1], receipt[1]

    def _common(self, row):
        return dict(
            version=1,
            profile_id=self.profile_id,
            owner_store_id=self.owner_store_id,
            request_id=row["request_id"],
            transfer_id=row["transfer_id"],
            sha256=row["sha256"],
            size_bytes=row["size_bytes"],
        )

    def _adopt(self, root, row, *, optional=False):
        tid = row["transfer_id"]
        pdf = tid + ".pdf"
        proof = tid + ".json"
        digest, size, expiry = row["sha256"], row["size_bytes"], row["expires_at"]
        expires = _stamp(expiry)
        deadline = time.monotonic() + 30
        with ExitStack() as stack:
            folders = {
                name: stack.enter_context(_child(root, name, create=True))
                for name in ("intents", "receipts", "objects", "partial")
            }
            partial = folders["partial"]
            temps = {"intents": tid + ".intent.part", "receipts": tid + ".receipt.part", "objects": tid + ".pdf.part"}
            # A killed process may leave one temp per record; never adopt from it.
            for folder, temp in temps.items():
                _clean_partial(partial, temp, folders[folder], pdf if folder == "objects" else proof)
            intent = _proof(folders["intents"], proof)
            receipt = _proof(folders["receipts"], proof)
            has_object = _at(folders["objects"], pdf) is not None
            if intent is None:
                _check(not receipt and not has_object)
                if optional:
                    return None
            common = self._common(row)

            def unexpired():
                _check(_stamp(_utc_text(self._clock())) < expires, "TRANSFER_EXPIRED")

            if intent is None:
                now = _utc_text(self._clock())
                _check(_stamp(now) < expires, "TRANSFER_EXPIRED")
                body = canonical(dict(common, kind="adoption_intent", expires_at=expiry, admitted_at=now))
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
                == canonical(dict(common, kind="adoption_intent", expires_at=expiry, admitted_at=admitted))
            )
            os.fsync(folders["intents"])
            expected = canonical(dict(common, kind="owned_pdf", intent_sha256=_hash(intent[1])))
            if receipt:
                _check(receipt[1] == expected and has_object)
            if not has_object:
                unexpired()
                _check(self._fetch is not None, "BRIDGE_NOT_CONFIGURED")
                fetch_deadline = time.monotonic() + self._fetch_deadline
                _publish(
                    partial,
                    temps["objects"],
                    folders["objects"],
                    pdf,
                    lambda fd: self._stream(row, fd, fetch_deadline),
                    fetch_deadline,
                )
            # The fetch may take up to its own deadline; the local checks get a fresh one.
            deadline = time.monotonic() + 30
            _pdf(folders["objects"], pdf, digest, size, deadline)
            os.fsync(folders["objects"])
            if receipt is None:
                _publish(
                    partial,
                    temps["receipts"],
                    folders["receipts"],
                    proof,
                    lambda fd: _write_all(fd, expected),
                    deadline,
                )
                receipt = _proof(folders["receipts"], proof)
            _check(receipt is not None and receipt[1] == expected)
            os.fsync(folders["receipts"])
            return OwnedReceipt(
                row["request_id"], tid, digest, size, self.owner_root / "objects" / pdf, _hash(expected)
            )

    def _stream(self, row, fd, deadline):
        """Write the fetched body into the partial ``fd``: running hash, exact size, %PDF- prefix."""
        state = hashlib.sha256()
        count = 0
        head = bytearray()

        def write(chunk: bytes):
            nonlocal count
            _check(time.monotonic() < deadline, "TIMEOUT")
            count += len(chunk)
            _check(count <= row["size_bytes"] <= MAX_PDF, "ARTIFACT_SIZE_MISMATCH")
            if len(head) < 5:
                head.extend(chunk[: 5 - len(head)])
                _check(bytes(head) == b"%PDF-"[: len(head)], "INVALID_ARTIFACT")
            state.update(chunk)
            _write_all(fd, chunk)

        from .ssh_bridge_client import SshTransportError

        try:
            self._fetch(row, write)
        except SshTransportError as exc:
            raise BridgeOwnershipError(exc.code) from None
        _check(count == row["size_bytes"], "ARTIFACT_SIZE_MISMATCH")
        _check(state.hexdigest() == row["sha256"], "ARTIFACT_HASH_MISMATCH")
