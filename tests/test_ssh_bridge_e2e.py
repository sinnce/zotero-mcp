"""Offline end-to-end: verified institutional DOI over the v2.1 SSH framed transport.

A fake ``ssh`` on PATH emulates the Mac program (journal, session lock, browser
budget, framed fetch, ACK proof check, cleanup); a file-backed fake Zotero is
the library. Each acquisition runs in a child process so a kill point is a
real SIGKILL (no ``finally`` runs). No network, no real SSH, no live Zotero.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pymupdf = pytest.importorskip("pymupdf")

HERE = Path(__file__).resolve().parent / "e2e_ssh"
DOI = "10.1109/5.58356"
TITLE = "Backpropagation through time: what it does and how to do it"
CITATION = {"journal": "Proceedings of the IEEE", "year": 1990, "volume": 78, "issue": 10}
LANDING = "https://ieeexplore.ieee.org/document/58356"
FINAL = "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp"
POLICY = "ab" * 32
SSH_HOST = "pkb-mac"
SSH_COMMAND = "/opt/homebrew/bin/bun /Users/owner/.local/share/pkb/bridge/remote-transfer.js"


def ieee_pdf(doi: str = DOI) -> bytes:
    with pymupdf.open() as doc:
        for number in range(3):
            doc.new_page().insert_text((72, 72), f"{TITLE} - synthetic page {number + 1}")
        doc.set_metadata(
            {
                "title": TITLE,
                "subject": "Proceedings of the IEEE;1990;78;10;" + doi,
                "author": "Synthetic Fixture",
            }
        )
        return doc.tobytes(no_new_id=True)


class Lab:
    def __init__(self, root: Path):
        self.root = root
        self.owner = root / "owner"
        self.mac = root / "mac"
        self.bin = root / "bin"
        self.profiles = root / "profiles"
        self.zotero = root / "zotero.json"
        for folder in (self.owner, self.mac, self.bin, self.profiles, root / "locks", root / "tmp"):
            folder.mkdir(mode=0o700)
        self.body = ieee_pdf()
        (self.mac / "publisher.pdf").write_bytes(self.body)
        (self.mac / "remote-transfer.json").write_text(
            json.dumps(
                {
                    "profile_id": "pkb-mac",
                    "owner_store_id": "linux-owner",
                    "policy_sha256": POLICY,
                    "sessions": ["institution"],
                    "publisher_pdf": str(self.mac / "publisher.pdf"),
                    "final_url": FINAL + "?tp=&arnumber=58356&ref=c3ludGhldGlj",
                    "ttl_s": 900,
                }
            )
        )
        self.fake_ssh({})

    def fake_ssh(self, environ: dict):
        """The client runs ssh with a minimal environment: the fake Mac's settings live in the wrapper."""
        ssh = self.bin / "ssh"
        exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in sorted(environ.items()) if k.startswith("FAKE_"))
        ssh.write_text(f'#!/bin/sh\n{exports}exec "{sys.executable}" -I "{HERE / "fake_mac_bridge.py"}" "$@"\n')
        ssh.chmod(0o755)

    def profile(self, job: str) -> Path:
        path = self.profiles / (job + ".json")
        expiry = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "route": "publisher_direct",
                    "doi": DOI,
                    "title": TITLE,
                    "job_id": job,
                    "session_name": "institution",
                    "rights_reference": "owner-ieee-subscription",
                    "expires_at": expiry,
                    "transfer_policy_sha256": POLICY,
                    "entitlement_basis": "publisher_displayed_institution",
                    "landing_url": LANDING,
                    "expected_final_url": FINAL,
                    "allowed_hosts": ["ieeexplore.ieee.org"],
                    "subject_citation": CITATION,
                }
            )
        )
        path.chmod(0o600)
        return path

    def run(self, job: str, *, kill: str | None = None, env: dict | None = None):
        environ = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("ZOTERO_", "BRIDGE_", "FAKE_", "E2E_")) and k != "OPENROUTER_API_KEY"
        }
        environ |= {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "TMPDIR": str(self.root / "tmp"),
            "ZOTERO_MCP_LOCK_DIR": str(self.root / "locks"),
            "ZOTERO_BRIDGE_TRANSFER_MODE": "ssh",
            "ZOTERO_BRIDGE_TRANSFER_OWNER_ROOT": str(self.owner),
            "ZOTERO_BRIDGE_TRANSFER_PROFILE_ID": "pkb-mac",
            "ZOTERO_BRIDGE_TRANSFER_OWNER_STORE_ID": "linux-owner",
            "ZOTERO_BRIDGE_TRANSFER_POLICY_SHA256": POLICY,
            "ZOTERO_BRIDGE_SSH_HOST": SSH_HOST,
            "ZOTERO_BRIDGE_SSH_COMMAND": SSH_COMMAND,
            "ZOTERO_BRIDGE_SSH_DOWNLOAD_DEADLINE_S": "6",
            "ZOTERO_VERIFIED_INSTITUTIONAL_PROFILE": str(self.profiles / (job + ".json")),
            "ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS": "ieeexplore.ieee.org",
            "FAKE_SSH_HOST": SSH_HOST,
            "FAKE_SSH_COMMAND": SSH_COMMAND,
            "FAKE_MAC_HOME": str(self.mac),
            "FAKE_ZOTERO_STATE": str(self.zotero),
            "E2E_KILL_MARKER": str(self.root / "killed"),
        }
        if kill:
            environ["E2E_KILL"] = kill
        environ |= getattr(self, "env", {}) | (env or {})
        self.fake_ssh(environ)
        args = json.dumps({"doi": DOI, "session": "institution", "job_id": job})
        proc = subprocess.run(
            [sys.executable, str(HERE / "run_flow.py"), args],
            env=environ,
            capture_output=True,
            timeout=180,
        )
        lines = proc.stdout.decode().strip().splitlines()
        return proc.returncode, (json.loads(lines[-1]) if lines and proc.returncode == 0 else None)

    def faults(self, **faults):
        (self.mac / "faults.json").write_text(json.dumps(faults))

    def calls(self):
        path = self.mac / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def invocations(self):
        """Every start of the fake ssh, recorded before any validation."""
        path = self.mac / "invocations.jsonl"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def journal(self):
        return json.loads((self.mac / "journal.json").read_text())

    def zotero_summary(self):
        sys.path.insert(0, str(HERE))
        try:
            from fake_zotero import FakeZotero
        finally:
            sys.path.remove(str(HERE))
        return FakeZotero(self.zotero).summary(DOI)


def _outcome(attempt):
    code, result = attempt
    if code == -9:
        return "killed"
    assert code == 0 and result is not None, attempt
    return "complete" if result["status"] == "complete" else result.get("error_code")


def _until_complete(lab, job, first, expect):
    """Retry until complete; every attempt's outcome must follow ``expect`` exactly.

    ``expect`` lists outcomes in order ("killed", "complete" or an error code); a
    trailing ``+`` allows one or more repeats of that outcome (polling).
    """
    attempts = [first]
    while _outcome(attempts[-1]) != "complete":
        assert len(attempts) <= 12, attempts
        if _outcome(attempts[-1]) == "TRANSFER_NOT_READY":
            time.sleep(1)  # the Mac write still holds the session; poll, never re-dispatch
        attempts.append(lab.run(job))
    outcomes = [_outcome(a) for a in attempts]
    pattern = "".join(f"(?:{re.escape(e[:-1])},)+" if e.endswith("+") else f"{re.escape(e)}," for e in expect)
    assert re.fullmatch(pattern, "".join(o + "," for o in outcomes)), (outcomes, expect)
    return attempts


# Kill points (design 4, "Recovery"): where the first attempt dies or fails, and the
# exact outcome of every attempt until the job completes.
SCENARIOS = {
    "none": dict(expect=["complete"]),
    "R0_browser_prelaunch_failure": dict(
        faults={"browser_prelaunch_failure": 1}, expect=["CAPABILITY_UNAVAILABLE", "complete"]
    ),
    "R1_download_reply_lost": dict(faults={"download_hang_after_stage": 1}, expect=["TIMEOUT", "complete"]),
    "R1_channel_lost_while_mac_still_writing": dict(
        faults={"download_detach_while_writing": 1},
        env={"FAKE_MAC_WRITE_DELAY_S": "9"},
        expect=["TIMEOUT", "TRANSFER_NOT_READY+", "complete"],
    ),
    "R2_killed_mid_fetch": dict(kill="mid_fetch", expect=["killed", "complete"]),
    "R2_channel_drop_mid_fetch": dict(faults={"fetch_truncate": 1}, expect=["BRIDGE_UNREACHABLE", "complete"]),
    "R3_killed_before_receipt_link": dict(kill="link:before:receipt", expect=["killed", "complete"]),
    "R3_killed_after_receipt_publication": dict(kill="link:after:receipt", expect=["killed", "complete"]),
    "R4_killed_before_ack": dict(kill="before_ack", expect=["killed", "complete"]),
    "R5_ack_reply_lost": dict(faults={"ack_lost_reply": 1}, expect=["BRIDGE_UNREACHABLE", "complete"]),
    "R6_killed_after_zotero_parent_item": dict(
        kill="zotero:after_create_journalArticle", expect=["killed", "complete"]
    ),
    "R6_killed_after_zotero_upload": dict(kill="zotero:after_upload", expect=["killed", "complete"]),
    "R6_killed_after_zotero_provenance_note": dict(kill="zotero:after_create_note", expect=["killed", "complete"]),
    "R7_killed_after_zotero_attachment_item": dict(
        kill="zotero:after_create_attachment", expect=["killed", "complete"]
    ),
}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_institutional_doi_is_stored_exactly_once_across_kill_points(tmp_path, scenario):
    lab = Lab(tmp_path)
    spec = SCENARIOS[scenario]
    lab.faults(**spec.get("faults", {}))
    job = str(uuid.uuid4())
    lab.profile(job)

    lab.env = spec.get("env", {})
    first = lab.run(job, kill=spec.get("kill"))
    if spec.get("kill"):
        assert first[0] == -9, first  # the child really died at the kill point
    attempts = _until_complete(lab, job, first, spec["expect"])
    done = attempts[-1][1]
    sha = hashlib.sha256(lab.body).hexdigest()

    # The second run of the same job is a pure replay: no SSH invocation at all, no write.
    calls_before = len(lab.calls())
    invocations_before = lab.invocations()
    writes_before = len(lab.zotero_summary()["writes"])
    assert lab.run(job) == (0, done)
    assert lab.invocations() == invocations_before
    assert len(lab.zotero_summary()["writes"]) == writes_before

    # A new job for the same DOI stops at the Zotero preflight: 0 SSH calls.
    other = str(uuid.uuid4())
    lab.profile(other)
    code, dup = lab.run(other)
    assert code == 0 and dup["status"] == "duplicate", dup
    assert dup["zotero_preflight"]["sha256"] == sha
    assert dup["zotero_preflight"]["provenance_note_key"] == done["library_receipt"]["zotero_provenance_note_key"]
    assert lab.invocations() == invocations_before and len(lab.calls()) == calls_before

    # Exactly once: 1 item, 1 PDF (the verified bytes, deterministic name), 1 provenance note.
    zot = lab.zotero_summary()
    assert (zot["parents"], zot["pdfs"], zot["notes"]) == (1, 1, 1), zot
    assert zot["pdf_sha256"] == [sha] and zot["filenames"] == ["10.1109_5.58356.pdf"]
    receipt = done["library_receipt"]
    assert receipt["sha256"] == sha and receipt["size_bytes"] == len(lab.body)

    # Mac side: one browser run, one accepted ACK transition, no second dispatch.
    journal = lab.journal()
    assert len(journal) == 1
    (row,) = journal.values()
    assert row["dispatches"] == 1 and row["accepted_transitions"] == 1 and row["state"] == "accepted"
    assert sum(1 for c in lab.calls() if c.get("browser_run")) == 1
    acks = [c for c in lab.calls() if c["action"] == "ack"]
    assert [c["already"] for c in acks] == ([False, True] if scenario == "R5_ack_reply_lost" else [False])

    # Linux owner: one object, one intent, one receipt; no orphan partials or temp files.
    assert sorted(os.listdir(lab.owner / "partial")) == []
    assert os.listdir(lab.owner / "ingest") == []  # the deterministic-name copy is gone
    assert len(os.listdir(lab.owner / "objects")) == 1
    assert len(os.listdir(lab.owner / "intents")) == len(os.listdir(lab.owner / "receipts")) == 1
    # (Third-party libraries may leave their own dotfiles in TMPDIR.)
    assert [n for n in os.listdir(tmp_path / "tmp") if n.startswith("zotero-mcp-")] == []
    assert done["provenance"]["route"] == "publisher_direct"
    assert done["provenance"]["final_url_host"] == "ieeexplore.ieee.org"
    assert FINAL not in json.dumps(done)

    if scenario == "none":
        # After expiry, a replay cleans the named transfer once; nothing else changes.
        late = {"E2E_CLOCK_OFFSET_S": "1800", "FAKE_MAC_CLOCK_OFFSET_S": "1800"}
        assert lab.run(job, env=late) == (0, done)
        assert lab.run(job, env=late) == (0, done)
        cleanups = [c for c in lab.calls() if c["action"] == "cleanup"]
        assert len(cleanups) == 1 and cleanups[0]["removed"] == 1
        assert cleanups[0]["transfer_id"] == row["transfer_id"]


def test_fetch_after_expiry_fails_closed_without_redispatch(tmp_path):
    lab = Lab(tmp_path)
    job = str(uuid.uuid4())
    lab.profile(job)
    first = lab.run(job, kill="mid_fetch")
    assert first[0] == -9
    late = {"FAKE_MAC_CLOCK_OFFSET_S": "1800", "E2E_CLOCK_OFFSET_S": "1800"}
    code, result = lab.run(job, env=late)
    assert code == 0 and result == {"status": "failed", "error_code": "TRANSFER_EXPIRED"}
    assert sorted(os.listdir(lab.owner / "partial")) == []
    assert sum(1 for c in lab.calls() if c.get("browser_run")) == 1
    assert lab.zotero_summary()["writes"] == []


def test_disallowed_host_is_refused_before_any_ssh_call(tmp_path):
    lab = Lab(tmp_path)
    job = str(uuid.uuid4())
    lab.profile(job)
    code, result = lab.run(job, env={"ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS": "www.nature.com"})
    assert (code, result) == (0, {"status": "failed", "error_code": "INSTITUTIONAL_ROUTE_UNVERIFIED"})
    assert lab.invocations() == 0 and lab.calls() == [] and lab.zotero_summary()["writes"] == []


def test_wrong_article_is_quarantined_acknowledged_and_replayed_without_ssh(tmp_path):
    """F2: the Mac stages a different article. One browser run, ownership ACKed, nothing in Zotero."""
    lab = Lab(tmp_path)
    (lab.mac / "publisher.pdf").write_bytes(ieee_pdf(doi="10.1109/5.99999"))
    job = str(uuid.uuid4())
    lab.profile(job)
    failed = {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    assert lab.run(job) == (0, failed)
    (row,) = lab.journal().values()
    assert row["dispatches"] == 1 and row["state"] == "accepted" and row["accepted_transitions"] == 1
    assert [c["action"] for c in lab.calls()] == ["download", "fetch", "ack"]
    invocations = lab.invocations()
    assert lab.run(job) == (0, failed)
    assert lab.invocations() == invocations  # the terminal verdict replays with no SSH call
    assert lab.zotero_summary()["writes"] == []
    assert os.listdir(lab.owner / "objects") == [] and len(os.listdir(lab.owner / "quarantine")) == 1
    assert os.listdir(lab.owner / "partial") == [] and not (lab.owner / "ingest").exists()
    # After expiry a replay removes the wrong article's stage on the Mac, once.
    stage = lab.mac / "producer" / "stage" / (row["transfer_id"] + ".pdf")
    assert stage.exists()
    late = {"E2E_CLOCK_OFFSET_S": "1800", "FAKE_MAC_CLOCK_OFFSET_S": "1800"}
    assert lab.run(job, env=late) == (0, failed)
    cleanups = [c for c in lab.calls() if c["action"] == "cleanup"]
    assert len(cleanups) == 1 and cleanups[0]["removed"] == 1 and not stage.exists()
    invocations = lab.invocations()
    assert lab.run(job, env=late) == (0, failed)
    assert lab.invocations() == invocations


def _browser_runs(lab):
    return sum(1 for c in lab.calls() if c.get("browser_run"))


def test_a_browser_failure_after_launch_stays_final_with_one_run(tmp_path):
    lab = Lab(tmp_path)
    lab.faults(browser_no_pdf=1)
    job = str(uuid.uuid4())
    lab.profile(job)
    failed = (0, {"status": "failed", "error_code": "NO_PDF"})
    assert lab.run(job) == failed
    (row,) = lab.journal().values()
    assert row["state"] == "writing" and row["dispatches"] == 1 and _browser_runs(lab) == 1
    invocations = lab.invocations()
    assert lab.run(job) == failed
    assert lab.invocations() == invocations and _browser_runs(lab) == 1  # recorded: no second run
    assert lab.zotero_summary()["writes"] == []


def test_a_prelaunch_failure_retried_after_expiry_is_final_without_a_browser_run(tmp_path):
    """The producer refuses any replay of the row past expires_at: the job id ends there."""
    lab = Lab(tmp_path)
    lab.faults(browser_prelaunch_failure=1)
    job = str(uuid.uuid4())
    lab.profile(job)
    assert lab.run(job) == (0, {"status": "failed", "error_code": "CAPABILITY_UNAVAILABLE"})
    (row,) = lab.journal().values()
    assert row["state"] == "writing" and row["dispatches"] == 0
    late = {"E2E_CLOCK_OFFSET_S": "1800", "FAKE_MAC_CLOCK_OFFSET_S": "1800"}
    expired = (0, {"status": "failed", "error_code": "TRANSFER_EXPIRED"})
    assert lab.run(job, env=late) == expired
    invocations = lab.invocations()
    assert lab.run(job, env=late) == expired and lab.invocations() == invocations
    assert _browser_runs(lab) == 0 and lab.zotero_summary()["writes"] == []


def test_a_lost_reply_replayed_after_expiry_is_final_and_costs_no_more_ssh(tmp_path):
    """emu finding 2: lookup on an expired, not yet retired row is TRANSFER_EXPIRED, recorded once."""
    lab = Lab(tmp_path)
    lab.faults(download_hang_after_stage=1)
    job = str(uuid.uuid4())
    lab.profile(job)
    assert lab.run(job)[1]["error_code"] == "TIMEOUT"
    late = {"E2E_CLOCK_OFFSET_S": "1800", "FAKE_MAC_CLOCK_OFFSET_S": "1800"}
    expired = (0, {"status": "failed", "error_code": "TRANSFER_EXPIRED"})
    assert lab.run(job, env=late) == expired
    invocations = lab.invocations()
    assert lab.run(job, env=late) == expired and lab.invocations() == invocations
    assert _browser_runs(lab) == 1


@pytest.mark.parametrize(
    "message",
    [
        {"action": "health", "extra": 1},
        {"action": "fetch", "request_id": str(uuid.uuid4()), "transfer_id": str(uuid.uuid4()), "extra": 1},
        {"action": "cleanup", "request_id": str(uuid.uuid4()), "transfer_id": str(uuid.uuid4()), "extra": 1},
        {"action": "ack", "request_id": str(uuid.uuid4()), "transfer_id": str(uuid.uuid4()), "outcome": "accepted"},
    ],
    ids=["health_extra", "fetch_extra", "cleanup_extra", "ack_missing_proof"],
)
def test_the_emulator_refuses_unknown_or_missing_keys_like_the_strict_schema(tmp_path, message):
    lab = Lab(tmp_path)
    lab.fake_ssh({"FAKE_MAC_HOME": str(lab.mac), "FAKE_SSH_HOST": SSH_HOST, "FAKE_SSH_COMMAND": SSH_COMMAND})
    argv = [str(lab.bin / "ssh"), "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", SSH_HOST, SSH_COMMAND]
    proc = subprocess.run(argv, input=json.dumps(message).encode(), capture_output=True, timeout=30)
    reply = json.loads(proc.stdout.decode().splitlines()[0])
    assert proc.returncode == 1 and reply["ok"] is False and reply["error_code"] == "INVALID_REQUEST"
    assert reply["action"] is None and reply["request_id"] is None


@pytest.mark.parametrize(
    "late,final",
    [("stage", "complete"), ("no_pdf", "RECOVERY_REQUIRED")],
    ids=["late_run_stages", "late_run_finds_no_pdf"],
)
def test_a_late_download_after_a_prelaunch_retry_never_causes_a_second_browser_run(tmp_path, late, final):
    """Review delta4 P1: a pre-launch failure; the retry's download times out locally while its
    remote process survives; Linux recovers (lookup: writing, free, 0) and re-dispatches; the
    late process launches in between. One request id, one browser run (MAX_DOWNLOAD_ATTEMPTS 1)."""
    lab = Lab(tmp_path)
    faults = {"browser_prelaunch_failure": 1, "download_late_retry": 1}
    if late == "no_pdf":
        faults["browser_no_pdf"] = 1
    lab.faults(**faults)
    job = str(uuid.uuid4())
    lab.profile(job)
    assert _outcome(lab.run(job)) == "CAPABILITY_UNAVAILABLE"  # no launch, not final
    assert _outcome(lab.run(job)) == "TIMEOUT"  # the retry's download outlives its SSH call
    assert _outcome(lab.run(job)) == final  # recovery re-dispatches after the late launch
    (row,) = lab.journal().values()
    assert row["dispatches"] == 1 and _browser_runs(lab) == 1
    if late == "stage":
        # The recovery's own download came after the late launch: it replayed that stage.
        assert [c for c in lab.calls() if c["action"] == "download"][-1] == dict(
            action="download", request_id=row["request_id"], replay=True
        )
    late_calls = [c for c in lab.calls() if c["action"] == "late_download"]
    assert late_calls == ([] if late == "stage" else [dict(late_calls[0], error_code="NO_PDF")])
    invocations = lab.invocations()
    replay = lab.run(job)
    assert _outcome(replay) == final and lab.invocations() == invocations  # recorded: no SSH
    assert _browser_runs(lab) == 1
    zot = lab.zotero_summary()
    assert zot["pdfs"] == (1 if final == "complete" else 0)
