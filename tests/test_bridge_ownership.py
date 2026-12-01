"""Synthetic ownership fixture with the producer's real frozen SQLite boundary."""

import dataclasses
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult
from zotero_mcp.acquisition.bridge_ownership import (
    MAX_PDF,
    BridgeOwnershipError,
    BridgeOwnershipStore,
)

REQ = "11111111-1111-4111-8111-111111111111"
TID = "22222222-2222-4222-8222-222222222222"
PDF = b"%PDF-1.7\nsynthetic ownership fixture\n%%EOF"
START = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)
POLICY = "a" * 64
END = "2026-12-02T01:15:00.000Z"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def packed(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


@pytest.fixture
def sample(tmp_path):
    producer = tmp_path / "publisher"
    owner = tmp_path / "consumer"
    producer.mkdir(mode=0o700)
    owner.mkdir(mode=0o700)
    stage = producer / "stage"
    stage.mkdir(mode=0o700)
    pdf = stage / (TID + ".pdf")
    pdf.write_bytes(PDF)
    pdf.chmod(0o600)
    gate = producer / "transfer-gate-v1.sqlite3"
    with closing(sqlite3.connect(gate)) as con:
        con.execute("CREATE TABLE gate_v1(id INTEGER PRIMARY KEY CHECK(id=1))")
        con.execute("INSERT INTO gate_v1 VALUES(1)")
        con.commit()
    db = producer / "transfers-v1.sqlite3"
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "CREATE TABLE rows(profile_id,request_id,transfer_id,state,stage_name,"
            "sha256,size_bytes,expires_at,policy_sha256)"
        )
        con.execute("CREATE VIEW transfer_adoption_v1 AS SELECT * FROM rows")
        con.execute(
            "INSERT INTO rows VALUES(?,?,?,?,?,?,?,?,?)",
            ("family", REQ, TID, "staged", pdf.name, sha(PDF), len(PDF), END, POLICY),
        )
        con.commit()
    db.chmod(0o600)
    gate.chmod(0o600)
    result = BridgeDownloadResult(
        status="complete",
        auth_state="ready",
        contract_version="2.0.0",
        request_id=REQ,
        transfer_id=TID,
        file_path=str(pdf),
        error_code=None,
        sha256=sha(PDF),
        size_bytes=len(PDF),
        content_type="application/pdf",
        final_url="https://fixture.example/p.pdf",
        ack_required=True,
        expires_at=END,
    )

    def store(at=START, *, policy_sha256=POLICY, now=None, **opts):
        return BridgeOwnershipStore(
            producer,
            owner,
            "family",
            "fixture",
            policy_sha256=policy_sha256,
            now=now or (lambda: at),
            **opts,
        )

    return owner, producer, result, store


def test_verified_receipt_survives_missing_stage_and_original_ttl(sample):
    owner, producer, result, store = sample
    saved = store().adopt(result)
    assert saved.object_path.read_bytes() == PDF
    common = dict(
        version=1,
        profile_id="family",
        owner_store_id="fixture",
        request_id=REQ,
        transfer_id=TID,
        sha256=sha(PDF),
        size_bytes=len(PDF),
    )
    expected_intent = packed(
        dict(common, kind="adoption_intent", expires_at=END, admitted_at="2026-12-02T01:00:00.000Z")
    )
    intent = owner / "intents" / (TID + ".json")
    receipt = owner / "receipts" / (TID + ".json")
    assert intent.read_bytes() == expected_intent
    expected_receipt = packed(dict(common, kind="owned_pdf", intent_sha256=sha(expected_intent)))
    assert receipt.read_bytes() == expected_receipt and saved.receipt_sha256 == sha(
        expected_receipt
    )
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in (intent, receipt, saved.object_path))
    assert not list((owner / "partial").iterdir())
    Path(result.file_path).unlink()
    with closing(sqlite3.connect(producer / "transfers-v1.sqlite3")) as con:
        con.execute("UPDATE rows SET state='accepted'")
        con.commit()
    assert store(START + timedelta(days=30)).resume_adoption("family", REQ, TID) == saved
    assert store().resume_if_admitted(REQ) == saved
    assert store().lookup_transfer_id(REQ) == TID
    saved.object_path.write_bytes(b"%PDF-damaged")
    with pytest.raises(BridgeOwnershipError, match="STORAGE_FAILURE"):
        store().resume_adoption("family", REQ, TID)
    assert receipt.read_bytes() == expected_receipt


def test_durable_owner_object_can_finish_receipt_after_expiry(sample):
    owner, _, result, store = sample

    class StopHere(Exception):
        pass

    def stop():
        raise StopHere

    with pytest.raises(StopHere):
        store(after_object_publish=stop).adopt(result)
    assert (owner / "objects" / (TID + ".pdf")).read_bytes() == PDF
    assert not list((owner / "receipts").iterdir())
    Path(result.file_path).unlink()
    saved = store(START + timedelta(hours=1)).resume_if_admitted(REQ)
    assert saved and saved.object_path.read_bytes() == PDF
    assert len(list((owner / "receipts").iterdir())) == 1


def test_expiry_without_durable_object_never_restarts_copy(sample):
    owner, _, result, store = sample
    assert store().resume_if_admitted(REQ) is None
    Path(result.file_path).write_bytes(b"%PDF!")
    with pytest.raises(BridgeOwnershipError, match="STORAGE_FAILURE"):
        store().adopt(result)
    assert (owner / "intents" / (TID + ".json")).is_file()
    Path(result.file_path).write_bytes(PDF)
    part = owner / "partial" / (TID + ".pdf.part")
    part.write_bytes(PDF[:9])
    part.chmod(0o600)
    with pytest.raises(BridgeOwnershipError, match="TRANSFER_EXPIRED"):
        store(START + timedelta(minutes=15)).resume_adoption("family", REQ, TID)
    assert (
        not part.exists()
        and not list((owner / "objects").iterdir())
        and not list((owner / "receipts").iterdir())
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"sha256": "e" * 64},
        {"size_bytes": True},
        {"expires_at": "2026-12-03T00:00:00.000Z"},
        {"file_path": "/unregistered.pdf"},
        {"ack_required": False},
        {"auth_state": "missing"},
        {"content_type": "text/html"},
        {"contract_version": "1.0.0"},
        {"status": "failed"},
    ],
)
def test_mismatched_response_creates_no_intent(sample, changes):
    owner, _, result, store = sample
    with pytest.raises(BridgeOwnershipError):
        store().adopt(dataclasses.replace(result, **changes))
    assert not list((owner / "intents").iterdir())


def test_forbidden_links_and_foreign_stage_survive_failure(sample):
    owner, producer, result, store = sample
    sentinel = producer / "stage" / "other.pdf"
    sentinel.write_bytes(PDF)
    sentinel.chmod(0o600)
    src = Path(result.file_path)
    src.unlink()
    src.symlink_to(sentinel)
    with pytest.raises(BridgeOwnershipError):
        store().adopt(result)
    assert sentinel.read_bytes() == PDF and src.is_symlink()
    temp = owner / "partial" / (TID + ".pdf.part")
    temp.symlink_to(sentinel)
    with pytest.raises(BridgeOwnershipError):
        store().resume_adoption("family", REQ, TID)
    assert temp.is_symlink() and sentinel.read_bytes() == PDF


def test_orphan_receipt_and_rejected_rows_do_not_create_ownership(sample):
    owner, producer, result, store = sample
    with closing(sqlite3.connect(producer / "transfers-v1.sqlite3")) as db:
        db.execute("UPDATE rows SET state='rejected'")
        db.commit()
    with pytest.raises(BridgeOwnershipError, match="ACK_CONFLICT"):
        store().adopt(result)
    assert not list((owner / "objects").iterdir())
    path = owner / "receipts" / (TID + ".json")
    path.write_bytes(b"{}")
    path.chmod(0o600)
    with pytest.raises(BridgeOwnershipError, match="STORAGE_FAILURE"):
        store().resume_if_admitted(REQ)
    assert path.read_bytes() == b"{}"


def test_partial_publication_link_reconciliation(sample):
    owner, _, result, store = sample
    saved = store().adopt(result)
    temp = owner / "partial" / (TID + ".pdf.part")
    os.link(saved.object_path, temp)
    assert store().resume_adoption("family", REQ, TID) == saved
    assert not temp.exists() and saved.object_path.stat().st_nlink == 1


def test_gate_timeout_and_foreign_scope(sample):
    _, producer, result, store = sample
    with closing(
        sqlite3.connect(producer / "transfer-gate-v1.sqlite3", isolation_level=None)
    ) as other:
        other.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        with pytest.raises(BridgeOwnershipError, match="STORAGE_FAILURE"):
            store().adopt(result)
        assert 1.8 <= time.monotonic() - start < 4
    with pytest.raises(BridgeOwnershipError, match="TRANSFER_NOT_FOUND"):
        store().resume_adoption("other", REQ, TID)
    assert store().lookup_transfer_id("33333333-3333-4333-8333-333333333333") is None


@pytest.mark.parametrize("extra", [0, 1])
def test_size_boundary(sample, extra):
    owner, producer, result, store = sample
    content = PDF.ljust(MAX_PDF + extra, b" ")
    Path(result.file_path).write_bytes(content)
    with closing(sqlite3.connect(producer / "transfers-v1.sqlite3")) as db:
        db.execute("UPDATE rows SET sha256=?,size_bytes=?", (sha(content), len(content)))
        db.commit()
    result = dataclasses.replace(result, sha256=sha(content), size_bytes=len(content))
    if extra:
        with pytest.raises(BridgeOwnershipError):
            store().adopt(result)
        assert not list((owner / "receipts").iterdir())
    else:
        assert store().adopt(result).object_path.stat().st_size == MAX_PDF


@pytest.mark.parametrize("accepted", [False, True])
def test_policy_mismatch_rejects_initial_admission_and_receipt_replay(sample, accepted):
    owner, producer, result, store = sample
    mismatched = store(policy_sha256="b" * 64)
    with pytest.raises(BridgeOwnershipError, match="INVALID_REQUEST"):
        mismatched.adopt(result)
    assert not list(owner.iterdir())
    saved = store().adopt(result)
    if accepted:
        with closing(sqlite3.connect(producer / "transfers-v1.sqlite3")) as con:
            con.execute("UPDATE rows SET state='accepted'")
            con.commit()
        Path(result.file_path).unlink()
    for call in (
        lambda: mismatched.adopt(result),
        lambda: mismatched.resume_if_admitted(REQ),
        lambda: mismatched.resume_adoption("family", REQ, TID),
        lambda: mismatched.lookup_transfer_id(REQ),
    ):
        with pytest.raises(BridgeOwnershipError, match="INVALID_REQUEST"):
            call()
    assert store().resume_if_admitted(REQ) == saved


@pytest.mark.parametrize("valid_reads,intent_exists", [(1, False), (2, True)])
def test_expiry_at_intent_publication_or_copy_start(sample, valid_reads, intent_exists):
    owner, _, result, store = sample
    times = iter([START] * valid_reads + [START + timedelta(minutes=15)])
    with pytest.raises(BridgeOwnershipError, match="TRANSFER_EXPIRED"):
        store(now=lambda: next(times)).adopt(result)
    assert (owner / "intents" / (TID + ".json")).exists() is intent_exists
    assert not list((owner / "objects").iterdir())
    assert not list((owner / "receipts").iterdir())


def test_moved_object_directory_cannot_publish_receipt(sample):
    owner, _, result, store = sample

    def move_owned_objects():
        (owner / "objects").rename(owner / "retained-objects")
        (owner / "objects").mkdir(mode=0o700)

    with pytest.raises(BridgeOwnershipError, match="STORAGE_FAILURE"):
        store(after_object_publish=move_owned_objects).adopt(result)
    assert not list((owner / "receipts").iterdir())
    assert (owner / "retained-objects" / (TID + ".pdf")).read_bytes() == PDF


def test_digest_matched_malformed_pdf_header_cannot_publish_object(sample):
    owner, producer, result, store = sample
    malformed = PDF.replace(b"%PDF-", b"%PDFx", 1)
    Path(result.file_path).write_bytes(malformed)
    with closing(sqlite3.connect(producer / "transfers-v1.sqlite3")) as con:
        con.execute("UPDATE rows SET sha256=?", (sha(malformed),))
        con.commit()
    with pytest.raises(BridgeOwnershipError, match="STORAGE_FAILURE"):
        store().adopt(dataclasses.replace(result, sha256=sha(malformed)))
    assert not list((owner / "objects").iterdir())
    assert not list((owner / "receipts").iterdir())
