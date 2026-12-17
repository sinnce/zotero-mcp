"""Offline stand-in for ``ssh <mac> <remote-transfer.js>`` (v2.1 SSH framed transport).

Installed on PATH as ``ssh`` by the tests. It checks the argv the Linux client
must use, then emulates the Mac program's wire protocol and state machine from
``contracts/browser-bridge/bridge-contract.md`` "v2.1 SSH framed transport":
one JSON request on stdin; one JSON reply line (plus raw bytes after a fetch
header); exit 0/1. All state lives on disk under ``FAKE_MAC_HOME`` so separate
calls (and killed calls) see one journal. Faults are consumed from
``faults.json`` one at a time. Stdlib only; no network.
"""

from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

TRANSPORT = "pkb-bridge-ssh/2.1"
HOME = os.environ["FAKE_MAC_HOME"]
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")


def path(*parts):
    return os.path.join(HOME, *parts)


def now():
    return datetime.now(timezone.utc) + timedelta(seconds=float(os.environ.get("FAKE_MAC_CLOCK_OFFSET_S", "0")))


def iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical(record):
    # Same bytes as JSON.stringify(record, Object.keys(record).sort()) for flat records.
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def out(data: bytes):
    os.write(1, data)


class Fail(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def log(entry):
    with open(path("calls.jsonl"), "a") as handle:
        handle.write(json.dumps(entry) + "\n")


def fault(name):
    """Consume one occurrence of a configured fault."""
    with open(path("faults.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path("faults.json")) as handle:
                faults = json.load(handle)
        except FileNotFoundError:
            return False
        if faults.get(name, 0) <= 0:
            return False
        faults[name] -= 1
        with open(path("faults.json"), "w") as handle:
            json.dump(faults, handle)
        return True


class Gate:
    """The producer's journal gate: one reader/writer of journal.json at a time."""

    def __enter__(self):
        self.lock = open(path("gate.lock"), "a")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        try:
            with open(path("journal.json")) as handle:
                self.journal = json.load(handle)
        except FileNotFoundError:
            self.journal = {}
        return self.journal

    def __exit__(self, *exc):
        if exc[0] is None:
            tmp = path("journal.json.tmp")
            with open(tmp, "w") as handle:
                json.dump(self.journal, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path("journal.json"))
        self.lock.close()


def session_lock(name, *, hold=False):
    """flock LOCK_NB on session-<name>.lock. Returns the open handle (held) or None (busy)."""
    handle = open(path(f"session-{name}.lock"), "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    if not hold:
        handle.close()
    return handle


def fingerprint(request):
    return hashlib.sha256(canonical(request)).hexdigest()


def config():
    with open(path("remote-transfer.json")) as handle:
        return json.load(handle)


def parse_request(value, cfg):
    keys = {
        "contract_version",
        "request_id",
        "doi",
        "candidate_url",
        "session_name",
        "expected_artifact",
        "timeout_ms",
        "allowed_domains",
    }
    if not isinstance(value, dict) or set(value) != keys or not UUID.fullmatch(str(value.get("request_id"))):
        raise Fail("INVALID_REQUEST")
    if value["timeout_ms"] != 60000 or value["contract_version"] != "2.0.0":
        raise Fail("INVALID_REQUEST")
    if value["session_name"] not in cfg["sessions"]:
        raise Fail("SESSION_UNKNOWN")
    return value


def envelope(row, cfg):
    return {
        "contract_version": "2.0.0",
        "request_id": row["request_id"],
        "status": "complete",
        "auth_state": "ready",
        "transfer_id": row["transfer_id"],
        "file_path": path("producer", "stage", row["transfer_id"] + ".pdf"),
        "sha256": row["sha256"],
        "size_bytes": row["size_bytes"],
        "content_type": "application/pdf",
        # origin + pathname only: the producer drops the query.
        "final_url": cfg["final_url"].split("?")[0],
        "expires_at": row["expires_at"],
        "ack_required": True,
        "error_code": None,
    }


def stage_path(row):
    return path("producer", "stage", row["transfer_id"] + ".pdf")


def download(request, cfg):
    rid = request["request_id"]
    with Gate() as journal:
        row = journal.get(rid)
        if row and row["request_sha256"] != fingerprint(request):
            raise Fail("INVALID_REQUEST")
        if row and (row["state"] == "expired" or iso(now()) >= row["expires_at"]):
            # store.lookup -> replay(): any existing row past expires_at is refused.
            raise Fail("TRANSFER_EXPIRED")
        if row and row["state"] == "staged":
            log({"action": "download", "request_id": rid, "replay": True})
            return envelope(row, cfg)
    if row and row["state"] == "writing" and fault("download_late_retry"):
        # A retry download whose SSH call the Linux deadline ends while its remote process
        # survives (own session) and only later reaches the session lock. The fake
        # holds it until the next lookup has been answered from the journal, then
        # runs it to the end before that lookup reply is sent (see ``lookup``).
        open(path("late-pending"), "w").close()
        if os.fork() == 0:
            os.setsid()
            devnull = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(devnull, fd)
            for _ in range(600):
                if os.path.exists(path("late-go")):
                    break
                time.sleep(0.05)
            try:
                download(request, cfg)
            except Fail as exc:
                log({"action": "late_download", "request_id": rid, "error_code": exc.code})
            open(path("late-done"), "w").close()
            os._exit(0)
        time.sleep(60)  # no reply; the Linux deadline kills this process group
    held = session_lock(request["session_name"], hold=True)
    if held is None:
        raise Fail("SESSION_BUSY")
    with Gate() as journal:
        row = journal.get(rid)
        # MAX_DOWNLOAD_ATTEMPTS = 1 (PKB #73): one browser run per request id.
        if row and row["state"] in ("reserved", "writing") and row["dispatches"] >= 1:
            raise Fail("RECOVERY_REQUIRED")
        if row and row["state"] not in ("reserved", "writing"):
            raise Fail("ACK_CONFLICT")
        if row is None:
            row = journal[rid] = {
                "request_id": rid,
                "transfer_id": str(uuid.uuid4()),
                "request_sha256": fingerprint(request),
                "state": "reserved",
                "attempt": 0,
                "dispatches": 0,
                "sha256": None,
                "size_bytes": None,
                "expires_at": iso(now() + timedelta(seconds=cfg["ttl_s"])),
                "receipt_sha256": None,
                "accepted_transitions": 0,
            }
        row["attempt"] += 1
        row["state"] = "writing"
    if fault("browser_prelaunch_failure"):
        # browserPrecheck / readiness refusal: returned before beforeLaunch, so no
        # dispatch is charged; the row stays writing and the session lock is released.
        log({"action": "download", "request_id": rid, "replay": False, "browser_run": False})
        raise Fail("CAPABILITY_UNAVAILABLE")
    with Gate() as journal:
        journal[rid]["dispatches"] += 1  # chargeDispatch: durable, immediately before the launch
    log({"action": "download", "request_id": rid, "replay": False, "browser_run": True})
    if fault("browser_no_pdf"):
        # The browser ran and found no PDF: the charge stays, the row stays writing.
        raise Fail("NO_PDF")
    if fault("download_detach_while_writing"):
        # The SSH channel dies while the browser still runs. The real program
        # ignores SIGHUP and keeps the session lock until the write ends; here
        # a detached child (own session, inherited lock) finishes the write.
        if os.fork() == 0:
            os.setsid()
            devnull = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(devnull, fd)
            time.sleep(float(os.environ.get("FAKE_MAC_WRITE_DELAY_S", "3")))
            stage(rid, row, cfg)
            os._exit(0)
        time.sleep(60)  # no reply; the Linux deadline kills this process group
    stage(rid, row, cfg)
    if fault("download_hang_after_stage"):
        # No bounded reply: the Linux client must apply its own deadline.
        time.sleep(60)
    with Gate() as journal:
        return envelope(journal[rid], cfg)


def stage(rid, row, cfg):
    # "Browser": the publisher bytes are written to the stage.
    os.makedirs(path("producer", "stage"), exist_ok=True)
    shutil.copyfile(cfg["publisher_pdf"], stage_path(row))
    with open(stage_path(row), "rb") as handle:
        body = handle.read()
    with Gate() as journal:
        row = journal[rid]
        row.update(state="staged", sha256=hashlib.sha256(body).hexdigest(), size_bytes=len(body))


def lookup(request, cfg):
    rid = request["request_id"]
    with Gate() as journal:
        row = journal.get(rid)
    log({"action": "lookup", "request_id": rid, "state": row["state"] if row else "absent"})
    if row is None:
        free = session_lock(request["session_name"]) is not None
        return {"request_id": rid, "state": "absent", "session_lock": "free" if free else "held"}
    if row["request_sha256"] != fingerprint(request):
        raise Fail("INVALID_REQUEST")
    state = row["state"]
    if state in ("staged", "reserved", "writing") and iso(now()) >= row["expires_at"]:
        # replay() refuses a row past expires_at that cleanup has not retired yet.
        raise Fail("TRANSFER_EXPIRED")
    reply = {
        "request_id": rid,
        "transfer_id": row["transfer_id"],
        "attempt": row["attempt"],
        "dispatches": row["dispatches"],
        "state": state,
    }
    if state in ("reserved", "writing"):
        reply["session_lock"] = "free" if session_lock(request["session_name"]) is not None else "held"
    if state == "staged":
        reply["response"] = envelope(row, cfg)
    if os.path.exists(path("late-pending")):
        # The late download launches now: after this reply was read from the journal,
        # before Linux receives it (the review's interleaving, made deterministic).
        os.unlink(path("late-pending"))
        open(path("late-go"), "w").close()
        for _ in range(600):
            if os.path.exists(path("late-done")):
                break
            time.sleep(0.05)
    return reply


def fetch(rid, tid):
    with Gate() as journal:
        row = journal.get(rid)
        if not row or row["transfer_id"] != tid:
            raise Fail("TRANSFER_NOT_FOUND")
        if row["state"] == "expired" or iso(now()) >= row["expires_at"]:
            raise Fail("TRANSFER_EXPIRED")
        if row["state"] in ("accepted", "rejected"):
            raise Fail("ACK_CONFLICT")
        if row["state"] != "staged":
            raise Fail("TRANSFER_NOT_READY")
        with open(stage_path(row), "rb") as handle:
            body = handle.read()
        if not body.startswith(b"%PDF-") or hashlib.sha256(body).hexdigest() != row["sha256"]:
            raise Fail("STORAGE_FAILURE")
    log({"action": "fetch", "request_id": rid, "transfer_id": tid})
    header = {
        "ok": True,
        "action": "fetch",
        "request_id": rid,
        "transfer_id": tid,
        "sha256": row["sha256"],
        "size_bytes": len(body),
        "expires_at": row["expires_at"],
        "state": "staged",
    }
    out((json.dumps({"transport": TRANSPORT, **header}) + "\n").encode())
    if fault("fetch_truncate"):
        out(body[: len(body) // 2])
        os._exit(255)  # the channel drops mid-stream
    out(body)


def b64(value):
    if not isinstance(value, str) or not 4 <= len(value) <= 8192:
        raise Fail("INVALID_REQUEST")
    try:
        raw = base64.b64decode(value, validate=True)
    except binascii.Error:
        raise Fail("INVALID_REQUEST") from None
    if base64.b64encode(raw).decode() != value:
        raise Fail("INVALID_REQUEST")
    return raw


def check_proof(row, cfg, intent, receipt):
    """``RemoteReceiptVerifier.check``: the proof must be the canonical records of this row."""
    common = {
        "version": 1,
        "profile_id": cfg["profile_id"],
        "owner_store_id": cfg["owner_store_id"],
        "request_id": row["request_id"],
        "transfer_id": row["transfer_id"],
        "sha256": row["sha256"],
        "size_bytes": row["size_bytes"],
    }
    try:
        admitted = json.loads(intent.decode()).get("admitted_at")
    except (ValueError, UnicodeDecodeError, AttributeError):
        raise Fail("RECEIPT_MISMATCH") from None
    ok = (
        0 < len(intent) <= 4096
        and 0 < len(receipt) <= 4096
        and isinstance(admitted, str)
        and TIME.fullmatch(admitted)
        and admitted < row["expires_at"]
        and intent
        == canonical({**common, "kind": "adoption_intent", "admitted_at": admitted, "expires_at": row["expires_at"]})
        and receipt == canonical({**common, "kind": "owned_pdf", "intent_sha256": hashlib.sha256(intent).hexdigest()})
    )
    if not ok:
        raise Fail("RECEIPT_MISMATCH")


def ack(data, cfg):
    rid, tid = data["request_id"], data["transfer_id"]
    if data.get("outcome") != "accepted":
        raise Fail("INVALID_REQUEST")
    intent, receipt = b64(data.get("intent_bytes")), b64(data.get("receipt_bytes"))
    record_path = path("owner", "remote-receipts", tid + ".json")
    with Gate() as journal:
        row = journal.get(rid)
        if not row or row["transfer_id"] != tid:
            raise Fail("TRANSFER_NOT_FOUND")
        if row["sha256"] is None:
            raise Fail("TRANSFER_NOT_READY")
        check_proof(row, cfg, intent, receipt)
        record = canonical(
            {
                "version": 1,
                "kind": "remote_receipt",
                "profile_id": cfg["profile_id"],
                "owner_store_id": cfg["owner_store_id"],
                "request_id": rid,
                "transfer_id": tid,
                "intent_b64": base64.b64encode(intent).decode(),
                "receipt_b64": base64.b64encode(receipt).decode(),
            }
        )
        terminal = row["state"] in ("accepted", "rejected")
        if terminal:
            with open(record_path, "rb") as handle:
                if handle.read() != record or row["receipt_sha256"] != hashlib.sha256(receipt).hexdigest():
                    raise Fail("STORAGE_FAILURE")
        else:
            if row["state"] != "staged":
                raise Fail("TRANSFER_EXPIRED" if row["state"] == "expired" else "STORAGE_FAILURE")
            os.makedirs(os.path.dirname(record_path), exist_ok=True)
            if os.path.exists(record_path):
                with open(record_path, "rb") as handle:
                    if handle.read() != record:
                        raise Fail("RECEIPT_MISMATCH")
            else:
                with open(record_path, "wb") as handle:
                    handle.write(record)
            row.update(state="accepted", receipt_sha256=hashlib.sha256(receipt).hexdigest())
            row["accepted_transitions"] += 1
    log({"action": "ack", "request_id": rid, "transfer_id": tid, "already": terminal})
    if fault("ack_lost_reply"):
        os._exit(255)  # committed; the reply never reaches Linux
    return {
        "contract_version": "2.0.0",
        "request_id": rid,
        "transfer_id": tid,
        "status": "acknowledged",
        "outcome": "accepted",
        "already_acknowledged": terminal,
    }


def cleanup(rid, tid):
    with Gate() as journal:
        row = journal.get(rid)
        if not row or row["transfer_id"] != tid:
            raise Fail("TRANSFER_NOT_FOUND")
        counts = {"removed": 0, "quarantined": 0, "preserved": 0, "expired": 0}
        terminal = row["state"] in ("accepted", "rejected", "expired")
        current = iso(now())
        if not terminal:
            grace = iso(
                datetime.strptime(row["expires_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
                + timedelta(hours=24)
            )
            if current < grace:
                raise Fail("ACK_REQUIRED")
            row["state"] = "expired"
            counts["expired"] += 1
        if current < row["expires_at"]:
            counts["preserved"] += 1
        elif os.path.exists(stage_path(row)):
            os.unlink(stage_path(row))
            counts["removed"] += 1
    log({"action": "cleanup", "request_id": rid, "transfer_id": tid, **counts})
    return {"request_id": rid, "transfer_id": tid, "state": row["state"], **counts}


def main():
    argv = sys.argv[1:]
    # Every invocation is recorded at entry, before argv or request validation,
    # so "zero SSH calls" also covers calls the program would have refused.
    with open(path("invocations.jsonl"), "a") as handle:
        handle.write(json.dumps({"pid": os.getpid(), "argc": len(argv)}) + "\n")
    expected_tail = ["--", os.environ["FAKE_SSH_HOST"], os.environ["FAKE_SSH_COMMAND"]]
    if argv[:4] != ["-T", "-o", "BatchMode=yes", "-o"] or argv[-3:] != expected_tail or argv.count("--") != 1:
        sys.stderr.write("fake ssh: unexpected argv\n")
        sys.exit(255)
    raw = sys.stdin.buffer.read(65537)
    action = None
    request_id = None
    try:
        if len(raw) > 65536:
            raise Fail("REQUEST_TOO_LARGE")
        try:
            data = json.loads(raw.decode())
        except (ValueError, UnicodeDecodeError):
            raise Fail("INVALID_JSON") from None
        if not isinstance(data, dict) or data.get("action") not in (
            "health",
            "download",
            "lookup",
            "fetch",
            "ack",
            "cleanup",
        ):
            raise Fail("INVALID_REQUEST")
        action = data["action"]
        cfg = config()
        if action in ("download", "lookup"):
            if set(data) != {"action", "request"}:
                raise Fail("INVALID_REQUEST")
            request = parse_request(data["request"], cfg)
            request_id = request["request_id"]
            result = download(request, cfg) if action == "download" else None
            if action == "download":
                reply = {"ok": True, "action": action, "request_id": request_id, "response": result}
            else:
                reply = {"ok": True, "action": action, **lookup(request, cfg)}
        elif action == "health":
            if set(data) != {"action"}:
                action = None
                raise Fail("INVALID_REQUEST")
            reply = {"ok": True, "action": action, "ready": True, "max_bytes": 10485760, "timeout_ms": 60000}
        else:
            # z.strictObject per action: an unknown or missing key is INVALID_REQUEST.
            keys = {"action", "request_id", "transfer_id"}
            if action == "ack":
                keys |= {"outcome", "intent_bytes", "receipt_bytes"}
            if set(data) != keys:
                action = None
                raise Fail("INVALID_REQUEST")
            request_id = data.get("request_id")
            tid = data.get("transfer_id")
            if not UUID.fullmatch(str(request_id)) or not UUID.fullmatch(str(tid)):
                action = request_id = None
                raise Fail("INVALID_REQUEST")
            if action == "fetch":
                fetch(request_id, tid)
                return 0
            reply = {"ok": True, "action": action, **(ack(data, cfg) if action == "ack" else cleanup(request_id, tid))}
        out((json.dumps({"transport": TRANSPORT, **reply}) + "\n").encode())
        return 0
    except Fail as exc:
        line = {
            "transport": TRANSPORT,
            "ok": False,
            "action": action,
            "request_id": request_id,
            "error_code": exc.code,
            "message": exc.code,
        }
        out((json.dumps(line) + "\n").encode())
        return 1


if __name__ == "__main__":
    sys.exit(main())
