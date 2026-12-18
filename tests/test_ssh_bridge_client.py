"""SSH framed transport client, its recovery rules, and the remote owner store."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import make_pdf

from zotero_mcp.acquisition.bridge_client import BridgeDownloadRequest
from zotero_mcp.acquisition.bridge_ownership import BridgeOwnershipError, _bytes
from zotero_mcp.acquisition.remote_ownership import RemoteOwnershipStore, canonical
from zotero_mcp.acquisition.ssh_bridge_client import (
    DISPATCH_UNCERTAIN,
    POLICY_REFUSALS,
    SshBridge,
    SshConfig,
    SshTransport,
    SshTransportError,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
POLICY = "cd" * 32
PDF = make_pdf("ssh client fixture", pages=2)
SHA = hashlib.sha256(PDF).hexdigest()


# Canonical bytes ------------------------------------------------------------------


def test_canonical_matches_mac_vectors():
    """Vectors produced by running the Mac ``canonical()`` with bun (tests/fixtures/remote_canonical_vectors.ts)."""
    vectors = json.loads((FIXTURES / "remote_canonical_vectors.json").read_text())["vectors"]
    for vector in vectors:
        assert canonical(vector["record"]) == base64.b64decode(vector["canonical_b64"])
        assert _bytes(vector["record"]) == base64.b64decode(vector["canonical_b64"])
    intent, receipt = vectors[0], vectors[1]
    assert receipt["record"]["intent_sha256"] == hashlib.sha256(base64.b64decode(intent["canonical_b64"])).hexdigest()
    # ensure_ascii=True reproduces the Mac bytes only while every value is ASCII.
    ascii_only = json.dumps(vectors[3]["record"], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert ascii_only.encode() != base64.b64decode(vectors[3]["canonical_b64"])
    with pytest.raises(BridgeOwnershipError):
        canonical({"nested": {"a": 1}})


@pytest.mark.skipif(
    not os.environ.get("PKB_MAC_BRIDGE_WORKTREE") or not shutil.which("bun"),
    reason="set PKB_MAC_BRIDGE_WORKTREE to a paper-knowledge-graph checkout and install bun",
)
def test_canonical_vectors_regenerate_from_mac_source():
    out = subprocess.run(
        ["bun", str(FIXTURES / "remote_canonical_vectors.ts"), os.environ["PKB_MAC_BRIDGE_WORKTREE"]],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    assert json.loads(out) == json.loads((FIXTURES / "remote_canonical_vectors.json").read_text())


# Configuration and argv ------------------------------------------------------------


def test_argv_is_fixed_and_request_data_never_reaches_it():
    config = SshConfig("pkb-mac", "/opt/homebrew/bin/bun /x/remote-transfer.js")
    assert config.argv() == [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=2",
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
        "pkb-mac",
        "/opt/homebrew/bin/bun /x/remote-transfer.js",
    ]


@pytest.mark.parametrize(
    "host,command",
    [
        ("-oProxyCommand=sh", "/bin/true"),
        ("mac host", "/bin/true"),
        ("", "/bin/true"),
        ("mac", ""),
        ("mac", "/bin/true\nrm -rf /"),
        ("mac", "/bin/true\x00"),
    ],
)
def test_unsafe_host_or_command_is_refused(host, command):
    with pytest.raises(BridgeOwnershipError):
        SshConfig(host, command)


# Framed reader against a scripted ssh -----------------------------------------------

SCRIPT = r"""
import json, os, sys, time
open(os.environ["SCRIPT_ARGV"], "w").write(json.dumps(sys.argv[1:]))
open(os.environ["SCRIPT_ARGV"] + ".env", "w").write(json.dumps(dict(os.environ)))
plan = json.load(open(os.environ["SCRIPT_PLAN"]))
if plan.get("sleep_before_stdin"):
    time.sleep(plan["sleep_before_stdin"])  # a remote that never drains its stdin
stdin = sys.stdin.buffer.read()
open(os.environ["SCRIPT_STDIN"], "wb").write(stdin)
if plan.get("sleep"):
    time.sleep(plan["sleep"])
data = open(plan["out"], "rb").read()
while data:
    data = data[os.write(1, data):]
sys.exit(plan["code"])
"""


@pytest.fixture
def scripted(tmp_path, monkeypatch):
    script = tmp_path / "ssh_script.py"
    script.write_text(SCRIPT)
    ssh = tmp_path / "ssh"
    # ssh runs with a minimal environment, so the script's own settings live in the wrapper.
    names = {"SCRIPT_ARGV": "argv.json", "SCRIPT_STDIN": "stdin.json", "SCRIPT_PLAN": "plan.json"}
    exports = "".join(f'export {key}="{tmp_path / name}"\n' for key, name in names.items())
    ssh.write_text(f'#!/bin/sh\n{exports}exec "{sys.executable}" -I "{script}" "$@"\n')
    ssh.chmod(0o755)

    def make(out: bytes, code: int, sleep: float = 0, deadline: float = 10, sleep_before_stdin: float = 0):
        (tmp_path / "out.bin").write_bytes(out)
        plan = {"out": str(tmp_path / "out.bin"), "code": code, "sleep": sleep}
        plan["sleep_before_stdin"] = sleep_before_stdin
        (tmp_path / "plan.json").write_text(json.dumps(plan))
        config = SshConfig("pkb-mac", "remote-transfer", ssh=str(ssh), fetch_deadline=deadline, call_deadline=deadline)
        return SshTransport(config)

    return make, tmp_path


ROW = {
    "request_id": str(uuid.uuid4()),
    "transfer_id": str(uuid.uuid4()),
    "sha256": SHA,
    "size_bytes": len(PDF),
    "expires_at": "2099-01-01T00:00:00.000Z",
}


def header(**change):
    value = {"transport": "pkb-bridge-ssh/2.1", "ok": True, "action": "fetch", **ROW, "state": "staged"} | change
    return (json.dumps(value) + "\n").encode()


def test_fetch_streams_exact_bytes_and_sends_request_on_stdin_only(scripted):
    make, tmp = scripted
    received = []
    make(header() + PDF, 0).fetch(ROW, received.append)
    assert b"".join(received) == PDF
    argv = json.loads((tmp / "argv.json").read_text())
    assert argv[-3:] == ["--", "pkb-mac", "remote-transfer"] and ROW["request_id"] not in json.dumps(argv)
    assert json.loads((tmp / "stdin.json").read_bytes()) == {
        "action": "fetch",
        "request_id": ROW["request_id"],
        "transfer_id": ROW["transfer_id"],
    }


def test_ssh_gets_a_minimal_environment_without_api_keys_or_bridge_tokens(scripted, monkeypatch):
    for key in ("OPENROUTER_API_KEY", "ZOTERO_API_KEY", "ZOTERO_BRIDGE_TOKEN", "BRIDGE_AUTH_TOKEN"):
        monkeypatch.setenv(key, "sentinel-" + key)
    monkeypatch.setenv("HOME", "/home/fixture")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/fixture/agent.sock")
    make, tmp = scripted
    make(header() + PDF, 0).fetch(ROW, lambda chunk: None)
    env = json.loads((tmp / "argv.json.env").read_text())
    assert env["LANG"] == "C" and env["HOME"] == "/home/fixture" and env["SSH_AUTH_SOCK"] == "/run/fixture/agent.sock"
    assert not [value for value in env.values() if "sentinel-" in value]
    assert not [key for key in env if key.startswith(("ZOTERO_", "BRIDGE_", "OPENROUTER"))]


@pytest.mark.parametrize(
    "out,code,error",
    [
        (b"[" * 60000 + b"\n", 0, "BRIDGE_RESPONSE_INVALID"),  # within 64 KiB, nested past the recursion limit
        (header() + PDF[:100], 255, "BRIDGE_UNREACHABLE"),  # channel dropped mid-stream
        (header() + PDF[:100], 0, "BRIDGE_RESPONSE_INVALID"),  # remote ended early
        (header() + PDF + b"x", 0, "BRIDGE_RESPONSE_INVALID"),  # bytes beyond the declared size
        (header(sha256="0" * 64) + PDF, 0, "ARTIFACT_UNVERIFIABLE"),  # header disagrees with the row
        (header(size_bytes=len(PDF) + 1) + PDF, 0, "ARTIFACT_UNVERIFIABLE"),
        (header(state="accepted") + PDF, 0, "ARTIFACT_UNVERIFIABLE"),
        (b"{" * 70000, 0, "BRIDGE_RESPONSE_INVALID"),  # no line within 64 KiB
        (b"", 255, "BRIDGE_UNREACHABLE"),
        (b"not json\n", 0, "BRIDGE_RESPONSE_INVALID"),
        (header(transport="other") + PDF, 0, "BRIDGE_RESPONSE_INVALID"),
    ],
)
def test_fetch_refuses_broken_frames(scripted, out, code, error):
    make, _ = scripted
    received = []
    with pytest.raises(SshTransportError) as caught:
        make(out, code).fetch(ROW, received.append)
    assert caught.value.code == error
    if error == "ARTIFACT_UNVERIFIABLE":
        assert received == []  # no body byte is written before the header matches


def error_line(code, action="fetch", exit_code=1):
    line = {
        "transport": "pkb-bridge-ssh/2.1",
        "ok": False,
        "action": action,
        "request_id": ROW["request_id"],
        "error_code": code,
        "message": "x",
    }
    return (json.dumps(line) + "\n").encode(), exit_code


@pytest.mark.parametrize("code", ["TRANSFER_EXPIRED", "ACK_CONFLICT", "RECOVERY_REQUIRED", "RECEIPT_MISMATCH"])
def test_remote_error_codes_pass_through(scripted, code):
    make, _ = scripted
    with pytest.raises(SshTransportError) as caught:
        make(*error_line(code)).fetch(ROW, lambda chunk: None)
    assert caught.value.code == code


def test_error_line_needs_exit_1_and_a_known_code(scripted):
    make, _ = scripted
    for out, code in (error_line("TRANSFER_EXPIRED", exit_code=0), error_line("MADE_UP")):
        with pytest.raises(SshTransportError) as caught:
            make(out, code).fetch(ROW, lambda chunk: None)
        assert caught.value.code == "BRIDGE_RESPONSE_INVALID"


def test_own_deadline_kills_a_silent_remote(scripted):
    make, _ = scripted
    started = time.monotonic()
    with pytest.raises(SshTransportError) as caught:
        make(header(), 0, sleep=30, deadline=1).fetch(ROW, lambda chunk: None)
    assert caught.value.code == "TIMEOUT" and time.monotonic() - started < 8


def test_one_deadline_covers_a_request_the_remote_never_reads(scripted, monkeypatch):
    """stdin and stdout share the deadline: a full stdin pipe cannot block past it."""
    import fcntl

    make, _ = scripted
    real = subprocess.Popen

    def small_pipe(*args, **kwargs):
        proc = real(*args, **kwargs)
        fcntl.fcntl(proc.stdin.fileno(), 1031, 4096)  # F_SETPIPE_SZ: a 4 KiB pipe, like a slow channel
        return proc

    monkeypatch.setattr(subprocess, "Popen", small_pipe)
    transport = make(b"", 0, sleep_before_stdin=30, deadline=0.5)
    payload = {"action": "lookup", "request": {"pad": "x" * 30000}}  # valid size, far above the pipe
    started = time.monotonic()
    with pytest.raises(SshTransportError) as caught:
        transport.exchange(payload, 0.5)
    elapsed = time.monotonic() - started
    assert caught.value.code == "TIMEOUT" and elapsed < 2.5, elapsed


def test_a_large_request_is_written_in_full_through_a_small_pipe(scripted, monkeypatch):
    import fcntl

    make, tmp = scripted
    real = subprocess.Popen

    def small_pipe(*args, **kwargs):
        proc = real(*args, **kwargs)
        fcntl.fcntl(proc.stdin.fileno(), 1031, 4096)
        return proc

    monkeypatch.setattr(subprocess, "Popen", small_pipe)
    reply = {"transport": "pkb-bridge-ssh/2.1", "ok": True, "action": "lookup", "request_id": "r", "state": "absent"}
    transport = make((json.dumps(reply) + "\n").encode(), 0, sleep_before_stdin=0.3, deadline=10)
    payload = {"action": "lookup", "request": {"pad": "y" * 50000}}
    assert transport.exchange(payload, 10)["state"] == "absent"
    assert json.loads((tmp / "stdin.json").read_bytes()) == payload


# Recovery rules (SshBridge) with an in-process transport ------------------------------


class Transport:
    """Scripted ``SshTransport`` stand-in: download/lookup replies are queued per test."""

    def __init__(self):
        self.calls = []
        self.downloads = []
        self.lookups = []

    def download(self, payload):
        self.calls.append("download")
        reply = self.downloads.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply(payload)

    def lookup(self, payload):
        self.calls.append("lookup")
        reply = self.lookups.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply(payload)


def complete(payload, transfer=ROW["transfer_id"]):
    return {
        "contract_version": "2.0.0",
        "request_id": payload["request_id"],
        "status": "complete",
        "auth_state": "ready",
        "transfer_id": transfer,
        "file_path": f"/Users/owner/.local/share/pkb/bridge/producer/stage/{transfer}.pdf",
        "sha256": SHA,
        "size_bytes": len(PDF),
        "content_type": "application/pdf",
        "final_url": "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp",
        "expires_at": "2099-01-01T00:00:00.000Z",
        "ack_required": True,
        "error_code": None,
    }


@pytest.fixture
def owner(tmp_path):
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    return root


def bridge_for(owner, transport, fetch=None, now=None):
    store = RemoteOwnershipStore(owner, "pkb-mac", "linux-owner", policy_sha256=POLICY, fetch=fetch, now=now)
    return SshBridge(transport, store), store


def request():
    return BridgeDownloadRequest(
        "10.1109/5.58356",
        "https://ieeexplore.ieee.org/document/58356",
        "institution",
        allowed_domains=["ieeexplore.ieee.org"],
    )


def test_first_call_dispatches_and_a_recorded_answer_is_replayed_without_ssh(owner):
    transport = Transport()
    transport.downloads.append(complete)
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).status == "complete"
    assert bridge.download_sync(req).transfer_id == ROW["transfer_id"]
    assert transport.calls == ["download"]


@pytest.mark.parametrize(
    "row,result,calls",
    [
        ({"state": "staged"}, "complete", ["download", "lookup"]),
        ({"state": "absent", "session_lock": "free"}, "complete", ["download", "lookup", "download"]),
        ({"state": "absent", "session_lock": "held"}, "TRANSFER_NOT_READY", ["download", "lookup"]),
        ({"state": "writing", "session_lock": "held"}, "TRANSFER_NOT_READY", ["download", "lookup"]),
        ({"state": "reserved", "session_lock": "free"}, DISPATCH_UNCERTAIN, ["download", "lookup"]),
        ({"state": "writing", "session_lock": "free"}, DISPATCH_UNCERTAIN, ["download", "lookup"]),
        ({"state": "expired"}, "TRANSFER_EXPIRED", ["download", "lookup"]),
        ({"state": "accepted"}, "ACK_CONFLICT", ["download", "lookup"]),
    ],
)
def test_lost_reply_is_resolved_by_lookup_never_by_a_blind_redispatch(owner, row, result, calls):
    transport = Transport()
    transport.downloads += [SshTransportError("TIMEOUT"), complete]

    def lookup(payload):
        reply = {"request_id": payload["request_id"], **row}
        if row["state"] == "staged":
            reply["response"] = complete(payload)
        return reply

    transport.lookups.append(lookup)
    bridge, _ = bridge_for(owner, transport)
    req = request()
    first = bridge.download_sync(req)
    assert first.error_code == "TIMEOUT"
    second = bridge.download_sync(req)
    assert (second.status if result == "complete" else second.error_code) == result
    assert transport.calls == calls


def row_reply(state, session_lock="free", **extra):
    return lambda p: {"request_id": p["request_id"], "state": state, "session_lock": session_lock, **extra}


@pytest.mark.parametrize("code", ["RECOVERY_REQUIRED", "ACCESS_DENIED", "AUTH_MISSING", "NO_PDF"])
def test_a_refusal_after_a_browser_launch_is_recorded_and_never_retried(owner, code):
    transport = Transport()
    transport.downloads.append(SshTransportError(code))
    transport.lookups.append(row_reply("writing", attempt=1, dispatches=1))  # the browser ran
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == code
    assert bridge.download_sync(req).error_code == code
    assert transport.calls == ["download", "lookup"]


@pytest.mark.parametrize("code", sorted(POLICY_REFUSALS))
def test_a_deterministic_policy_refusal_is_final_without_a_lookup(owner, code):
    transport = Transport()
    transport.downloads.append(SshTransportError(code))
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == code
    assert bridge.download_sync(req).error_code == code
    assert transport.calls == ["download"]


@pytest.mark.parametrize(
    "row",
    [
        row_reply("absent"),
        row_reply("writing", attempt=1, dispatches=0),
        row_reply("reserved", attempt=0, dispatches=0),
    ],
    ids=["absent", "writing_never_launched", "reserved_never_launched"],
)
@pytest.mark.parametrize("code", ["CAPABILITY_UNAVAILABLE", "AUTH_MISSING", "DESTINATION_UNRESOLVED"])
def test_a_failure_before_any_browser_launch_is_retried_once_through_the_preflight(owner, code, row):
    """emu finding 1: a pre-launch Mac failure must not burn the job id."""
    transport = Transport()
    transport.downloads += [SshTransportError(code), complete]
    transport.lookups += [row, row]
    bridge, store = bridge_for(owner, transport)
    req = request()
    hooks = []
    assert bridge.download_sync(req, before_dispatch=lambda: hooks.append("preflight")).error_code == code
    assert store.dispatch_record(req.request_id, "answer") is None and hooks == ["preflight"]
    assert bridge.download_sync(req, before_dispatch=lambda: hooks.append("preflight")).status == "complete"
    assert hooks == ["preflight", "preflight"]  # the re-dispatch ran a fresh preflight first
    assert transport.calls == ["download", "lookup", "lookup", "download"]


@pytest.mark.parametrize(
    "row",
    [
        row_reply("writing", attempt=1),  # no dispatches field
        row_reply("writing", attempt=1, dispatches=False),  # JSON false is not 0
        row_reply("writing", attempt=1, dispatches="0"),
        row_reply("writing", attempt=1, dispatches=2),
    ],
    ids=["missing", "false", "string", "two"],
)
def test_an_uncertain_dispatch_count_is_never_re_dispatched(owner, row):
    transport = Transport()
    transport.downloads.append(SshTransportError("CAPABILITY_UNAVAILABLE"))
    transport.lookups.append(row)
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "CAPABILITY_UNAVAILABLE"
    assert bridge.download_sync(req).error_code == "CAPABILITY_UNAVAILABLE"  # recorded, final
    assert transport.calls == ["download", "lookup"]


def test_a_held_session_or_a_failed_lookup_after_a_download_error_decides_on_the_next_call(owner):
    transport = Transport()
    transport.downloads += [SshTransportError("CAPABILITY_UNAVAILABLE")]
    transport.lookups += [
        row_reply("writing", "held", attempt=1, dispatches=0),
        SshTransportError("BRIDGE_UNREACHABLE"),
        row_reply("writing", attempt=1, dispatches=1),
    ]
    bridge, store = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "CAPABILITY_UNAVAILABLE"
    assert store.dispatch_record(req.request_id, "answer") is None
    assert bridge.download_sync(req).error_code == "BRIDGE_UNREACHABLE"  # the lookup failed: not final
    assert bridge.download_sync(req).error_code == DISPATCH_UNCERTAIN  # the browser ran: final
    assert transport.calls == ["download", "lookup", "lookup", "lookup"]


def test_a_download_error_with_a_staged_row_is_not_final_and_the_stage_is_recovered(owner):
    """A staged row after an error reply: never recorded as the error; the next call adopts the stage."""
    transport = Transport()
    transport.downloads.append(SshTransportError("INTERNAL_ERROR"))
    staged_row = lambda p: {"request_id": p["request_id"], "state": "staged", "response": complete(p)}  # noqa: E731
    transport.lookups += [staged_row, staged_row]
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "INTERNAL_ERROR"
    assert bridge.download_sync(req).status == "complete"
    assert transport.calls == ["download", "lookup", "lookup"]  # no second download


def test_an_expired_row_on_lookup_is_final(owner):
    """emu finding 2: a lookup on an expired, not yet retired row is the TRANSFER_EXPIRED error line."""
    transport = Transport()
    transport.downloads.append(SshTransportError("TIMEOUT"))
    transport.lookups.append(SshTransportError("TRANSFER_EXPIRED"))
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "TIMEOUT"
    assert bridge.download_sync(req).error_code == "TRANSFER_EXPIRED"
    assert bridge.download_sync(req).error_code == "TRANSFER_EXPIRED"
    assert transport.calls == ["download", "lookup"]  # recorded: no SSH call on later replays


def test_session_busy_is_not_recorded_and_retries_through_lookup(owner):
    transport = Transport()
    transport.downloads += [SshTransportError("SESSION_BUSY"), complete]
    transport.lookups.append(lambda p: {"request_id": p["request_id"], "state": "absent", "session_lock": "free"})
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "SESSION_BUSY"
    assert bridge.download_sync(req).status == "complete"
    assert transport.calls == ["download", "lookup", "download"]


def test_two_callers_on_one_host_never_both_send_download(owner):
    """Review P1 interleaving: caller A's download is slow to reach the Mac; caller B
    (another process: its own store object) must not see A's claim, ask lookup, read
    absent/free and send a second download for the same request."""
    import threading

    entered, release = threading.Event(), threading.Event()
    transport = Transport()

    def slow_then_lost(payload):
        entered.set()
        assert release.wait(10)
        raise SshTransportError("TIMEOUT")  # the browser ran and failed before staging; no reply

    transport.downloads.append(slow_then_lost)
    transport.lookups.append(lambda p: {"request_id": p["request_id"], "state": "absent", "session_lock": "free"})
    bridge_a, _ = bridge_for(owner, transport)
    bridge_b, _ = bridge_for(owner, transport)
    req = request()
    outcome = {}
    thread = threading.Thread(target=lambda: outcome.setdefault("a", bridge_a.download_sync(req)))
    thread.start()
    assert entered.wait(10)
    hooks = []
    with pytest.raises(BridgeOwnershipError) as caught:
        bridge_b.download_sync(req, before_dispatch=lambda: hooks.append("b"))
    assert caught.value.code == "BRIDGE_REQUEST_BUSY"
    assert transport.calls == ["download"] and hooks == []
    release.set()
    thread.join(10)
    assert outcome["a"].error_code == "TIMEOUT"
    # After A, B asks lookup; the Mac row shows A's failed run, so B never re-drives the browser.
    transport.lookups[:] = [lambda p: {"request_id": p["request_id"], "state": "writing", "session_lock": "free"}]
    assert bridge_b.download_sync(req).error_code == DISPATCH_UNCERTAIN
    assert transport.calls == ["download", "lookup"]


def test_the_pre_dispatch_hook_runs_before_every_browser_dispatch_only(owner):
    transport = Transport()
    transport.downloads += [SshTransportError("SESSION_BUSY"), complete]
    transport.lookups.append(lambda p: {"request_id": p["request_id"], "state": "absent", "session_lock": "free"})
    bridge, _ = bridge_for(owner, transport)
    req = request()
    hooks = []

    def hook():
        hooks.append(list(transport.calls))

    assert bridge.download_sync(req, before_dispatch=hook).error_code == "SESSION_BUSY"
    assert bridge.download_sync(req, before_dispatch=hook).status == "complete"
    assert hooks == [[], ["download", "lookup"]]  # before the first download and before the re-dispatch
    assert bridge.download_sync(req, before_dispatch=hook).status == "complete" and len(hooks) == 2

    def refuse():
        raise RuntimeError("stop")

    other = request()
    with pytest.raises(RuntimeError):
        bridge.download_sync(other, before_dispatch=refuse)
    assert transport.calls == ["download", "lookup", "download"]


def test_a_failed_lookup_is_not_cached(owner):
    transport = Transport()
    transport.downloads.append(SshTransportError("TIMEOUT"))
    transport.lookups += [
        SshTransportError("STORAGE_FAILURE"),
        lambda p: {"request_id": p["request_id"], "state": "staged", "response": complete(p)},
    ]
    bridge, _ = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "TIMEOUT"
    assert bridge.download_sync(req).error_code == "STORAGE_FAILURE"
    assert bridge.download_sync(req).status == "complete"
    assert transport.calls == ["download", "lookup", "lookup"]


def test_request_with_another_timeout_is_refused_before_ssh(owner):
    transport = Transport()
    bridge, _ = bridge_for(owner, transport)
    req = request()
    req.timeout_ms = 30000
    assert bridge.download_sync(req).error_code == "INVALID_REQUEST" and transport.calls == []


@pytest.mark.parametrize(
    "change",
    [
        {"final_url": "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?token=secret"},
        {"final_url": "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?"},
        {"final_url": "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp#session"},
        {"file_path": "/" + "a" * 1100 + "/" + ROW["transfer_id"] + ".pdf"},
    ],
    ids=["query", "empty_query", "fragment", "long_file_path"],
)
def test_a_reply_with_url_state_or_an_oversized_path_is_never_persisted(owner, change):
    transport = Transport()
    transport.downloads.append(lambda payload: complete(payload) | change)
    bridge, store = bridge_for(owner, transport)
    req = request()
    assert bridge.download_sync(req).error_code == "BRIDGE_RESPONSE_INVALID"
    assert store.dispatch_record(req.request_id, "answer") is None  # not the request's answer
    saved = [(owner / "requests" / n).read_text() for n in os.listdir(owner / "requests")]
    assert not [text for text in saved if "secret" in text or "session" in text or "a" * 1100 in text]


# Remote owner store ------------------------------------------------------------------


def staged(owner, body=PDF, now=None):
    transport = Transport()
    transport.downloads.append(complete)
    chunks = {"calls": 0}

    def fetch(row, write):
        chunks["calls"] += 1
        for start in range(0, len(body), 4096):
            write(body[start : start + 4096])
        return {}

    bridge, store = bridge_for(owner, transport, fetch=fetch, now=now)
    result = bridge.download_sync(request())
    return store, result, chunks


def test_adoption_order_and_proof_are_the_canonical_mac_records(owner):
    store, result, chunks = staged(owner)
    assert store.resume_if_admitted(result.request_id) is None  # no intent yet: nothing owned
    receipt = store.adopt(result)
    assert Path(receipt.object_path).read_bytes() == PDF and chunks["calls"] == 1
    intent, proof = store.proof(result.request_id, result.transfer_id)
    admitted = json.loads(intent)["admitted_at"]
    common = {
        "version": 1,
        "profile_id": "pkb-mac",
        "owner_store_id": "linux-owner",
        "request_id": result.request_id,
        "transfer_id": result.transfer_id,
        "sha256": SHA,
        "size_bytes": len(PDF),
    }
    assert intent == canonical(
        common | {"kind": "adoption_intent", "admitted_at": admitted, "expires_at": result.expires_at}
    )
    assert proof == canonical(common | {"kind": "owned_pdf", "intent_sha256": hashlib.sha256(intent).hexdigest()})
    assert receipt.receipt_sha256 == hashlib.sha256(proof).hexdigest()
    # Resume needs no fetch and reports the same receipt.
    assert store.resume_if_admitted(result.request_id) == receipt and chunks["calls"] == 1
    assert os.listdir(owner / "partial") == []


@pytest.mark.parametrize(
    "body,code",
    [
        (b"<html>" + PDF[6:], "INVALID_ARTIFACT"),
        (PDF[:-1] + b"X", "ARTIFACT_HASH_MISMATCH"),
        (PDF[:-10], "ARTIFACT_SIZE_MISMATCH"),
        (PDF + b"tail", "ARTIFACT_SIZE_MISMATCH"),
    ],
)
def test_bad_fetched_bytes_never_become_an_owned_object(owner, body, code):
    store, result, _ = staged(owner, body=body)
    with pytest.raises(BridgeOwnershipError) as caught:
        store.adopt(result)
    assert caught.value.code == code
    assert os.listdir(owner / "partial") == [] and os.listdir(owner / "objects") == []
    assert os.listdir(owner / "receipts") == []


KILL_AT_LINK = r"""
import json, os, signal, sys
from pathlib import Path
from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult
from zotero_mcp.acquisition.remote_ownership import RemoteOwnershipStore

args = json.loads(sys.argv[1])
real = os.link


def link(src, dst, **kwargs):
    hit = src == args["temp"]
    if hit and args["when"] == "before":
        os.kill(os.getpid(), signal.SIGKILL)
    real(src, dst, **kwargs)
    if hit and args["when"] == "after":
        os.kill(os.getpid(), signal.SIGKILL)


os.link = link
body = Path(args["body"]).read_bytes()


def fetch(row, write):
    write(body)
    return {}


store = RemoteOwnershipStore(Path(args["owner"]), "pkb-mac", "linux-owner", policy_sha256=args["policy"], fetch=fetch)
store.adopt(BridgeDownloadResult(**args["result"]))
"""


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("record", ["row", "intent", "pdf", "receipt"])
def test_a_kill_on_either_side_of_a_publish_link_is_recovered(owner, tmp_path, record, when):
    """SIGKILL around ``os.link`` of each owner record (row, intent, object, receipt=R3); no ``finally`` runs."""
    import dataclasses

    store, result, _ = staged(owner)
    body = tmp_path / "body.pdf"
    body.write_bytes(PDF)
    temp = (result.request_id if record == "row" else result.transfer_id) + f".{record}.part"
    args = {
        "temp": temp,
        "when": when,
        "owner": str(owner),
        "policy": POLICY,
        "body": str(body),
        "result": dataclasses.asdict(result),
    }
    child = subprocess.run([sys.executable, "-c", KILL_AT_LINK, json.dumps(args)], capture_output=True, timeout=60)
    assert child.returncode == -9, child.stderr.decode()[-2000:]
    assert temp in os.listdir(owner / "partial")  # the killed publish left its temp behind
    if record == "row":
        linked = (owner / "rows" / (result.request_id + ".json")).exists()
        assert linked == (when == "after")
    receipt = store.adopt(result)
    assert Path(receipt.object_path).read_bytes() == PDF
    assert store.resume_if_admitted(result.request_id) == receipt
    assert os.listdir(owner / "partial") == []
    for folder in ("rows", "intents", "receipts", "objects"):
        names = os.listdir(owner / folder)
        assert len(names) == 1 and os.stat(owner / folder / names[0]).st_nlink == 1


@pytest.mark.parametrize("fail_at", [1, 2], ids=["after_rename", "after_first_directory_sync"])
def test_quarantine_replay_syncs_both_directories_after_an_interrupted_rename(owner, monkeypatch, fail_at):
    store, result, _ = staged(owner)
    store.adopt(result)
    real_fsync, real_rename = os.fsync, os.rename
    state = {"renamed": False, "after": 0}

    def rename(*args, **kwargs):
        real_rename(*args, **kwargs)
        state["renamed"] = True

    def failing_fsync(fd):
        if state["renamed"]:
            state["after"] += 1
            if state["after"] == fail_at:
                raise OSError("interrupted")
        real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        patch.setattr(os, "fsync", failing_fsync)
        with pytest.raises(BridgeOwnershipError):
            store.quarantine(result.request_id, result.transfer_id)
    assert os.listdir(owner / "quarantine") == [result.transfer_id + ".pdf"]  # the rename happened
    synced = []

    def recording_fsync(fd):
        synced.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", recording_fsync)
        store.quarantine(result.request_id, result.transfer_id)  # the replay finds it already moved
    assert (owner / "quarantine").stat().st_ino in synced and (owner / "objects").stat().st_ino in synced
    assert os.listdir(owner / "objects") == []


def test_expired_transfer_is_never_admitted(owner):
    late = lambda: datetime(2099, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=1)  # noqa: E731
    store, result, chunks = staged(owner, now=late)
    with pytest.raises(BridgeOwnershipError) as caught:
        store.adopt(result)
    assert caught.value.code == "TRANSFER_EXPIRED" and chunks["calls"] == 0
    assert os.listdir(owner / "intents") == []


def test_a_different_transfer_for_a_pinned_request_is_refused(owner):
    store, result, _ = staged(owner)
    store.adopt(result)
    other = type(result)(**{**result.__dict__, "transfer_id": str(uuid.uuid4())})
    other.file_path = other.file_path.rsplit("/", 1)[0] + f"/{other.transfer_id}.pdf"
    with pytest.raises(BridgeOwnershipError) as caught:
        store.adopt(other)
    assert caught.value.code == "TRANSFER_NOT_FOUND"


# ZOTERO_BRIDGE_TRANSFER_MODE=ssh in the generic durable path ----------------------------


@pytest.mark.asyncio
async def test_transfer_mode_ssh_builds_remote_store_and_acknowledges_with_proof(owner, monkeypatch):
    from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient
    from zotero_mcp.acquisition.verified_bridge import VerifiedBridgeAcquisition

    transport = Transport()
    transport.downloads.append(complete)
    transport.config = SshConfig("pkb-mac", "remote-transfer")
    acks = []

    def fetch(row, write, deadline_s=None):
        write(PDF)
        return {}

    def ack(request_id, transfer_id, intent, receipt):
        acks.append((intent, receipt))
        return {"already_acknowledged": len(acks) > 1}

    transport.fetch, transport.ack = fetch, ack
    monkeypatch.setattr(SshTransport, "from_environment", classmethod(lambda cls: transport))
    for key, value in {
        "MODE": "ssh",
        "OWNER_ROOT": str(owner),
        "PROFILE_ID": "pkb-mac",
        "OWNER_STORE_ID": "linux-owner",
        "POLICY_SHA256": POLICY,
    }.items():
        monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_" + key, value)
    monkeypatch.delenv("ZOTERO_BRIDGE_TRANSFER_PRODUCER_ROOT", raising=False)

    with pytest.raises(BridgeOwnershipError) as refused:  # the generic durable path never gets SSH
        VerifiedBridgeAcquisition.from_environment(AsyncBridgeClient())
    assert refused.value.code == "SSH_ROUTE_INSTITUTIONAL_ONLY" and transport.calls == []
    acquisition = VerifiedBridgeAcquisition.from_environment(AsyncBridgeClient(), allow_ssh=True)
    assert isinstance(acquisition.bridge, SshBridge) and isinstance(acquisition.store, RemoteOwnershipStore)
    job = str(uuid.uuid4())
    first = await acquisition.acquire(job, request())
    assert first.status == "complete" and Path(first.file_path).read_bytes() == PDF
    again = await acquisition.acquire(job, request())
    assert again.file_path == first.file_path and transport.calls == ["download"]
    assert len(acks) == 2 and acks[0] == acks[1]
    assert acks[0] == acquisition.store.proof(first.request_id, first.transfer_id)


@pytest.mark.asyncio
async def test_the_generic_durable_tool_path_refuses_ssh_mode_with_bridge_variables_set(owner, tmp_path, monkeypatch):
    """Security review F1: ssh mode plus a legacy HTTP-bridge variable must not reach SshBridge."""
    from unittest.mock import AsyncMock

    from zotero_mcp.tools import acquire_paper as tool

    started = []
    monkeypatch.setattr(SshTransport, "from_environment", classmethod(lambda cls: started.append("transport")))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append("popen"))
    resolve = AsyncMock()
    monkeypatch.setattr(tool, "resolve_access", resolve)
    for key, value in {
        "MODE": "ssh",
        "OWNER_ROOT": str(owner),
        "PROFILE_ID": "pkb-mac",
        "OWNER_STORE_ID": "linux-owner",
        "POLICY_SHA256": POLICY,
    }.items():
        monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_" + key, value)
    monkeypatch.setenv("BRIDGE_SERVER_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("ZOTERO_MCP_LOCK_DIR", str(tmp_path / "locks"))
    before = sorted(p.relative_to(owner) for p in owner.rglob("*"))
    out = await tool.acquire_paper(
        "10.1109/5.58356", session_name="institution", auto_ingest=True, bridge_job_id=str(uuid.uuid4())
    )
    assert out["status"] == "failed" and out["error_code"] == "SSH_ROUTE_INSTITUTIONAL_ONLY"
    assert started == [] and not resolve.called
    assert sorted(p.relative_to(owner) for p in owner.rglob("*")) == before  # no owner-store writes


@pytest.mark.parametrize("mode", ["SSH", "http", "remote"])
def test_unknown_transfer_mode_is_refused(monkeypatch, mode):
    from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient
    from zotero_mcp.acquisition.verified_bridge import VerifiedBridgeAcquisition

    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_MODE", mode)
    with pytest.raises(BridgeOwnershipError):
        VerifiedBridgeAcquisition.from_environment(AsyncBridgeClient())


def test_a_fetch_longer_than_the_local_step_deadline_still_completes(owner, monkeypatch):
    """The object publish has the fetch deadline; the checks after it get a fresh local one."""
    from types import SimpleNamespace

    from zotero_mcp.acquisition import bridge_ownership, remote_ownership

    offset = [0.0]
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0], sleep=time.sleep)
    monkeypatch.setattr(bridge_ownership, "time", clock)
    monkeypatch.setattr(remote_ownership, "time", clock)
    transport = Transport()
    transport.downloads.append(complete)

    def slow_fetch(row, write):
        write(PDF)
        offset[0] += 40  # a 40 s transfer: inside the fetch deadline, past a 30 s step deadline
        return {}

    bridge, store = bridge_for(owner, transport, fetch=slow_fetch)
    receipt = store.adopt(bridge.download_sync(request()))
    assert Path(receipt.object_path).read_bytes() == PDF
    assert len(os.listdir(owner / "receipts")) == 1 and os.listdir(owner / "partial") == []
