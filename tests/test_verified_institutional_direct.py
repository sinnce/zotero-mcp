"""Profile v2 (publisher_direct) scope gate, final-URL rule, provenance, and verified ingest.

The SSH transport is an in-process stand-in; the library is the file-backed fake Zotero.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from zotero_mcp.acquisition import ingest as ingest_module
from zotero_mcp.acquisition import ssh_bridge_client
from zotero_mcp.acquisition import verified_institutional as mode
from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient
from zotero_mcp.acquisition.config import AcquisitionConfig, InstitutionalConfig

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e_ssh"))
from fake_zotero import FakeZotero  # noqa: E402

pymupdf = pytest.importorskip("pymupdf")

DOI = "10.1109/5.58356"
TITLE = "Backpropagation through time: what it does and how to do it"
CITATION = {"journal": "Proceedings of the IEEE", "year": 1990, "volume": 78, "issue": 10}
LANDING = "https://ieeexplore.ieee.org/document/58356"
FINAL = "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp"
POLICY = "ef" * 32


def pdf(doi=DOI):
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), TITLE)
        doc.set_metadata({"title": TITLE, "subject": "Proceedings of the IEEE;1990;78;10;" + doi})
        return doc.tobytes(no_new_id=True)


class Transport:
    """In-process Mac program: one staged transfer, framed fetch, proof-checked ACK."""

    def __init__(self, body):
        self.body = body
        self.final_url = FINAL
        self.calls = []
        self.cleanups = []
        self.download_errors = []  # queued SshTransportError codes for the next downloads
        self.lookups = []  # queued lookup replies (dict merged into the reply, or an error code)
        self.ack_errors = []  # queued SshTransportError codes for the next ACKs
        self.config = SimpleNamespace(fetch_deadline=30)
        self.transfer = str(uuid.uuid4())
        self.expires = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(timespec="milliseconds")
        self.expires = self.expires.replace("+00:00", "Z")

    def download(self, payload):
        self.calls.append("download")
        assert payload["candidate_url"] == LANDING and payload["allowed_domains"] == ["ieeexplore.ieee.org"]
        assert payload["timeout_ms"] == 60000
        if self.download_errors:
            raise ssh_bridge_client.SshTransportError(self.download_errors.pop(0))
        return self.envelope(payload)

    def envelope(self, payload):
        return {
            "contract_version": "2.0.0",
            "request_id": payload["request_id"],
            "status": "complete",
            "auth_state": "ready",
            "transfer_id": self.transfer,
            "file_path": f"/Users/owner/.local/share/pkb/bridge/producer/stage/{self.transfer}.pdf",
            "sha256": hashlib.sha256(self.body).hexdigest(),
            "size_bytes": len(self.body),
            "content_type": "application/pdf",
            "final_url": self.final_url,
            "expires_at": self.expires,
            "ack_required": True,
            "error_code": None,
        }

    def lookup(self, payload):
        self.calls.append("lookup")
        assert self.lookups, "no lookup expected"
        reply = self.lookups.pop(0)
        if isinstance(reply, str):
            raise ssh_bridge_client.SshTransportError(reply)
        reply = {"request_id": payload["request_id"], **reply}
        if reply["state"] == "staged":
            reply["response"] = self.envelope(payload)
        return reply

    def fetch(self, row, write, deadline_s=None):
        self.calls.append("fetch")
        write(self.body)
        return {}

    def ack(self, request_id, transfer_id, intent, receipt):
        self.calls.append("ack")
        if self.ack_errors:
            raise ssh_bridge_client.SshTransportError(self.ack_errors.pop(0))
        self.proof = (intent, receipt)
        return {"already_acknowledged": False}

    def cleanup(self, request_id, transfer_id):
        self.calls.append("cleanup")
        return self.cleanups.pop(0)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    job = str(uuid.uuid4())
    spec = {
        "version": 2,
        "route": "publisher_direct",
        "doi": DOI,
        "title": TITLE,
        "job_id": job,
        "session_name": "institution",
        "rights_reference": "owner-ieee-subscription",
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "transfer_policy_sha256": POLICY,
        "entitlement_basis": "publisher_displayed_institution",
        "landing_url": LANDING,
        "expected_final_url": FINAL,
        "allowed_hosts": ["ieeexplore.ieee.org"],
        "subject_citation": CITATION,
    }
    profile = tmp_path / "scope.json"
    transport = Transport(pdf())
    monkeypatch.setattr(ssh_bridge_client.SshTransport, "from_environment", classmethod(lambda cls: transport))
    for key, value in {
        "ZOTERO_BRIDGE_TRANSFER_MODE": "ssh",
        "ZOTERO_BRIDGE_TRANSFER_OWNER_ROOT": str(owner),
        "ZOTERO_BRIDGE_TRANSFER_PROFILE_ID": "pkb-mac",
        "ZOTERO_BRIDGE_TRANSFER_OWNER_STORE_ID": "linux-owner",
        "ZOTERO_BRIDGE_TRANSFER_POLICY_SHA256": POLICY,
        "ZOTERO_VERIFIED_INSTITUTIONAL_PROFILE": str(profile),
        "ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS": "ieeexplore.ieee.org, www.nature.com",
        "ZOTERO_MCP_LOCK_DIR": str(tmp_path / "locks"),
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("ZOTERO_BRIDGE_TOKEN", "BRIDGE_AUTH_TOKEN", "BRIDGE_TOKEN", "BRIDGE_SERVER_URL"):
        monkeypatch.delenv(key, raising=False)
    zot = FakeZotero(tmp_path / "zotero.json")
    state = SimpleNamespace(spec=spec, transport=transport, zot=zot, owner=owner, enabled=True)

    def write(**change):
        data = {k: v for k, v in (spec | change).items() if v is not REMOVE}
        profile.write_text(json.dumps(data))
        profile.chmod(0o600)

    async def run(ingest=True, zotero=None, bridge=None, **change):
        write(**change)
        config = AcquisitionConfig(auto_ingest=True, institutional_access=InstitutionalConfig(enabled=state.enabled))
        return await mode.acquire_verified_institutional(
            DOI,
            "institution",
            change.get("job_id", job),
            ingest,
            config,
            bridge or AsyncBridgeClient(),
            zotero=zotero or (lambda: (zot, zot)),
        )

    state.run = run
    return state


REMOVE = object()


@pytest.mark.asyncio
async def test_direct_route_acquires_verifies_acks_and_stores_once(lab):
    result = await lab.run()
    assert result["status"] == "complete", result
    proof = result["provenance"]
    assert proof["route"] == "publisher_direct" and proof["access_source"] == "institutional"
    assert proof["entitlement_basis"] == "publisher_displayed_institution"
    assert proof["entitlement_evidence"] == "enrolled_assertion"
    assert proof["allowed_hosts"] == ["ieeexplore.ieee.org"] and proof["final_url_host"] == "ieeexplore.ieee.org"
    assert proof["final_url_sha256"] == hashlib.sha256(FINAL.encode()).hexdigest()
    assert proof["enrollment_sha256"] == proof["scope_sha256"] and proof["session_name"] == "institution"
    assert proof["article"]["doi_source"] == "pdf.info.subject.citation"
    assert LANDING not in json.dumps(result) and FINAL not in json.dumps(result)
    assert lab.transport.calls == ["download", "fetch", "ack"]
    stored = lab.zot.summary(DOI)
    assert (stored["parents"], stored["pdfs"], stored["notes"]) == (1, 1, 1)
    assert stored["filenames"] == ["10.1109_5.58356.pdf"]
    # Replay: no transport, no Zotero write.
    writes = len(stored["writes"])
    assert await lab.run() == result and lab.transport.calls == ["download", "fetch", "ack"]
    assert len(lab.zot.summary(DOI)["writes"]) == writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,code",
    [
        ({"route": "ezproxy"}, "INVALID_REQUEST"),
        ({"entitlement_basis": "assumed"}, "INVALID_REQUEST"),
        ({"allowed_hosts": ["IEEEXPLORE.IEEE.ORG"]}, "INVALID_REQUEST"),
        ({"allowed_hosts": []}, "INVALID_REQUEST"),
        ({"allowed_hosts": "ieeexplore.ieee.org"}, "INVALID_REQUEST"),
        ({"allowed_hosts": ["ieeexplore.ieee.org"] * 2}, "INVALID_REQUEST"),
        ({"allowed_hosts": [f"h{i}.example.org" for i in range(5)]}, "INVALID_REQUEST"),
        ({"landing_url": REMOVE}, "INVALID_REQUEST"),
        ({"proxy_suffix": "campus.example"}, "INVALID_REQUEST"),
        ({"version": 3}, "INVALID_REQUEST"),
        ({"expires_at": "2000-01-01T00:00:00Z"}, "INSTITUTIONAL_SCOPE_EXPIRED"),
        ({"landing_url": "http://ieeexplore.ieee.org/document/58356"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        ({"landing_url": LANDING + "?from=search"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        ({"landing_url": LANDING + "#top"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        ({"landing_url": "https://user@ieeexplore.ieee.org/document/58356"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        ({"landing_url": "https://elsewhere.example/document/58356"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        ({"expected_final_url": FINAL + "?tp=&arnumber=58356"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        (
            {"expected_final_url": "https://ieeexplore.ieee.org:443/stampPDF/getPDF.jsp"},
            "INSTITUTIONAL_ROUTE_UNVERIFIED",
        ),
        ({"expected_final_url": "https://www.nature.com/a.pdf"}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
        # A host the profile names but the operator list does not.
        ({"allowed_hosts": ["ieeexplore.ieee.org", "ieee.org"]}, "INSTITUTIONAL_ROUTE_UNVERIFIED"),
    ],
)
async def test_profile_field_failures_stop_before_any_transport(lab, change, code):
    result = await lab.run(**change)
    assert result == {"status": "failed", "error_code": code}
    assert lab.transport.calls == [] and lab.zot.summary(DOI)["writes"] == []


@pytest.mark.asyncio
async def test_enrollment_longer_than_seven_days_is_refused(lab):
    later = (datetime.now(timezone.utc) + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (await lab.run(expires_at=later))["error_code"] == "INVALID_REQUEST"
    assert lab.transport.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", [None, "", "www.nature.com", "IEEEXPLORE.IEEE.ORG"])
async def test_both_parties_must_list_the_host(lab, monkeypatch, operator):
    if operator is None:
        monkeypatch.delenv("ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS")
    else:
        monkeypatch.setenv("ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS", operator)
    assert (await lab.run())["error_code"] == "INSTITUTIONAL_ROUTE_UNVERIFIED"
    assert lab.transport.calls == []


@pytest.mark.asyncio
async def test_institutional_access_disabled_refuses_direct_route(lab):
    lab.enabled = False
    assert (await lab.run())["error_code"] == "INSTITUTIONAL_ROUTE_UNVERIFIED"
    assert lab.transport.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_url",
    [
        "https://ieeexplore.ieee.org/document/58356",  # landing page, not the expected PDF endpoint
        FINAL + "?tp=&arnumber=58356",  # an unstripped final URL never matches
        "https://ieee.org/stampPDF/getPDF.jsp",  # redirect to another (allowed) host
    ],
)
async def test_final_url_must_equal_the_enrolled_stripped_url(lab, final_url):
    lab.transport.final_url = final_url
    first = await lab.run(allowed_hosts=["ieeexplore.ieee.org"])
    if final_url.startswith("https://ieee.org/") or "?" in final_url:
        # Outside allowed_domains, or carrying a query (session or proxy state): the reply is not
        # a valid envelope; it is never recorded or acknowledged.
        assert first["error_code"] == "BRIDGE_RESPONSE_INVALID"
        assert not [n for n in os.listdir(lab.owner / "requests") if n.endswith((".ssh-answer.json", "-response.json"))]
    else:
        assert first == {"status": "failed", "error_code": "INSTITUTIONAL_ROUTE_UNVERIFIED"}
        assert await lab.run() == first
        assert lab.transport.calls == ["download"]
    assert "ack" not in lab.transport.calls and lab.zot.summary(DOI)["writes"] == []


@pytest.mark.asyncio
async def test_wrong_article_is_quarantined_acknowledged_and_never_written(lab):
    """Design 4: a terminal identity verdict, a quarantined owned object, ownership ACKed."""
    lab.transport.body = pdf(doi="10.1109/5.99999")
    result = await lab.run()
    assert result == {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    assert lab.transport.calls == ["download", "fetch", "ack"]
    assert lab.zot.summary(DOI)["writes"] == []
    tid = lab.transport.transfer
    assert os.listdir(lab.owner / "objects") == [] and os.listdir(lab.owner / "quarantine") == [tid + ".pdf"]
    verdict = json.loads((lab.owner / "requests" / (lab.spec["job_id"] + ".institutional-verdict.json")).read_text())
    assert verdict["outcome"] == "identity_failed" and verdict["transfer_id"] == tid
    # The ACK carries the canonical proof of durable ownership.
    intent, receipt = lab.transport.proof
    assert json.loads(intent)["kind"] == "adoption_intent" and json.loads(receipt)["kind"] == "owned_pdf"
    # Replay: the same terminal verdict, no SSH traffic at all, still no write.
    assert await lab.run() == result
    assert lab.transport.calls == ["download", "fetch", "ack"] and lab.zot.summary(DOI)["writes"] == []


@pytest.mark.asyncio
async def test_identity_failure_replay_retries_only_a_pending_ack(lab):
    lab.transport.body = pdf(doi="10.1109/5.99999")
    lab.transport.ack_errors.append("BRIDGE_UNREACHABLE")
    first = await lab.run()
    assert first == {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH", "ack_pending": True}
    assert lab.transport.calls == ["download", "fetch", "ack"]
    assert await lab.run() == {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    assert lab.transport.calls == ["download", "fetch", "ack", "ack"]
    assert await lab.run() == {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    assert lab.transport.calls == ["download", "fetch", "ack", "ack"]
    assert lab.zot.summary(DOI)["writes"] == []


@pytest.mark.asyncio
async def test_a_verdict_recorded_before_a_failed_quarantine_is_finished_by_the_replay(lab, monkeypatch):
    from zotero_mcp.acquisition.remote_ownership import RemoteOwnershipStore

    lab.transport.body = pdf(doi="10.1109/5.99999")
    real = RemoteOwnershipStore.quarantine
    with monkeypatch.context() as patch:
        patch.setattr(RemoteOwnershipStore, "quarantine", lambda *a: (_ for _ in ()).throw(OSError("disk")))
        assert (await lab.run())["status"] == "failed"
    assert lab.transport.calls == ["download", "fetch"]  # verdict persisted, no ACK before quarantine
    assert RemoteOwnershipStore.quarantine is real
    assert await lab.run() == {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    assert lab.transport.calls == ["download", "fetch", "ack"]
    assert os.listdir(lab.owner / "objects") == [] and len(os.listdir(lab.owner / "quarantine")) == 1


@pytest.mark.asyncio
async def test_an_unavailable_verifier_is_not_a_terminal_verdict(lab, monkeypatch):
    from zotero_mcp.acquisition.institutional_identity import ArticleIdentityError

    def worker_timeout(*args, **kwargs):
        raise ArticleIdentityError("ARTICLE_PDF_INVALID")  # what a worker timeout or crash maps to

    with monkeypatch.context() as patch:
        patch.setattr(mode, "verify_article", worker_timeout)
        assert (await lab.run()) == {"status": "failed", "error_code": "ARTICLE_PDF_INVALID"}
    assert lab.transport.calls == ["download", "fetch"]  # no verdict, no quarantine, no ACK
    assert (await lab.run())["status"] == "complete"
    assert lab.transport.calls == ["download", "fetch", "ack"]


# Zotero preflight, lock and helpers ------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_pdf_ends_the_request_before_any_dispatch(lab, tmp_path):
    other = tmp_path / "other.pdf"
    other.write_bytes(pdf())
    from zotero_mcp.acquisition.ingest import ingest_paper

    stored = ingest_paper(lab.zot, lab.zot, title=TITLE, doi=DOI, file_path=other, artifact_type="pdf")
    assert stored.attachment_status == "stored"
    result = await lab.run()
    assert result["status"] == "duplicate"
    assert result["zotero_preflight"]["item_key"] == stored.item_key
    assert result["zotero_preflight"]["provenance_note_key"] is None  # stored by another path
    assert lab.transport.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        b"<html>Login</html>\n",  # an HTML login page declared as application/pdf (18 bytes)
        pdf()[: len(pdf()) // 2],  # a damaged (truncated) PDF
        pdf(doi="10.1109/5.99999"),  # a valid PDF of a different article
    ],
    ids=["html_login_page", "damaged_pdf", "different_article"],
)
async def test_an_existing_pdf_that_fails_verification_is_a_conflict_not_a_duplicate(lab, stored):
    lab.zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    _stored_pdf(lab.zot, "CHILD001", stored)
    writes = len(lab.zot.summary(DOI)["writes"])
    result = await lab.run()
    assert result == {"status": "failed", "error_code": "EXISTING_PDF_UNVERIFIED"}
    assert lab.transport.calls == [] and len(lab.zot.summary(DOI)["writes"]) == writes
    assert os.listdir(lab.owner / "requests") and not (lab.owner / "objects").exists()


def _store_elsewhere(lab, tmp_path, body=None):
    other = tmp_path / "other.pdf"
    other.write_bytes(body or pdf())
    stored = ingest_module.ingest_paper(lab.zot, lab.zot, title=TITLE, doi=DOI, file_path=other, artifact_type="pdf")
    assert stored.attachment_status == "stored"
    return stored


@pytest.mark.asyncio
async def test_a_recorded_claim_never_skips_the_preflight_before_a_new_dispatch(lab, tmp_path):
    """Review P1: job A's claim got SESSION_BUSY (no Mac row); job B then stored the DOI."""
    lab.transport.download_errors.append("SESSION_BUSY")
    assert await lab.run() == {"status": "failed", "error_code": "SESSION_BUSY"}
    stored = _store_elsewhere(lab, tmp_path)
    writes = len(lab.zot.summary(DOI)["writes"])
    lab.transport.lookups.append({"state": "absent", "session_lock": "free"})
    result = await lab.run()
    assert result["status"] == "duplicate" and result["zotero_preflight"]["item_key"] == stored.item_key
    assert lab.transport.calls == ["download", "lookup"]  # lookup is browser-free; no second download
    assert len(lab.zot.summary(DOI)["writes"]) == writes


@pytest.mark.asyncio
async def test_recovering_a_staged_transfer_needs_no_preflight(lab, tmp_path, monkeypatch):
    lab.transport.download_errors.append("TIMEOUT")  # the Mac staged it; the reply was lost
    assert (await lab.run())["error_code"] == "TIMEOUT"
    _store_elsewhere(lab, tmp_path)  # the same verified bytes arrive by another path meanwhile
    checks = []
    real = mode._preflight
    monkeypatch.setattr(mode, "_preflight", lambda *a: checks.append(1) or real(*a))
    lab.transport.lookups.append({"state": "staged"})
    result = await lab.run()
    assert result["status"] == "complete", result
    assert checks == [] and lab.transport.calls == ["download", "lookup", "fetch", "ack"]
    assert lab.zot.summary(DOI)["pdfs"] == 1


@pytest.mark.asyncio
async def test_a_failed_lookup_is_never_recorded_as_the_answer(lab):
    lab.transport.download_errors.append("TIMEOUT")
    lab.transport.lookups += ["STORAGE_FAILURE", {"state": "staged"}]
    assert (await lab.run())["error_code"] == "TIMEOUT"
    assert (await lab.run()) == {"status": "failed", "error_code": "STORAGE_FAILURE"}
    assert (await lab.run())["status"] == "complete"
    assert lab.transport.calls == ["download", "lookup", "lookup", "fetch", "ack"]


@pytest.mark.asyncio
async def test_a_stored_pdf_over_the_institutional_limit_is_a_conflict_before_any_worker(lab, monkeypatch):
    from zotero_mcp.acquisition.bridge_ownership import MAX_PDF

    lab.zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    _stored_pdf(lab.zot, "CHILD001", b"%PDF-1.7\n" + b"0" * MAX_PDF + b"\n%%EOF\n")
    workers = []
    monkeypatch.setattr(mode, "verify_pdf", lambda body: workers.append("pdf"))
    monkeypatch.setattr(mode, "verify_article", lambda *a, **k: workers.append("article"))
    assert await lab.run() == {"status": "failed", "error_code": "EXISTING_PDF_UNVERIFIED"}
    assert workers == [] and lab.transport.calls == []


@pytest.mark.asyncio
async def test_the_inventory_scan_has_an_aggregate_deadline(lab, monkeypatch):
    lab.zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    monkeypatch.setattr(mode, "PREFLIGHT_DEADLINE_S", -1.0)  # already past: no page is requested
    pages = []
    real_top = lab.zot.top
    monkeypatch.setattr(lab.zot, "top", lambda **kw: pages.append(kw) or real_top(**kw))
    assert await lab.run() == {"status": "failed", "error_code": "DUPLICATE_CHECK_TIMEOUT"}
    assert pages == [] and lab.transport.calls == []


@pytest.mark.asyncio
async def test_concurrent_job_for_the_same_doi_is_busy_before_dispatch(lab):
    held = ingest_module.exclusive_lock(
        ["verified-institutional-doi", lab.zot.endpoint, lab.zot.library_type, lab.zot.library_id, DOI]
    )
    with held:
        assert (await lab.run()) == {"status": "failed", "error_code": "ZOTERO_LIBRARY_BUSY"}
    assert lab.transport.calls == []
    assert (await lab.run())["status"] == "complete"


@pytest.mark.asyncio
async def test_acquisition_only_job_checks_the_library_before_any_dispatch(lab, tmp_path):
    _store_elsewhere(lab, tmp_path)
    result = await lab.run(ingest=False)
    assert result["status"] == "duplicate" and lab.transport.calls == []

    def unreadable():
        raise RuntimeError("no client")

    assert await lab.run(ingest=False, zotero=unreadable) == {
        "status": "failed",
        "error_code": "ZOTERO_LIBRARY_UNAVAILABLE",
    }
    assert lab.transport.calls == []


class Unreachable:
    """A library client whose every call fails: proves a replay never touches Zotero."""

    def __init__(self, zot):
        self.endpoint, self.library_type, self.library_id = zot.endpoint, zot.library_type, zot.library_id

    def __getattr__(self, name):
        raise AssertionError(f"replay called Zotero: {name}")


@pytest.mark.asyncio
async def test_a_replay_against_another_library_is_refused_and_writes_nothing(lab, tmp_path):
    done = await lab.run()
    assert done["status"] == "complete"
    receipt = done["library_receipt"]
    assert receipt["library"] == {"endpoint": lab.zot.endpoint, "library_type": "users", "library_id": "424242"}
    # The verified library receipt is durable: a replay returns it without any Zotero call.
    same = Unreachable(lab.zot)
    assert await lab.run(zotero=lambda: (same, same)) == done
    other = FakeZotero(tmp_path / "other-library.json")
    other.library_id = "777777"
    calls = list(lab.transport.calls)
    assert await lab.run(zotero=lambda: (other, other)) == {
        "status": "failed",
        "error_code": "ZOTERO_DESTINATION_CHANGED",
    }
    assert other.summary(DOI)["writes"] == [] and lab.transport.calls == calls
    # Acquisition-only replays are bound too.
    assert (await lab.run(ingest=False, zotero=lambda: (other, other)))["error_code"] == "ZOTERO_DESTINATION_CHANGED"


@pytest.mark.asyncio
async def test_the_first_call_binds_the_library_even_when_it_fails_before_dispatch(lab, tmp_path):
    lab.transport.download_errors.append("SESSION_BUSY")
    assert (await lab.run())["error_code"] == "SESSION_BUSY"
    other = FakeZotero(tmp_path / "other-library.json")
    other.library_id = "777777"
    lab.transport.lookups.append({"state": "absent", "session_lock": "free"})
    assert (await lab.run(zotero=lambda: (other, other)))["error_code"] == "ZOTERO_DESTINATION_CHANGED"
    assert lab.transport.calls == ["download"]


@pytest.mark.asyncio
async def test_an_enrolled_library_must_be_the_actual_destination(lab):
    legacy = {
        "collection_key": "ABCD2345",
        "zotero_port": 23120,
        "zotero_server_id": "Abcde1234567",
        "storage_root": "/x",
    }
    assert (await lab.run(library=legacy)) == {"status": "failed", "error_code": "ZOTERO_DESTINATION_MISMATCH"}
    elsewhere = {"endpoint": lab.zot.endpoint, "library_type": "groups", "library_id": "424242"}
    assert (await lab.run(library=elsewhere))["error_code"] == "ZOTERO_DESTINATION_MISMATCH"
    assert lab.transport.calls == [] and lab.zot.summary(DOI)["writes"] == []
    actual = {"endpoint": lab.zot.endpoint, "library_type": "users", "library_id": "424242"}
    assert (await lab.run(library=actual))["status"] == "complete"


@pytest.mark.asyncio
async def test_unavailable_zotero_writer_stops_before_dispatch(lab):
    def broken():
        raise RuntimeError("no key")

    assert (await lab.run(zotero=broken)) == {"status": "failed", "error_code": "ZOTERO_WRITE_UNAVAILABLE"}
    assert lab.transport.calls == []


def test_provenance_note_is_keyed_by_parent_and_digest(tmp_path):
    zot = FakeZotero(tmp_path / "z.json")
    zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    lines = ["[Verified Institutional Provenance]", "sha256: " + "a" * 64]
    key = ingest_module.ensure_provenance_note(zot, "PARENT01", "a" * 64, lines)
    assert key == ingest_module.provenance_note_key("PARENT01", "a" * 64)
    assert ingest_module.ensure_provenance_note(zot, "PARENT01", "a" * 64, lines) == key
    assert zot.summary(DOI)["notes"] == 1
    other = ingest_module.ensure_provenance_note(zot, "PARENT01", "b" * 64, ["sha256: " + "b" * 64])
    assert other != key and zot.summary(DOI)["notes"] == 2


def _stored_pdf(zot, key, body):
    import base64

    zot.create_items(
        [
            {
                "key": key,
                "itemType": "attachment",
                "parentItem": "PARENT01",
                "linkMode": "imported_file",
                "contentType": "application/pdf",
                "filename": key + ".pdf",
            }
        ]
    )
    data = zot._load()
    data["files"][key] = base64.b64encode(body).decode()
    zot._save(data)


def test_single_pdf_readback_refuses_a_second_pdf(tmp_path):
    zot = FakeZotero(tmp_path / "z.json")
    zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    body = pdf()
    digest = hashlib.sha256(body).hexdigest()
    _stored_pdf(zot, "PDFAAAAA", body)
    # Control: the one verified PDF with its real bytes and digest reads back.
    ingest_module.single_pdf_readback(zot, "PARENT01", "PDFAAAAA", digest, len(body))
    # A second, otherwise valid PDF is the only change; the same call must now refuse.
    _stored_pdf(zot, "PDFBBBBB", pdf(doi="10.1109/5.99999"))
    with pytest.raises(ValueError, match="exactly the one verified PDF"):
        ingest_module.single_pdf_readback(zot, "PARENT01", "PDFAAAAA", digest, len(body))


def test_a_failed_ingest_copy_write_leaves_nothing(tmp_path):
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    receipt = SimpleNamespace(transfer_id=str(uuid.uuid4()))
    with pytest.raises(TypeError):
        with mode._ingest_copy(owner, receipt, "10.1109_5.58356.pdf", 12345):  # write() raises before the body
            raise AssertionError("never yielded")
    assert os.listdir(owner / "ingest") == []
    with mode._ingest_copy(owner, receipt, "10.1109_5.58356.pdf", b"%PDF-1.7") as path:
        assert path.read_bytes() == b"%PDF-1.7"
    assert os.listdir(owner / "ingest") == []


def test_the_ingest_copy_cleanup_never_masks_the_original_error(tmp_path, monkeypatch):
    """Security review P2: a failing rmdir in cleanup must not replace the caller's exception."""
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    receipt = SimpleNamespace(transfer_id=str(uuid.uuid4()))
    monkeypatch.setattr(mode.os, "rmdir", lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    with pytest.raises(LookupError, match="zotero upload failed"):
        with mode._ingest_copy(owner, receipt, "10.1109_5.58356.pdf", b"%PDF-1.7"):
            raise LookupError("zotero upload failed")
    assert os.listdir(owner / "ingest" / receipt.transfer_id) == []  # the copy itself is gone


def test_the_ingest_copy_refuses_a_shared_or_linked_folder(tmp_path):
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    receipt = SimpleNamespace(transfer_id=str(uuid.uuid4()))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (owner / "ingest").mkdir(mode=0o700)
    (owner / "ingest" / receipt.transfer_id).symlink_to(elsewhere)
    with pytest.raises(OSError):
        with mode._ingest_copy(owner, receipt, "10.1109_5.58356.pdf", b"%PDF-1.7"):
            raise AssertionError("never yielded")
    assert os.listdir(elsewhere) == []
    (owner / "ingest" / receipt.transfer_id).unlink()
    (owner / "ingest").chmod(0o755)  # not private
    with pytest.raises(mode.BridgeOwnershipError):
        with mode._ingest_copy(owner, receipt, "10.1109_5.58356.pdf", b"%PDF-1.7"):
            raise AssertionError("never yielded")


SPEC = {"doi": DOI, "title": TITLE, "subject_citation": CITATION}


def NEVER(body):  # noqa: N802
    raise AssertionError("the verifier must not run")


def _parent_with(zot, child):
    zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    zot.create_items([{"key": "CHILD001", "itemType": "attachment", "parentItem": "PARENT01", **child}])


def test_preflight_counts_an_undeclared_child_whose_bytes_are_a_pdf(tmp_path):
    import base64

    zot = FakeZotero(tmp_path / "z.json")
    _parent_with(zot, {"linkMode": "imported_file", "contentType": "application/octet-stream", "filename": "x.bin"})
    data = zot._load()
    data["files"]["CHILD001"] = base64.b64encode(pdf()).decode()
    zot._save(data)
    found = ingest_module.verified_pdf_preflight(zot, DOI.upper(), mode._stored_verifier(SPEC))
    assert found["attachment_key"] == "CHILD001" and found["sha256"] == hashlib.sha256(pdf()).hexdigest()
    assert found["article"]["doi"] == DOI


@pytest.mark.parametrize(
    "child",
    [
        {"linkMode": "linked_file", "contentType": "application/pdf", "filename": "x.pdf"},  # outside storage
        {"linkMode": "imported_file", "contentType": "application/pdf", "filename": "x.pdf"},  # no stored file
    ],
)
def test_preflight_refuses_a_pdf_it_cannot_read(tmp_path, child):
    zot = FakeZotero(tmp_path / "z.json")
    _parent_with(zot, child)
    with pytest.raises(ingest_module.ExistingPdfUnverified):
        ingest_module.verified_pdf_preflight(zot, DOI, NEVER)


def test_preflight_ignores_notes_and_non_pdf_children(tmp_path):
    zot = FakeZotero(tmp_path / "z.json")
    _parent_with(zot, {"linkMode": "imported_file", "contentType": "text/html", "filename": "snapshot.html"})
    assert ingest_module.verified_pdf_preflight(zot, DOI, NEVER) is None
    assert ingest_module.verified_pdf_preflight(zot, "10.1109/other", NEVER) is None


@pytest.mark.asyncio
async def test_cleanup_runs_after_expiry_and_is_recorded_only_once_the_stage_is_gone(lab, monkeypatch):
    done = await lab.run()
    assert "cleanup" not in lab.transport.calls  # before expires_at: never
    real = mode._utcnow
    monkeypatch.setattr(mode, "_utcnow", lambda: real() + timedelta(hours=1))
    accepted = {"state": "accepted", "removed": 0, "quarantined": 0, "expired": 0}
    # The Mac clock still trails: it preserved the stage, so the replay must try again later.
    lab.transport.cleanups += [accepted | {"preserved": 1}, accepted | {"preserved": 0, "removed": 1}]
    assert await lab.run() == done
    assert await lab.run() == done
    assert await lab.run() == done
    assert lab.transport.calls.count("cleanup") == 2


# A123-FIX2 ------------------------------------------------------------------------------


async def _until(event):
    for _ in range(2000):
        if event.is_set():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("worker never started")


@pytest.mark.asyncio
async def test_cancellation_keeps_the_doi_lock_until_the_preflight_worker_exits(lab, monkeypatch):
    """Review P1: a cancelled caller must not release the DOI lock while its preflight still runs."""
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    real = mode._preflight

    def blocking(zot, spec):
        entered.set()
        assert release.wait(20)
        try:
            return real(zot, spec)
        finally:
            exited.set()

    monkeypatch.setattr(mode, "_preflight", blocking)
    first = asyncio.ensure_future(lab.run())
    await _until(entered)
    first.cancel()
    await asyncio.sleep(0.05)
    assert not first.done()  # draining its worker, still holding the DOI lock
    other = str(uuid.uuid4())  # another job: another request ID, same DOI and library
    assert await lab.run(job_id=other) == {"status": "failed", "error_code": "ZOTERO_LIBRARY_BUSY"}
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert exited.is_set()  # the lock outlived the worker
    assert lab.transport.calls == []  # the cancelled job never dispatched, before or after release
    monkeypatch.setattr(mode, "_preflight", real)
    assert (await lab.run(job_id=other))["status"] == "complete"
    assert lab.transport.calls == ["download", "fetch", "ack"]


@pytest.mark.asyncio
async def test_cancellation_keeps_the_doi_lock_until_the_ingest_worker_exits(lab, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real = mode._ingest

    def blocking(*args):
        entered.set()
        assert release.wait(20)
        return real(*args)

    monkeypatch.setattr(mode, "_ingest", blocking)
    first = asyncio.ensure_future(lab.run())
    await _until(entered)
    first.cancel()
    await asyncio.sleep(0.05)
    assert await lab.run(job_id=str(uuid.uuid4())) == {"status": "failed", "error_code": "ZOTERO_LIBRARY_BUSY"}
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    stored = lab.zot.summary(DOI)
    assert (stored["parents"], stored["pdfs"]) == (1, 1)  # the running ingest finished under the lock
    monkeypatch.setattr(mode, "_ingest", real)
    done = await lab.run()  # the same job resumes: verified bytes already stored, receipt recorded now
    assert done["status"] == "complete" and lab.transport.calls == ["download", "fetch", "ack"]
    assert lab.zot.summary(DOI)["pdfs"] == 1


def _requests(lab):
    return sorted(os.listdir(lab.owner / "requests"))


def _as_written_by_504c38c(lab, job):
    """Remove the records 504c38c never wrote: the destination and transport bindings and the library receipt."""
    for kind in ("destination", "transport", "library"):
        path = lab.owner / "requests" / f"{job}.institutional-{kind}.json"
        if path.exists():
            path.unlink()
    names = [n for n in _requests(lab) if n.startswith(job + ".institutional-")]
    assert not any(
        n.endswith(("-destination.json", "-transport.json", "-library.json", ".part", ".fence")) for n in names
    ), names


@pytest.mark.asyncio
async def test_a_job_completed_before_destination_bindings_is_refused_not_rebound(lab, tmp_path):
    """Review P1: a 504c38c job (response, article, ACK; no destination) replayed against library B."""
    done = await lab.run()
    assert done["status"] == "complete"
    job = lab.spec["job_id"]
    _as_written_by_504c38c(lab, job)
    assert {n.split(".institutional-")[1] for n in _requests(lab) if ".institutional-" in n} == {
        "response.json",
        "article.json",
        "ack.json",
    }
    other = FakeZotero(tmp_path / "other-library.json")
    other.library_id = "777777"
    calls = list(lab.transport.calls)
    for zotero, ingest in (((other, other), True), ((lab.zot, lab.zot), True), ((other, other), False)):
        result = await lab.run(ingest=ingest, zotero=lambda z=zotero: z)
        assert result == {"status": "failed", "error_code": "ZOTERO_DESTINATION_UNKNOWN"}
    assert other.summary(DOI)["writes"] == [] and lab.transport.calls == calls
    assert not (lab.owner / "requests" / f"{job}.institutional-destination.json").exists()


@pytest.mark.asyncio
async def test_a_job_with_only_a_dispatch_claim_before_bindings_is_refused(lab):
    lab.transport.download_errors.append("SESSION_BUSY")
    assert (await lab.run())["error_code"] == "SESSION_BUSY"  # the SSH claim exists, no response
    _as_written_by_504c38c(lab, lab.spec["job_id"])
    assert await lab.run() == {"status": "failed", "error_code": "ZOTERO_DESTINATION_UNKNOWN"}
    assert lab.transport.calls == ["download"]  # no lookup, no second download


class Unreadable(FakeZotero):
    def top(self, **kwargs):
        raise RuntimeError("Zotero read failed")


@pytest.mark.asyncio
async def test_a_failed_first_read_leaves_the_job_free_to_bind_a_corrected_library(lab, tmp_path):
    broken = Unreadable(tmp_path / "broken.json")
    assert await lab.run(zotero=lambda: (broken, broken)) == {
        "status": "failed",
        "error_code": "DUPLICATE_CHECK_FAILED",
    }
    assert lab.transport.calls == []
    assert not (lab.owner / "requests" / f"{lab.spec['job_id']}.institutional-destination.json").exists()
    corrected = FakeZotero(tmp_path / "corrected.json")
    corrected.library_id = "777777"
    done = await lab.run(zotero=lambda: (corrected, corrected))
    assert done["status"] == "complete" and done["library_receipt"]["library"]["library_id"] == "777777"
    assert corrected.summary(DOI)["pdfs"] == 1 and lab.transport.calls == ["download", "fetch", "ack"]


@pytest.mark.asyncio
async def test_a_recorded_identity_verdict_replays_without_the_pdf_parser(lab, monkeypatch):
    from zotero_mcp.acquisition.institutional_identity import ArticleIdentityError

    lab.transport.body = pdf(doi="10.1109/5.99999")
    lab.transport.ack_errors.append("BRIDGE_UNREACHABLE")
    assert (await lab.run())["ack_pending"] is True

    def unavailable():
        raise ArticleIdentityError("CAPABILITY_UNAVAILABLE")

    monkeypatch.setattr(mode, "require_identity_capability", unavailable)
    assert await lab.run() == {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    assert lab.transport.calls == ["download", "fetch", "ack", "ack"]
    # A fresh job that would verify bytes or dispatch still needs the parser.
    assert (await lab.run(job_id=str(uuid.uuid4())))["error_code"] == "CAPABILITY_UNAVAILABLE"
    assert lab.transport.calls == ["download", "fetch", "ack", "ack"]


@pytest.mark.asyncio
async def test_cancellation_during_the_dispatch_thread_preflight_sends_no_download(lab, monkeypatch):
    """The review's reproduction path: the preflight runs inside the SSH dispatch worker."""
    lab.transport.download_errors.append("SESSION_BUSY")
    assert (await lab.run())["error_code"] == "SESSION_BUSY"  # bound and claimed; no Mac row
    entered, release = threading.Event(), threading.Event()
    real = mode._preflight

    def blocking(zot, spec):
        entered.set()
        assert release.wait(20)
        return real(zot, spec)

    monkeypatch.setattr(mode, "_preflight", blocking)
    lab.transport.lookups.append({"state": "absent", "session_lock": "free"})
    first = asyncio.ensure_future(lab.run())
    await _until(entered)
    assert lab.transport.calls == ["download", "lookup"]
    first.cancel()
    await asyncio.sleep(0.05)
    assert await lab.run(job_id=str(uuid.uuid4())) == {"status": "failed", "error_code": "ZOTERO_LIBRARY_BUSY"}
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert lab.transport.calls == ["download", "lookup"]  # the worker stopped before dispatching


# A123-FIX3 ------------------------------------------------------------------------------


def _empty_library(tmp_path):
    empty = FakeZotero(tmp_path / "empty-library.json")
    empty.library_id = "777777"
    return empty


@pytest.mark.asyncio
async def test_a_duplicate_in_one_library_binds_the_job_so_another_library_is_refused(lab, tmp_path):
    """Review P1 (regression): a duplicate found in A, then a replay against an empty B."""
    stored = _store_elsewhere(lab, tmp_path)
    found = await lab.run()
    assert found["status"] == "duplicate" and found["zotero_preflight"]["item_key"] == stored.item_key
    empty = _empty_library(tmp_path)
    for ingest in (True, False):
        assert await lab.run(ingest=ingest, zotero=lambda: (empty, empty)) == {
            "status": "failed",
            "error_code": "ZOTERO_DESTINATION_CHANGED",
        }
    assert lab.transport.calls == [] and empty.summary(DOI)["writes"] == []
    assert (await lab.run())["status"] == "duplicate"  # library A still answers


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["duplicate", "empty"])
async def test_concurrent_preflights_of_two_libraries_bind_the_job_once(lab, tmp_path, monkeypatch, first):
    """Two callers of one job read different libraries (separate DOI locks); A holds the PDF."""
    _store_elsewhere(lab, tmp_path)
    empty = _empty_library(tmp_path)
    gates = {library: (threading.Event(), threading.Event()) for library in (lab.zot.library_id, "777777")}
    real = mode._preflight

    def gated(zot, spec):
        entered, go = gates[zot.library_id]
        entered.set()
        assert go.wait(20)
        return real(zot, spec)

    monkeypatch.setattr(mode, "_preflight", gated)
    in_a = asyncio.ensure_future(lab.run())
    in_b = asyncio.ensure_future(lab.run(zotero=lambda: (empty, empty)))
    for entered, _ in gates.values():
        await _until(entered)
    changed = {"status": "failed", "error_code": "ZOTERO_DESTINATION_CHANGED"}
    if first == "duplicate":
        gates[lab.zot.library_id][1].set()
        assert (await in_a)["status"] == "duplicate"
        gates["777777"][1].set()
        assert await in_b == changed
        assert lab.transport.calls == [] and empty.summary(DOI)["writes"] == []
    else:
        gates["777777"][1].set()
        assert (await in_b)["status"] == "complete"
        gates[lab.zot.library_id][1].set()
        assert await in_a == changed  # the job is B's now: A's duplicate is not its answer
        assert lab.transport.calls == ["download", "fetch", "ack"] and empty.summary(DOI)["pdfs"] == 1


def _empty_producer(tmp_path):
    """A same-host producer whose journal legitimately has no row for the request."""
    import sqlite3

    producer = tmp_path / "producer"
    for folder in (producer, producer / "stage"):
        folder.mkdir(mode=0o700)
    for name, sql in [
        ("transfer-gate-v1.sqlite3", "CREATE TABLE gate_v1(id INTEGER PRIMARY KEY); INSERT INTO gate_v1 VALUES(1);"),
        (
            "transfers-v1.sqlite3",
            "CREATE TABLE transfers(profile_id,request_id,transfer_id,state,stage_name,sha256,size_bytes,"
            "expires_at,policy_sha256); CREATE VIEW transfer_adoption_v1 AS SELECT * FROM transfers;",
        ),
    ]:
        with sqlite3.connect(producer / name) as db:
            db.executescript(sql)
        (producer / name).chmod(0o600)
    return producer


class LocalBridge:
    """The same-host HTTP bridge of local transfer mode: it records every download it is sent."""

    configured = True

    def __init__(self):
        self.calls = []

    async def download(self, request):
        from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult

        self.calls.append("download")
        return BridgeDownloadResult(
            status="failed", auth_state="ready", error_code="SESSION_BUSY", request_id=request.request_id
        )


@pytest.mark.asyncio
async def test_a_historical_ssh_claim_refuses_an_unbound_replay_in_local_mode(lab, tmp_path, monkeypatch):
    """Review P1: an SSH claim with a lost reply, then the operator selects local transfer mode."""
    lab.transport.download_errors.append("SESSION_BUSY")
    assert (await lab.run())["error_code"] == "SESSION_BUSY"
    job = lab.spec["job_id"]
    for name in _requests(lab):  # keep only the historical SSH claim (and the job's commitments)
        if name.startswith(job + ".institutional-") or name.endswith(".ssh-answer.json"):
            (lab.owner / "requests" / name).unlink()
    claims = [n for n in _requests(lab) if n.endswith(".ssh-claim.json")]
    assert len(claims) == 1 and not [n for n in _requests(lab) if ".institutional-" in n or ".ssh-answer" in n]
    producer = _empty_producer(tmp_path)
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_MODE", "local")
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_PRODUCER_ROOT", str(producer))
    local = LocalBridge()
    for ingest in (True, False):
        result = await lab.run(ingest=ingest, bridge=local)
        assert result == {"status": "failed", "error_code": "ZOTERO_DESTINATION_UNKNOWN"}
    assert local.calls == [] and lab.transport.calls == ["download"]
    assert not [n for n in _requests(lab) if ".institutional-" in n]  # nothing bound or claimed


def _log_doi_lock(monkeypatch, log):
    """Append "lock" and "unlock" (just before the release) for the per-DOI lock only."""
    from contextlib import contextmanager

    real = ingest_module.exclusive_lock

    @contextmanager
    def logged(identity):
        with real(identity):
            doi = identity[0] == "verified-institutional-doi"
            if doi:
                log.append("lock")
            try:
                yield
            finally:
                if doi:
                    log.append("unlock")

    monkeypatch.setattr(ingest_module, "exclusive_lock", logged)


class _ShutdownWhileBlocked:
    """One acquisition under a real ``asyncio.run`` whose main returns while the worker blocks.

    The shutdown cancels every task: the outer coroutine and its shielded ``_acquire``.
    On Python 3.11+ it then joins the default executor, so the side thread ends only
    after the blocked worker returns.
    """

    def __init__(self, lab, entered):
        self.outer_exited = threading.Event()
        self.errors = []

        async def acquisition():
            try:
                return await lab.run()
            finally:
                self.outer_exited.set()

        async def main():
            asyncio.ensure_future(acquisition())
            assert await asyncio.to_thread(entered.wait, 20)

        def target():
            try:
                asyncio.run(main())
            except BaseException as exc:  # noqa: BLE001 - reported by the test
                self.errors.append(exc)

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()

    def join(self):
        self.thread.join(30)
        assert not self.thread.is_alive() and not self.errors, self.errors


def test_shutdown_during_claim_publication_holds_the_doi_lock_until_the_worker_returns(lab, monkeypatch):
    """Review P1: asyncio.run shutdown cancels both tasks while the SSH dispatch publishes its claim."""
    from zotero_mcp.acquisition.remote_ownership import RemoteOwnershipStore

    log = lab.transport.calls
    _log_doi_lock(monkeypatch, log)
    entered, release = threading.Event(), threading.Event()
    real = RemoteOwnershipStore.dispatch_record

    def blocking(self, request_id, kind, proposed=None):
        if kind == "claim" and proposed is not None:
            entered.set()
            assert release.wait(20)
        return real(self, request_id, kind, proposed)

    monkeypatch.setattr(RemoteOwnershipStore, "dispatch_record", blocking)
    run = _ShutdownWhileBlocked(lab, entered)
    try:
        assert run.outer_exited.wait(20)  # both tasks are gone; the worker still blocks
        assert log == ["lock"]
        other = str(uuid.uuid4())  # another job: another request ID, same DOI and library
        assert asyncio.run(lab.run(job_id=other)) == {"status": "failed", "error_code": "ZOTERO_LIBRARY_BUSY"}
    finally:
        release.set()
        run.join()
    # The worker sent its one download while the lock was held; nothing follows the release.
    assert log == ["lock", "download", "unlock"]
    done = asyncio.run(lab.run())  # the recorded answer resumes the job: no second download
    assert done["status"] == "complete" and log.count("download") == 1


def test_shutdown_during_ingest_holds_the_doi_lock_until_the_worker_returns(lab, monkeypatch):
    log = lab.transport.calls
    _log_doi_lock(monkeypatch, log)
    entered, release = threading.Event(), threading.Event()
    real = mode._ingest

    def blocking(*args):
        entered.set()
        assert release.wait(20)
        try:
            return real(*args)
        finally:
            log.append("ingested")

    monkeypatch.setattr(mode, "_ingest", blocking)
    run = _ShutdownWhileBlocked(lab, entered)
    try:
        assert run.outer_exited.wait(20)
        assert log == ["lock", "download", "fetch", "ack"]
        assert asyncio.run(lab.run(job_id=str(uuid.uuid4()))) == {
            "status": "failed",
            "error_code": "ZOTERO_LIBRARY_BUSY",
        }
    finally:
        release.set()
        run.join()
    assert log == ["lock", "download", "fetch", "ack", "ingested", "unlock"]
    assert lab.zot.summary(DOI)["pdfs"] == 1
    monkeypatch.setattr(mode, "_ingest", real)
    done = asyncio.run(lab.run())  # the same job resumes; the stored PDF is reused, not written again
    assert done["status"] == "complete" and lab.zot.summary(DOI)["pdfs"] == 1
    assert log.count("download") == 1


# A123-FIX4 ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [True, False], ids=["pdf", "undeclared"])
async def test_a_stored_file_reported_over_the_limit_is_refused_before_it_is_read(lab, monkeypatch, declared):
    """Security review P2: Zotero's reported size refuses a huge attachment before zot.file reads it."""
    from zotero_mcp.acquisition.bridge_ownership import MAX_PDF

    lab.zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    _stored_pdf(lab.zot, "CHILD001", pdf())
    if not declared:
        data = lab.zot._load()
        data["items"]["CHILD001"] |= {"contentType": "application/zip", "filename": "CHILD001.zip"}
        lab.zot._save(data)
    real = lab.zot.children

    def reporting(parent, **kw):
        rows = real(parent, **kw)
        for row in rows:
            row["links"] = {"enclosure": {"type": "application/pdf", "length": MAX_PDF + 1}}
        return rows

    reads = []
    monkeypatch.setattr(lab.zot, "children", reporting)
    monkeypatch.setattr(lab.zot, "file", lambda key: reads.append(key))
    assert await lab.run() == {"status": "failed", "error_code": "EXISTING_PDF_UNVERIFIED"}
    assert reads == [] and lab.transport.calls == []


@pytest.mark.asyncio
async def test_an_unreported_large_non_pdf_attachment_still_allows_the_request(lab):
    """The size cap after a read applies to PDFs only: a large supplementary file does not block the DOI."""
    from zotero_mcp.acquisition.bridge_ownership import MAX_PDF

    lab.zot.create_items([{"key": "PARENT01", "itemType": "journalArticle", "DOI": DOI, "title": TITLE}])
    _stored_pdf(lab.zot, "CHILD001", b"PK" + b"0" * MAX_PDF)
    data = lab.zot._load()
    data["items"]["CHILD001"] |= {"contentType": "application/zip", "filename": "CHILD001.zip"}
    lab.zot._save(data)
    assert (await lab.run())["status"] == "complete"


# A123-FIX5 ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_identity_failure_cleans_the_mac_stage_after_expiry_once_acknowledged(lab, monkeypatch):
    """emu finding 3: the wrong article's stage must not stay on the Mac forever."""
    lab.transport.body = pdf(doi="10.1109/5.99999")
    lab.transport.ack_errors.append("BRIDGE_UNREACHABLE")
    failed = {"status": "failed", "error_code": "ARTICLE_IDENTITY_MISMATCH"}
    real = mode._utcnow
    monkeypatch.setattr(mode, "_utcnow", lambda: real() + timedelta(hours=1))
    assert await lab.run() == failed | {"ack_pending": True}
    assert "cleanup" not in lab.transport.calls  # never before the ACK is recorded
    lab.transport.cleanups.append({"state": "accepted", "removed": 1, "quarantined": 0, "expired": 0, "preserved": 0})
    assert await lab.run() == failed  # the ACK is retried, then the expired stage is cleaned
    assert lab.transport.calls == ["download", "fetch", "ack", "ack", "cleanup"]
    assert await lab.run() == failed
    assert lab.transport.calls == ["download", "fetch", "ack", "ack", "cleanup"]  # recorded once
    assert lab.zot.summary(DOI)["writes"] == []


@pytest.mark.asyncio
async def test_an_identity_failure_before_expiry_sends_no_cleanup(lab):
    lab.transport.body = pdf(doi="10.1109/5.99999")
    for _ in range(2):
        assert (await lab.run())["error_code"] == "ARTICLE_IDENTITY_MISMATCH"
    assert lab.transport.calls == ["download", "fetch", "ack"]


# A123-FIX6 ------------------------------------------------------------------------------


def _local_mode(lab, tmp_path, monkeypatch):
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_MODE", "local")
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_PRODUCER_ROOT", str(_empty_producer(tmp_path)))
    return LocalBridge()


def _transport_record(lab):
    return lab.owner / "requests" / f"{lab.spec['job_id']}.institutional-transport.json"


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False], ids=["transport_bound", "bound_before_transport_records"])
async def test_an_ssh_job_with_a_lost_verdict_is_never_replayed_over_the_local_bridge(
    lab, tmp_path, monkeypatch, bound
):
    """Review delta4 P1: ssh launch, NO_PDF, the lookup reply is lost; then a local-mode replay."""
    lab.transport.download_errors.append("NO_PDF")
    lab.transport.lookups.append("BRIDGE_UNREACHABLE")  # _launched() loses its lookup reply
    assert await lab.run() == {"status": "failed", "error_code": "NO_PDF"}
    assert lab.transport.calls == ["download", "lookup"]
    assert json.loads(_transport_record(lab).read_text()) == {"mode": "ssh"}
    if not bound:
        _transport_record(lab).unlink()  # a job bound before transport records: the SSH claim decides
    local = _local_mode(lab, tmp_path, monkeypatch)
    for ingest in (True, False):
        result = await lab.run(ingest=ingest, bridge=local)
        assert result == {"status": "failed", "error_code": "BRIDGE_TRANSPORT_CHANGED"}
    assert local.calls == [] and lab.transport.calls == ["download", "lookup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False], ids=["transport_bound", "bound_before_transport_records"])
async def test_a_local_job_is_never_replayed_over_ssh(lab, tmp_path, monkeypatch, bound):
    local = _local_mode(lab, tmp_path, monkeypatch)
    assert await lab.run(bridge=local) == {"status": "failed", "error_code": "SESSION_BUSY"}
    assert local.calls == ["download"]  # the local dispatch claim is recorded
    assert json.loads(_transport_record(lab).read_text()) == {"mode": "local"}
    if not bound:
        _transport_record(lab).unlink()
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_MODE", "ssh")
    assert await lab.run() == {"status": "failed", "error_code": "BRIDGE_TRANSPORT_CHANGED"}
    assert lab.transport.calls == [] and local.calls == ["download"]
