"""Linux consumer of the Mac bridge's v2.1 SSH framed transport.

One SSH command per action. The remote command is fixed operator configuration;
request data only travels as one JSON object on stdin, never through a shell.
The client enforces its own deadline because the Mac program gives no bounded
reply while a browser exit is unconfirmed; after a lost or late reply it asks
``lookup`` instead of dispatching again.
"""

from __future__ import annotations

import base64
import json
import os
import re
import selectors
import signal
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from . import bridge_policy
from .bridge_client import (
    _ERROR_DETAILS,
    _ERROR_STATUS,
    BRIDGE_CONTRACT_VERSION,
    BRIDGE_RESPONSE_INVALID,
    BRIDGE_UNREACHABLE,
    BridgeAckResult,
    BridgeDownloadRequest,
    BridgeDownloadResult,
    bridge_request_payload,
)
from .bridge_ownership import MAX_PDF, BridgeOwnershipError

TRANSPORT = "pkb-bridge-ssh/2.1"
REMOTE_TIMEOUT_MS = 60000
MAX_LINE = 64 * 1024
MAX_INPUT = 64 * 1024
MAX_FILE_PATH = 1024  # the Mac stage path; an answer record holds at most 16 KiB
_BLOCK = 64 * 1024
_REMOTE_ERRORS = frozenset({"RECEIPT_MISMATCH", "ACK_REQUIRED", "TRANSFER_NOT_READY", "RECOVERY_REQUIRED"})
KNOWN_ERRORS = frozenset(_ERROR_DETAILS) | _REMOTE_ERRORS
_HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,252}")
# One line of printable ASCII (spaces allowed): the fixed remote program and its path.
_COMMAND = re.compile(r"[\x20-\x7e]{1,1024}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_STATES = frozenset({"absent", "reserved", "writing", "staged", "accepted", "rejected", "expired"})
# Outcomes after which nothing is known about the remote row. They are never
# recorded as a request's answer: the next call asks ``lookup``.
TRANSIENT = frozenset({"TIMEOUT", BRIDGE_UNREACHABLE, BRIDGE_RESPONSE_INVALID, "SESSION_BUSY", "TRANSFER_NOT_READY"})
# lookup found a browser run that ended without staging, and no process holds
# the session. A new download would re-drive the browser for the same request.
DISPATCH_UNCERTAIN = "BRIDGE_DISPATCH_UNCERTAIN"
# Deterministic request refusals: the same request is always refused the same way.
POLICY_REFUSALS = frozenset(
    {"DOMAIN_BLOCKED", "URL_SCHEME_BLOCKED", "ADDRESS_BLOCKED", "INVALID_REQUEST", "SESSION_UNKNOWN"}
)


def _never_launched(row: dict) -> bool:
    """The producer charges ``dispatches`` durably just before it launches the browser
    and refunds it only when that launch did not happen, so exactly 0 proves no
    browser run for this request. Anything else (missing, not an int) is uncertain.
    """
    dispatches = row.get("dispatches")
    return type(dispatches) is int and dispatches == 0


class SshTransportError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _float_env(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise BridgeOwnershipError("INVALID_REQUEST") from None
    if not 0 < value <= 3600:
        raise BridgeOwnershipError("INVALID_REQUEST")
    return value


@dataclass(frozen=True)
class SshConfig:
    host: str
    command: str
    ssh: str = "ssh"
    connect_timeout: int = 10
    download_deadline: float = 90.0
    call_deadline: float = 30.0
    fetch_deadline: float = 120.0

    def __post_init__(self):
        if (
            not isinstance(self.host, str)
            or not _HOST.fullmatch(self.host)
            or not isinstance(self.command, str)
            or not 0 < len(self.command) <= 1024
            or not _COMMAND.fullmatch(self.command)
            or not isinstance(self.ssh, str)
            or not self.ssh
            or "\0" in self.ssh
        ):
            raise BridgeOwnershipError("INVALID_REQUEST")

    @classmethod
    def from_environment(cls) -> SshConfig:
        # The remote command is the installed program's fixed path; it is the
        # only remote argument, and it never carries request data.
        host = os.environ.get("ZOTERO_BRIDGE_SSH_HOST", "")
        command = os.environ.get("ZOTERO_BRIDGE_SSH_COMMAND", "")
        return cls(
            host,
            command,
            ssh=os.environ.get("ZOTERO_BRIDGE_SSH_BINARY", "ssh"),
            download_deadline=_float_env("ZOTERO_BRIDGE_SSH_DOWNLOAD_DEADLINE_S", 90.0),
            call_deadline=_float_env("ZOTERO_BRIDGE_SSH_CALL_DEADLINE_S", 30.0),
            fetch_deadline=_float_env("ZOTERO_BRIDGE_SSH_FETCH_DEADLINE_S", 120.0),
        )

    def argv(self) -> list[str]:
        return [
            self.ssh,
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.connect_timeout}",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            # The Mac is only semi-trusted: no agent, X11 or port forwarding, no
            # local command and no shared (possibly forwarding) master connection.
            "-o",
            "ForwardAgent=no",
            "-o",
            "ForwardX11=no",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "PermitLocalCommand=no",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            "--",
            self.host,
            self.command,
        ]


# What ssh needs to find its configuration, keys and local agent. API keys,
# bridge tokens and the rest of the MCP environment never reach it.
_SSH_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")


def _ssh_env() -> dict:
    env = {key: os.environ[key] for key in _SSH_ENV if os.environ.get(key)}
    env["LANG"] = "C"
    return env


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass


class SshTransport:
    """One SSH exchange per call: a JSON request in, one JSON line (and a body) out."""

    def __init__(self, config: SshConfig):
        self.config = config

    @classmethod
    def from_environment(cls) -> SshTransport:
        return cls(SshConfig.from_environment())

    def exchange(
        self,
        payload: dict,
        deadline_s: float,
        body: Callable[[dict], Callable[[bytes], None] | None] | None = None,
    ) -> dict:
        """Run one action. ``body(header)`` returns a sink for the framed bytes that follow.

        Returns the validated header of an ``ok`` reply; raises
        ``SshTransportError`` with the remote ``error_code`` or a client code.
        """
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
        if len(data) > MAX_INPUT:
            raise SshTransportError("REQUEST_TOO_LARGE")
        deadline = time.monotonic() + deadline_s
        try:
            proc = subprocess.Popen(
                self.config.argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
                env=_ssh_env(),
            )
        except OSError:
            raise SshTransportError(BRIDGE_UNREACHABLE) from None
        try:
            return self._run(proc, data, deadline, payload["action"], body)
        finally:
            if proc.poll() is None:
                _kill(proc)
            for stream in (proc.stdin, proc.stdout):
                try:
                    stream.close()
                except OSError:
                    pass

    def _run(self, proc, data, deadline, action, body):
        # The request is written and the reply read under one deadline: a remote
        # (or a stalled channel) that never drains stdin cannot block past it.
        fd = proc.stdout.fileno()
        wfd = proc.stdin.fileno()
        os.set_blocking(fd, False)
        os.set_blocking(wfd, False)
        selector = selectors.DefaultSelector()
        selector.register(fd, selectors.EVENT_READ)
        selector.register(wfd, selectors.EVENT_WRITE)
        pending = memoryview(data)
        writing = True

        def finish_writing():
            nonlocal writing
            writing = False
            selector.unregister(wfd)
            try:
                proc.stdin.close()
            except OSError:
                pass  # The reply (or its absence) decides.

        if not pending:
            finish_writing()
        buffer = bytearray()
        header = None
        sink = None
        expected = 0
        received = 0
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _kill(proc)
                    raise SshTransportError("TIMEOUT")
                ready = {key.fd for key, _ in selector.select(min(remaining, 1.0))}
                if writing and wfd in ready:
                    try:
                        pending = pending[os.write(wfd, pending[:_BLOCK]) :]
                    except BlockingIOError:
                        pass
                    except OSError:
                        pending = pending[:0]  # The remote closed its stdin; the reply decides.
                    if not pending:
                        finish_writing()
                if fd not in ready:
                    continue
                try:
                    chunk = os.read(fd, _BLOCK)
                except BlockingIOError:
                    continue
                if not chunk:
                    break
                if header is None:
                    buffer.extend(chunk)
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        if len(buffer) > MAX_LINE:
                            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
                        continue
                    if newline > MAX_LINE:
                        raise SshTransportError(BRIDGE_RESPONSE_INVALID)
                    header = self._header(bytes(buffer[:newline]), action)
                    rest = bytes(buffer[newline + 1 :])
                    buffer.clear()
                    if header.get("ok") is True and body is not None:
                        sink = body(header)
                        expected = header["size_bytes"]
                    chunk = rest
                    if not chunk:
                        continue
                if sink is None or received + len(chunk) > expected:
                    # Bytes after a JSON-only reply, or beyond the declared size.
                    raise SshTransportError(BRIDGE_RESPONSE_INVALID)
                sink(chunk)
                received += len(chunk)
        finally:
            selector.close()
        if header is None:
            code = None
            try:
                code = proc.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _kill(proc)
                raise SshTransportError("TIMEOUT") from None
            # 255 is ssh's own failure; anything else without a line is a broken reply.
            raise SshTransportError(BRIDGE_UNREACHABLE if code == 255 else BRIDGE_RESPONSE_INVALID)
        try:
            code = proc.wait(max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _kill(proc)
            raise SshTransportError("TIMEOUT") from None
        if header["ok"] is not True:
            if code != 1:
                raise SshTransportError(BRIDGE_RESPONSE_INVALID)
            raise SshTransportError(header["error_code"])
        if code != 0 or (sink is not None and received != expected):
            # A truncated body: the channel or the remote program died mid-stream.
            raise SshTransportError(BRIDGE_UNREACHABLE if code == 255 else BRIDGE_RESPONSE_INVALID)
        return header

    @staticmethod
    def _header(raw: bytes, action: str) -> dict:
        try:
            header = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise SshTransportError(BRIDGE_RESPONSE_INVALID) from None
        if (
            not isinstance(header, dict)
            or header.get("transport") != TRANSPORT
            or type(header.get("ok")) is not bool
            or header.get("action") not in (action, None)
        ):
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        if header["ok"]:
            if header.get("action") != action:
                raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        else:
            if set(header) != {"transport", "ok", "action", "request_id", "error_code", "message"}:
                raise SshTransportError(BRIDGE_RESPONSE_INVALID)
            if header["error_code"] not in KNOWN_ERRORS:
                raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        return header

    # Actions ---------------------------------------------------------------

    def download(self, payload: dict) -> dict:
        header = self.exchange({"action": "download", "request": payload}, self.config.download_deadline)
        if header.get("request_id") != payload["request_id"] or not isinstance(header.get("response"), dict):
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        return header["response"]

    def lookup(self, payload: dict) -> dict:
        header = self.exchange({"action": "lookup", "request": payload}, self.config.call_deadline)
        state = header.get("state")
        if header.get("request_id") != payload["request_id"] or state not in _STATES:
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        if state in ("absent", "reserved", "writing") and header.get("session_lock") not in ("free", "held"):
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        if state == "staged" and not isinstance(header.get("response"), dict):
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        return header

    def fetch(self, row: dict, write: Callable[[bytes], None], deadline_s: float | None = None) -> dict:
        """Stream the staged bytes of ``row`` into ``write`` with the header checked first."""

        def body(header):
            if (
                header.get("request_id") != row["request_id"]
                or header.get("transfer_id") != row["transfer_id"]
                or header.get("sha256") != row["sha256"]
                or type(header.get("size_bytes")) is not int
                or header["size_bytes"] != row["size_bytes"]
                or not 1 <= header["size_bytes"] <= MAX_PDF
                or header.get("expires_at") != row["expires_at"]
                or header.get("state") != "staged"
            ):
                raise SshTransportError("ARTIFACT_UNVERIFIABLE")
            return write

        return self.exchange(
            {"action": "fetch", "request_id": row["request_id"], "transfer_id": row["transfer_id"]},
            deadline_s or self.config.fetch_deadline,
            body,
        )

    def ack(self, request_id: str, transfer_id: str, intent: bytes, receipt: bytes) -> dict:
        header = self.exchange(
            {
                "action": "ack",
                "request_id": request_id,
                "transfer_id": transfer_id,
                "outcome": "accepted",
                "intent_bytes": base64.b64encode(intent).decode("ascii"),
                "receipt_bytes": base64.b64encode(receipt).decode("ascii"),
            },
            self.config.call_deadline,
        )
        if (
            header.get("contract_version") != BRIDGE_CONTRACT_VERSION
            or header.get("request_id") != request_id
            or header.get("transfer_id") != transfer_id
            or header.get("status") != "acknowledged"
            or header.get("outcome") != "accepted"
            or type(header.get("already_acknowledged")) is not bool
        ):
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        return header

    def cleanup(self, request_id: str, transfer_id: str) -> dict:
        header = self.exchange(
            {"action": "cleanup", "request_id": request_id, "transfer_id": transfer_id}, self.config.call_deadline
        )
        if header.get("request_id") != request_id or header.get("transfer_id") != transfer_id:
            raise SshTransportError(BRIDGE_RESPONSE_INVALID)
        return header


def parse_complete(envelope: object, request_id: str, allowed_domains: list[str]) -> BridgeDownloadResult | None:
    """The v2 complete envelope, as ``BridgeClient`` checks it, or ``None``."""
    keys = {
        "contract_version",
        "request_id",
        "status",
        "auth_state",
        "transfer_id",
        "file_path",
        "sha256",
        "size_bytes",
        "content_type",
        "final_url",
        "expires_at",
        "ack_required",
        "error_code",
    }
    if not isinstance(envelope, dict) or set(envelope) != keys:
        return None
    e = envelope
    final_host = bridge_policy.final_url_hostname(e["final_url"]) if isinstance(e["final_url"], str) else None
    if (
        e["contract_version"] != BRIDGE_CONTRACT_VERSION
        or e["status"] != "complete"
        or e["auth_state"] != "ready"
        or e["request_id"] != request_id
        or not isinstance(e["transfer_id"], str)
        or not bridge_policy.is_zod_uuid(e["transfer_id"])
        or e["transfer_id"] != e["transfer_id"].lower()
        or not isinstance(e["file_path"], str)
        or len(e["file_path"]) > MAX_FILE_PATH
        or not e["file_path"].startswith("/")
        or "\0" in e["file_path"]
        or not isinstance(e["sha256"], str)
        or not _DIGEST.fullmatch(e["sha256"])
        or type(e["size_bytes"]) is not int
        or not 1 <= e["size_bytes"] <= MAX_PDF
        or e["content_type"] != "application/pdf"
        or not bridge_policy.is_valid_final_url(e["final_url"])
        # The Mac sends origin + path only; a query or fragment can carry session
        # or proxy state, and the answer is persisted before any route check.
        or "?" in e["final_url"]
        or "#" in e["final_url"]
        or final_host is None
        or not bridge_policy.host_matches(final_host.lower(), allowed_domains)
        or not bridge_policy.is_zod_datetime(e["expires_at"])
        or e["ack_required"] is not True
        or e["error_code"] is not None
    ):
        return None
    return BridgeDownloadResult(
        status="complete",
        auth_state="ready",
        file_path=e["file_path"],
        contract_version=e["contract_version"],
        request_id=e["request_id"],
        transfer_id=e["transfer_id"],
        sha256=e["sha256"],
        size_bytes=e["size_bytes"],
        content_type=e["content_type"],
        final_url=e["final_url"],
        expires_at=e["expires_at"],
        ack_required=True,
    )


def _failed(code: str, request_id: str | None = None) -> BridgeDownloadResult:
    status, auth_state = _ERROR_STATUS.get(code, ("failed", "unchecked"))
    return BridgeDownloadResult(status, auth_state, error_code=code, request_id=request_id)  # type: ignore[arg-type]


class SshBridge:
    """Bridge facade for ``VerifiedBridgeAcquisition`` over the SSH transport.

    ``download`` is idempotent per request ID. Its first call records a
    dispatch claim before SSH; any later call without a recorded answer asks
    ``lookup`` and dispatches again only if the row is absent and the session
    lock is free (no browser ran for it). A complete reply, a remote refusal or
    a definite lookup verdict is recorded as the answer; a transport failure,
    a timeout or any failed lookup is not.

    The whole decision and the SSH call it leads to run under the owner
    store's per-request lock, so two callers on this host never both send
    ``download`` for one request ID. ``before_dispatch`` runs inside that lock
    immediately before every ``download`` that can start a browser (the first
    dispatch and a recovery from an absent row), never before a browser-free
    recovery; it may raise to stop the dispatch.

    Tracked limit: the lock is local. Several Linux hosts sharing one Mac, or a
    late ``download`` that reaches the Mac after this host gave up on it and a
    retry saw ``absent``/``free``, can still charge a second browser run within
    the producer's budget. Closing that needs a producer-side create-only
    download (reserve the row only when none exists).
    """

    configured = True
    recovers_dispatch = True
    transient_codes = TRANSIENT

    def __init__(self, transport: SshTransport, store):
        self.transport = transport
        self.store = store

    async def download(
        self, request: BridgeDownloadRequest, before_dispatch: Callable[[], None] | None = None
    ) -> BridgeDownloadResult:
        from .worker_lease import to_thread

        return await to_thread(self.download_sync, request, before_dispatch)

    async def ack(self, request_id: str, transfer_id: str, outcome: str) -> BridgeAckResult:
        from .worker_lease import to_thread

        return await to_thread(self.ack_sync, request_id, transfer_id, outcome)

    async def cleanup(self, request_id: str, transfer_id: str) -> dict:
        from .worker_lease import to_thread

        return await to_thread(self.transport.cleanup, request_id, transfer_id)

    def answered(self, request_id: str) -> bool:
        """True once a final answer for the request is recorded (it never changes again)."""
        return self.store.dispatch_record(request_id, "answer") is not None

    # Synchronous core ------------------------------------------------------

    def download_sync(
        self, request: BridgeDownloadRequest, before_dispatch: Callable[[], None] | None = None
    ) -> BridgeDownloadResult:
        payload = bridge_request_payload(request)
        refused = bridge_policy.request_error(payload)
        rid = request.request_id
        if refused is not None or not isinstance(rid, str) or payload["timeout_ms"] != REMOTE_TIMEOUT_MS:
            return _failed(refused or "INVALID_REQUEST", rid if isinstance(rid, str) else None)
        domains = [d.lower() for d in payload["allowed_domains"]]
        payload["allowed_domains"] = domains
        with self.store.request_lock(rid):
            saved = self.store.dispatch_record(rid, "answer")
            if saved is not None:
                return self._answer(saved, rid, domains)
            if self.store.dispatch_record(rid, "claim") is None:
                if before_dispatch is not None:
                    before_dispatch()
                claim = {"request_id": rid, "nonce": str(uuid.uuid4())}
                if self.store.dispatch_record(rid, "claim", claim) == claim:
                    reply, final = self._dispatch(payload, domains)
                else:  # Another process recorded a claim first: ask, never dispatch blind.
                    reply, final = self._recover(payload, domains, before_dispatch)
            else:
                reply, final = self._recover(payload, domains, before_dispatch)
            if reply.status == "complete":
                envelope = {
                    "contract_version": reply.contract_version,
                    "request_id": reply.request_id,
                    "status": "complete",
                    "auth_state": "ready",
                    "transfer_id": reply.transfer_id,
                    "file_path": reply.file_path,
                    "sha256": reply.sha256,
                    "size_bytes": reply.size_bytes,
                    "content_type": reply.content_type,
                    "final_url": reply.final_url,
                    "expires_at": reply.expires_at,
                    "ack_required": True,
                    "error_code": None,
                }
                self.store.dispatch_record(rid, "answer", {"response": envelope})
            elif final:
                self.store.dispatch_record(rid, "answer", {"error_code": reply.error_code})
            return reply

    def _answer(self, saved: dict, rid: str, domains: list[str]) -> BridgeDownloadResult:
        if set(saved) == {"error_code"} and isinstance(saved["error_code"], str):
            return _failed(saved["error_code"], rid)
        result = parse_complete(saved.get("response"), rid, domains) if set(saved) == {"response"} else None
        if result is None:
            raise BridgeOwnershipError("STORAGE_FAILURE")
        return result

    def _dispatch(self, payload: dict, domains: list[str]) -> tuple[BridgeDownloadResult, bool]:
        """One ``download``; returns the reply and whether it is the request's final answer."""
        rid = payload["request_id"]
        try:
            envelope = self.transport.download(payload)
        except SshTransportError as exc:
            if exc.code in TRANSIENT:
                return _failed(exc.code, rid), False
            if exc.code in POLICY_REFUSALS:
                return _failed(exc.code, rid), True
            return _failed(exc.code, rid), self._launched(payload)
        result = parse_complete(envelope, rid, domains)
        return (result, True) if result is not None else (_failed(BRIDGE_RESPONSE_INVALID, rid), False)

    def _launched(self, payload: dict) -> bool:
        """After a download error: whether it may follow a browser launch (then it is final).

        A failure before any launch (a cold capability probe, missing auth, an
        unresolved destination) leaves no row, or a reserved/writing row with no
        dispatch charged: it is not final, and the next call re-dispatches through
        ``_recover`` (lookup, the caller's fresh preflight, the per-request lock).
        """
        try:
            row = self.transport.lookup(payload)
        except SshTransportError as exc:
            # Expired is final; otherwise nothing is known yet and ``_recover``
            # classifies the row on the next call (it never dispatches blind).
            return exc.code == "TRANSFER_EXPIRED"
        if row["state"] == "absent":
            return False
        if row["state"] in ("reserved", "writing"):
            return not (row["session_lock"] == "held" or _never_launched(row))
        return False  # staged, expired or acknowledged: ``_recover`` answers it next.

    def _recover(
        self, payload: dict, domains: list[str], before_dispatch: Callable[[], None] | None
    ) -> tuple[BridgeDownloadResult, bool]:
        rid = payload["request_id"]
        try:
            row = self.transport.lookup(payload)
        except SshTransportError as exc:
            if exc.code == "TRANSFER_EXPIRED":
                # The producer refuses any replay of a row past expires_at that it
                # has not retired yet: the same final answer as state "expired".
                return _failed("TRANSFER_EXPIRED", rid), True
            # Nothing is known about the row (a lost reply, a busy or briefly
            # failing producer store): never a final answer.
            return _failed(exc.code, rid), False
        state = row["state"]
        if state == "staged":
            result = parse_complete(row["response"], rid, domains)
            return (result, True) if result is not None else (_failed(BRIDGE_RESPONSE_INVALID, rid), False)
        if state == "absent":
            # No row: no browser ran for this request. Dispatch only while no
            # other process holds the session, and only after the caller's
            # pre-dispatch check (a fresh DOI preflight) passes.
            if row["session_lock"] == "free":
                if before_dispatch is not None:
                    before_dispatch()
                return self._dispatch(payload, domains)
            return _failed("TRANSFER_NOT_READY", rid), False
        if state in ("reserved", "writing"):
            if row["session_lock"] == "held":
                return _failed("TRANSFER_NOT_READY", rid), False
            if _never_launched(row):
                # A failure before any browser launch: like an absent row.
                if before_dispatch is not None:
                    before_dispatch()
                return self._dispatch(payload, domains)
            return _failed(DISPATCH_UNCERTAIN, rid), True
        if state == "expired":
            return _failed("TRANSFER_EXPIRED", rid), True
        # accepted or rejected without a recorded answer: another consumer acknowledged it.
        return _failed("ACK_CONFLICT", rid), True

    def ack_sync(self, request_id: str, transfer_id: str, outcome: str) -> BridgeAckResult:
        if outcome != "accepted":
            return BridgeAckResult("failed", error_code="INVALID_REQUEST")
        try:
            intent, receipt = self.store.proof(request_id, transfer_id)
        except BridgeOwnershipError as exc:
            return BridgeAckResult("failed", error_code=exc.code)
        try:
            reply = self.transport.ack(request_id, transfer_id, intent, receipt)
        except SshTransportError as exc:
            return BridgeAckResult("failed", error_code=exc.code)
        return BridgeAckResult("acknowledged", request_id, transfer_id, "accepted", reply["already_acknowledged"])
