import dataclasses
import hashlib
import importlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from test_institutional_identity import DOI, TITLE, pdf
from test_verified_bridge_acquisition import JOB, TRANSFER, acknowledgement
from test_verified_bridge_acquisition import store as ownership_store  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent / "e2e_ssh"))
from fake_zotero import FakeZotero  # noqa: E402

from zotero_mcp.acquisition.config import AcquisitionConfig, InstitutionalConfig

tool = importlib.import_module("zotero_mcp.tools.acquire_paper")
mode = importlib.import_module("zotero_mcp.acquisition.verified_institutional")


@pytest.fixture
def case(ownership_store, monkeypatch, tmp_path):  # noqa: F811
    store = ownership_store
    profile = {
        "version": 1,
        "job_id": JOB,
        "doi": DOI,
        "title": TITLE,
        "session_name": "institution",
        "rights_reference": "fixture-license",
        "expires_at": "2099-01-01T00:00:00Z",
        "publisher_pdf_url": "https://journal.example/paper/123.pdf",
        "proxy_suffix": "campus.example",
        "transfer_policy_sha256": store.policy_sha256,
    }
    path = tmp_path / "scope.json"
    path.write_text(json.dumps(profile))
    path.chmod(0o600)
    monkeypatch.setenv("ZOTERO_VERIFIED_INSTITUTIONAL_PROFILE", str(path))
    for key, val in {
        "PRODUCER_ROOT": store.producer_root,
        "OWNER_ROOT": store.owner_root,
        "PROFILE_ID": store.profile_id,
        "OWNER_STORE_ID": store.owner_store_id,
        "POLICY_SHA256": store.policy_sha256,
    }.items():
        monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_" + key, str(val))
    monkeypatch.setenv("ZOTERO_BRIDGE_TOKEN", "x" * 32)
    # Acquisition-only unless a test asks for ingest. Every job still reads its
    # target library for the DOI preflight (a file-backed fake here).
    monkeypatch.setenv("ZOTERO_MCP_LOCK_DIR", str(tmp_path / "locks"))
    library = FakeZotero(tmp_path / "zotero.json")
    monkeypatch.setattr(tool, "_get_write_client", lambda ctx: (library, library))
    config = AcquisitionConfig(
        auto_ingest=False,
        institutional_access=InstitutionalConfig(
            enabled=True, provider="ezproxy", ezproxy_prefix=profile["proxy_suffix"]
        ),
    )
    monkeypatch.setattr(tool, "load_acquisition_config", lambda: config)
    monkeypatch.setattr(tool, "resolve_access", AsyncMock(side_effect=AssertionError("unexpected resolver")))
    body = pdf(info_doi=DOI)
    remote = dict(body=body, downloads=0, acks=0, lose_ack=False)
    url = "https://journal-example.campus.example/paper/123.pdf"

    def post(endpoint, *, json, **kwargs):
        if endpoint.endswith("/ack"):
            remote["acks"] += 1
            with sqlite3.connect(store.producer_root / "transfers-v1.sqlite3") as db:
                db.execute("UPDATE transfers SET state='accepted' WHERE transfer_id=?", (TRANSFER,))
            (store.producer_root / "stage" / (TRANSFER + ".pdf")).unlink(missing_ok=True)
            if remote["lose_ack"] and remote["acks"] == 1:
                raise httpx.RemoteProtocolError("fixture lost ACK")
            return httpx.Response(200, json=acknowledgement(json["request_id"], already=remote["acks"] > 1))
        assert endpoint.endswith("/bridge/download") and json["candidate_url"] == url
        assert json["allowed_domains"] == ["journal-example.campus.example"]
        assert json["timeout_ms"] == 60000
        remote["downloads"] += 1
        assert remote["downloads"] == 1
        if remote.get("denied"):
            return httpx.Response(
                403,
                json={
                    "contract_version": "2.0.0",
                    "request_id": json["request_id"],
                    "status": "failed",
                    "auth_state": "unchecked",
                    "error_code": "ACCESS_DENIED",
                    "message": "Destination denied access.",
                },
            )
        file = store.producer_root / "stage" / (TRANSFER + ".pdf")
        file.write_bytes(remote["body"])
        file.chmod(0o600)
        size = file.stat().st_size
        digest = remote.get("digest", hashlib.sha256(remote["body"]).hexdigest())
        expiry = (
            (datetime.now(timezone.utc) + timedelta(minutes=10))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        with sqlite3.connect(store.producer_root / "transfers-v1.sqlite3") as db:
            db.execute(
                "INSERT INTO transfers VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    store.profile_id,
                    json["request_id"],
                    TRANSFER,
                    "staged",
                    file.name,
                    digest,
                    size,
                    expiry,
                    store.policy_sha256,
                ),
            )
        return httpx.Response(
            200,
            json={
                "contract_version": "2.0.0",
                "request_id": json["request_id"],
                "transfer_id": TRANSFER,
                "status": "complete",
                "auth_state": "ready",
                "sha256": digest,
                "size_bytes": size,
                "file_path": str(file),
                "content_type": "application/pdf",
                "final_url": remote.get("url", url),
                "expires_at": expiry,
                "ack_required": True,
                "error_code": None,
            },
        )

    monkeypatch.setattr(httpx, "post", post)

    async def run(**kwargs):
        return await tool.acquire_paper(
            **(
                {"identifier": DOI, "session_name": "institution", "bridge_job_id": JOB, "verified_institutional": True}
                | kwargs
            )
        )

    return run, remote, path


@pytest.mark.asyncio
async def test_acquisition_only_reopens_without_publisher_or_zotero_writes(case, tmp_path):
    run, remote, _ = case
    one = await run()
    assert one["status"] == "complete", one
    assert one["ack_boundary"] == "verified_owner_pdf" and "library_receipt" not in one
    assert one["provenance"]["doi"] == DOI and one["provenance"]["route"] == "ezproxy"
    assert one["provenance"]["transfer_id"] == TRANSFER and one["provenance"]["size_bytes"] == len(remote["body"])
    assert hashlib.sha256(Path(one["file_path"]).read_bytes()).hexdigest() == one["provenance"]["sha256"]
    assert await run() == one and remote["downloads"] == remote["acks"] == 1
    assert FakeZotero(tmp_path / "zotero.json").summary(DOI)["writes"] == []
    Path(one["file_path"]).write_bytes(b"changed")
    assert (await run())["status"] == "failed" and remote["downloads"] == 1


@pytest.mark.asyncio
async def test_omitted_auto_ingest_follows_the_configuration(case, monkeypatch, tmp_path):
    run, remote, _ = case
    config = tool.load_acquisition_config()
    monkeypatch.setattr(tool, "load_acquisition_config", lambda: dataclasses.replace(config, auto_ingest=True))
    done = await run()
    assert done["status"] == "complete" and done["library_receipt"]["zotero_attachment_key"]
    assert FakeZotero(tmp_path / "zotero.json").summary(DOI)["pdfs"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_ingest", [None, False])
async def test_acquisition_only_job_for_a_stored_doi_sends_no_publisher_request(case, tmp_path, auto_ingest):
    """Review P1: a verified PDF exists; a new acquisition-only job must stop at the preflight."""
    from zotero_mcp.acquisition.ingest import ingest_paper

    run, remote, _ = case
    stored = tmp_path / "stored.pdf"
    stored.write_bytes(remote["body"])
    library = FakeZotero(tmp_path / "zotero.json")
    assert ingest_paper(library, library, title=TITLE, doi=DOI, file_path=stored).attachment_status == "stored"
    writes = len(library.summary(DOI)["writes"])
    result = await run(auto_ingest=auto_ingest)
    assert result["status"] == "duplicate", result
    assert remote["downloads"] == 0 and len(library.summary(DOI)["writes"]) == writes


@pytest.mark.asyncio
async def test_acquisition_only_without_a_readable_library_sends_nothing(case, monkeypatch):
    run, remote, _ = case

    def unreadable(ctx):
        raise RuntimeError("no Zotero client")

    monkeypatch.setattr(tool, "_get_write_client", unreadable)
    assert await run(auto_ingest=False) == {"status": "failed", "error_code": "ZOTERO_LIBRARY_UNAVAILABLE"}
    assert remote["downloads"] == 0


@pytest.mark.asyncio
async def test_library_failure_is_never_reported_as_success(case, monkeypatch, tmp_path):
    # Download and persistence are separate: a verified, acknowledged download
    # whose library write cannot be verified fails the call with no receipt.
    # The library is written only through ingest_paper (Linux is the only writer).
    run, remote, path = case
    library = importlib.import_module("zotero_mcp.acquisition.institutional_library")
    monkeypatch.setattr(library, "store_verified_pdf", Mock(side_effect=AssertionError("not this path")))
    monkeypatch.setenv("ZOTERO_MCP_LOCK_DIR", str(tmp_path / "locks"))
    zot = FakeZotero(tmp_path / "zotero.json")
    lost = Mock(side_effect=RuntimeError("upload lost"))
    with monkeypatch.context() as patch:
        patch.setattr(zot, "upload_attachments", lost)
        patch.setattr(tool, "_get_write_client", lambda ctx: (zot, zot))
        result = await run(auto_ingest=True)

    assert result == {"status": "failed", "error_code": "ATTACHMENT_NOT_VERIFIED"}
    assert remote["downloads"] == 1 and remote["acks"] == 1

    # The retry reuses the acknowledged owner copy and the deterministic attachment.
    monkeypatch.setattr(tool, "_get_write_client", lambda ctx: (zot, zot))
    done = await run(auto_ingest=True)
    assert done["status"] == "complete" and remote["downloads"] == remote["acks"] == 1
    stored = zot.summary(DOI)
    assert (stored["parents"], stored["pdfs"], stored["notes"]) == (1, 1, 1)
    assert stored["pdf_sha256"] == [hashlib.sha256(remote["body"]).hexdigest()]
    assert done["library_receipt"]["zotero_attachment_key"] and done["provenance"]["route"] == "ezproxy"


@pytest.mark.asyncio
async def test_a_legacy_library_enrollment_is_refused_before_transport(case):
    """The old local-instance block cannot name the Web API destination: refused, not migrated."""
    run, remote, path = case
    profile = json.loads(path.read_text())
    profile["library"] = {
        "collection_key": "ABCD2345",
        "zotero_port": 23120,
        "zotero_server_id": "Abcde1234567",
        "storage_root": "/absolute/private/isolated-library/storage",
    }
    path.write_text(json.dumps(profile))
    for ingest in (True, False):
        assert await run(auto_ingest=ingest) == {"status": "failed", "error_code": "ZOTERO_DESTINATION_MISMATCH"}
    assert remote["downloads"] == remote["acks"] == 0


@pytest.mark.asyncio
async def test_lost_ack_uses_original_verified_file(case):
    run, remote, _ = case
    remote["lose_ack"] = True
    assert (await run())["status"] == "failed"
    assert (await run())["status"] == "complete"
    assert (remote["downloads"], remote["acks"]) == (1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["wrong", "missing", "html", "digest", "url", "denied"])
async def test_refusal_is_fenced_and_never_acknowledged(case, fault):
    run, remote, _ = case
    if fault in ("wrong", "missing", "html"):
        remote["body"] = {"wrong": pdf(info_doi="10.9999/wrong"), "missing": pdf(), "html": b"<html>Login</html>"}[
            fault
        ]
    elif fault == "digest":
        remote["digest"] = "3" * 64
    elif fault == "url":
        remote["url"] = "https://elsewhere.example/a.pdf"
    else:
        remote["denied"] = True
    first = await run()
    assert first["status"] == "failed" and "file_path" not in first
    assert await run() == first and (remote["downloads"], remote["acks"]) == (1, 0)


@pytest.mark.asyncio
async def test_incompatible_or_expired_scope_precedes_transport(case):
    run, remote, path = case
    assert (await run(identifier="10.9999/else"))["status"] == "failed"
    spec = json.loads(path.read_text())
    spec["expires_at"] = "2000-01-01T00:00:00Z"
    path.write_text(json.dumps(spec))
    assert (await run())["error_code"] == "INSTITUTIONAL_SCOPE_EXPIRED" and remote["downloads"] == 0


@pytest.mark.asyncio
async def test_missing_reply_after_dispatch_never_redownloads(case, monkeypatch):
    run, remote, _ = case
    previous = mode._event

    def after_download(store, job, kind, proposed=None):
        if kind == "response" and proposed is not None:
            raise OSError("lost result")
        return previous(store, job, kind, proposed)

    with monkeypatch.context() as patch:
        patch.setattr(mode, "_event", after_download)
        assert (await run())["status"] == "failed"
    assert (await run())["error_code"] == "BRIDGE_DISPATCH_UNCERTAIN"
    assert (remote["downloads"], remote["acks"]) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,expected",
    [
        ("enrolled", "complete"),
        ("citation_in_prose", "failed"),
        ("two_identifiers", "failed"),
        ("concatenated_identifiers", "failed"),
        ("incorrect_volume", "failed"),
        ("different_title", "failed"),
        ("no_info_title", "failed"),
        ("conflicting_info", "failed"),
        ("conflicting_xmp", "failed"),
        ("body_only", "failed"),
        ("changed_registry", "failed"),
    ],
)
async def test_subject_publication_identity_through_acquisition(case, variant, expected):
    from test_institutional_identity import xml

    run, remote, path = case
    spec = json.loads(path.read_text())
    spec["subject_citation"] = {"journal": "Fictional Instrument Letters", "year": 1998, "volume": 12, "issue": 4}
    path.write_text(json.dumps(spec))
    prefix = "Fictional Instrument Letters;1998;12;4;"
    subject = prefix + DOI
    options = {}
    if variant == "citation_in_prose":
        subject = "Related work cited by this article: " + DOI
    elif variant == "two_identifiers":
        subject += ";10.5555/other"
    elif variant == "concatenated_identifiers":
        subject += "/10.5555/other"
    elif variant == "incorrect_volume":
        subject = subject.replace(";12;", ";13;")
    elif variant == "different_title":
        options["info_title"] = "An unrelated title"
    elif variant == "no_info_title":
        options.update(info_title=None, xmp=xml(f"<dc:title>{TITLE}</dc:title>"))
    elif variant == "conflicting_info":
        options["info_doi"] = "10.5555/other"
    elif variant == "conflicting_xmp":
        options["xmp"] = xml("<prism:doi>10.5555/other</prism:doi>")
    elif variant == "body_only":
        subject = ""
    elif variant == "changed_registry":
        spec["subject_citation"]["year"] = 1997
        path.write_text(json.dumps(spec))

    remote["body"] = pdf(subject=subject, **options)
    first = await run()
    assert first["status"] == expected, first
    if expected == "complete":
        assert first["provenance"]["article"] == {
            "doi": DOI,
            "doi_source": "pdf.info.subject.citation",
            "title": TITLE,
            "title_source": "pdf.info.title",
        }
        assert (
            hashlib.sha256(Path(first["file_path"]).read_bytes()).hexdigest()
            == hashlib.sha256(remote["body"]).hexdigest()
        )
    else:
        assert "file_path" not in first and "library_receipt" not in first
    assert await run() == first
    assert remote["downloads"] == 1 and remote["acks"] == int(expected == "complete")


@pytest.mark.asyncio
async def test_malformed_citation_enrollment_precedes_dispatch(case):
    run, remote, path = case
    spec = json.loads(path.read_text())
    spec["subject_citation"] = {"journal": "A citation; more", "year": 1998, "volume": 12, "issue": 4}
    path.write_text(json.dumps(spec))
    assert (await run())["error_code"] == "INVALID_REQUEST"
    assert remote["downloads"] == 0


@pytest.mark.asyncio
async def test_an_ezproxy_v1_profile_is_refused_in_ssh_mode_before_any_ssh(case, monkeypatch, tmp_path):
    """Review delta4 P1: only the publisher_direct (v2) route reaches the Mac over SSH; v1 stays local."""
    from zotero_mcp.acquisition import ssh_bridge_client

    run, remote, _ = case
    started = []
    monkeypatch.setattr(ssh_bridge_client.SshTransport, "from_environment", classmethod(lambda cls: started.append(1)))
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_MODE", "ssh")
    monkeypatch.setenv("ZOTERO_VERIFIED_INSTITUTIONAL_DIRECT_HOSTS", "")
    result = await run()
    assert result == {"status": "failed", "error_code": "SSH_ROUTE_PUBLISHER_DIRECT_ONLY"}
    assert started == [] and remote["downloads"] == 0
    # The same v1 job still works over the local HTTP bridge in local mode.
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_MODE", "local")
    local = await run()
    assert local["status"] == "complete", local
    assert remote["downloads"] == 1
