"""One PDF per parent, one artifact binding, and caller provenance kept separate from evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from importlib import import_module
from unittest.mock import MagicMock

import pytest
from conftest import make_pdf
from pyzotero.errors import ResourceNotFoundError
from pyzotero.zotero import Zotero

from zotero_mcp.acquisition import ingest as ingest_module
from zotero_mcp.acquisition.ingest import ingest_paper
from zotero_mcp.acquisition.types import PipelineError, ProvenanceMetadata
from zotero_mcp.tools import ingest_paper_to_zotero as ingest_tool

DOI = "10.1234/paper"
OLD = make_pdf("publisher copy A")
NEW = make_pdf("publisher copy B")


@pytest.fixture(autouse=True)
def _private_lock_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOTERO_MCP_LOCK_DIR", str(tmp_path / "locks"))


def _pdf_child(key, filename, body=None, md5=True, link_mode="imported_file"):
    data = {
        "key": key,
        "itemType": "attachment",
        "parentItem": "EXISTING",
        "linkMode": link_mode,
        "contentType": "application/pdf",
        "filename": filename,
    }
    if md5 and body is not None:
        data["md5"] = hashlib.md5(body).hexdigest()
    return {"data": data}


def _zot(children, files):
    zot = MagicMock()
    # The lock is keyed by library identity and parent, like a real pyzotero client.
    zot.endpoint, zot.library_type, zot.library_id = "https://api.zotero.org", "users", "12345"
    zot.request.headers = {}
    zot.top.return_value = [{"data": {"key": "EXISTING", "DOI": DOI}}]
    zot.children.return_value = children

    def file(key):
        if key not in files:
            raise ResourceNotFoundError()
        return files[key]

    zot.file.side_effect = file
    return zot


def test_retry_with_other_publisher_copy_never_creates_second_pdf(tmp_path):
    """Reviewer repro: old.pdf exists; a retry resolves new.pdf with different bytes."""
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_pdf_child("ATTACH01", "old.pdf", OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_status == "failed"
    assert result.attachment_error.code == "ATTACHMENT_EXISTS_DIFFERENT_BYTES"
    assert result.attachment_error.recoverable is False
    assert result.attachment_key == "ATTACH01"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_identical_pdf_under_other_name_is_reused(tmp_path):
    path = tmp_path / "renamed.pdf"
    path.write_bytes(OLD)
    zot = _zot([_pdf_child("ATTACH01", "old.pdf", OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_status, result.attachment_key) == ("stored", "ATTACH01")
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


@pytest.mark.parametrize("link_mode", ["linked_file", "linked_url"])
def test_linked_pdf_child_counts_as_existing_pdf(tmp_path, link_mode):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_pdf_child("LINKED01", "elsewhere.pdf", md5=False, link_mode=link_mode)], {})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_error.code == "ATTACHMENT_EXISTS_LINKED"
    zot.create_items.assert_not_called()


def _child(key, filename, content_type, body=None, link_mode="imported_file"):
    child = _pdf_child(key, filename, body, md5=body is not None, link_mode=link_mode)
    child["data"]["contentType"] = content_type
    return child


@pytest.mark.parametrize("artifact_type", [None, "pdf"], ids=["sniffed", "verified-type"])
def test_pdf_named_bin_never_creates_a_second_pdf(tmp_path, artifact_type):
    """Reviewer repro: a bridge snapshot keeps the staged basename new.bin; old.pdf exists."""
    path = tmp_path / "new.bin"
    path.write_bytes(NEW)
    zot = _zot([_pdf_child("ATTACH01", "old.pdf", OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path, artifact_type=artifact_type)

    assert (result.attachment_status, result.attachment_error.code) == ("failed", "ATTACHMENT_EXISTS_DIFFERENT_BYTES")
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_new_pdf_named_bin_is_created_as_a_pdf(tmp_path):
    path = tmp_path / "new.bin"
    path.write_bytes(NEW)
    zot = _zot([], {})
    zot.create_items.side_effect = lambda items: {"successful": {"0": {"key": items[0]["key"]}}}

    ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path, artifact_type="pdf")

    assert zot.create_items.call_args.args[0][0]["contentType"] == "application/pdf"


def test_identical_bytes_under_untyped_name_are_reused(tmp_path):
    """Reviewer repro P1-N1: paper.bin (application/octet-stream) holds the same bytes."""
    path = tmp_path / "new.pdf"
    path.write_bytes(OLD)
    zot = _zot([_child("ATTACH01", "paper.bin", "application/octet-stream", OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_status, result.attachment_key) == ("stored", "ATTACH01")
    zot.file.assert_called_with("ATTACH01")
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_untyped_existing_pdf_without_digest_is_detected_by_its_bytes(tmp_path):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_child("BLOB0001", "download", "application/octet-stream")], {"BLOB0001": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_key, result.attachment_error.code) == ("BLOB0001", "ATTACHMENT_EXISTS_DIFFERENT_BYTES")
    zot.create_items.assert_not_called()


def test_untyped_non_pdf_sibling_does_not_block_the_pdf(tmp_path):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_child("DATA0001", "data.bin", "application/octet-stream")], {"DATA0001": b"\x00raw data"})
    zot.create_items.side_effect = lambda items: {"successful": {"0": {"key": items[0]["key"]}}}

    ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    zot.create_items.assert_called_once()


def _pdf_with_offset(tag):
    """A readable PDF whose header follows a leading newline (readers accept up to 1 KiB)."""
    return b"\n" + make_pdf(tag)


def test_newline_prefixed_pdf_still_counts_as_pdf(tmp_path):
    """Reviewer repro P1-N6 (a): ordinary old.pdf exists; direct ingest of newline-prefixed new.pdf."""
    body = _pdf_with_offset("offset incoming")
    path = tmp_path / "new.pdf"
    path.write_bytes(body)
    zot = _zot([_pdf_child("ATTACH01", "old.pdf", OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_error.code == "ATTACHMENT_EXISTS_DIFFERENT_BYTES"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_signature_after_offset_in_unnamed_file_is_a_pdf(tmp_path):
    path = tmp_path / "download"
    path.write_bytes(_pdf_with_offset("offset unnamed"))
    zot = _zot([_pdf_child("ATTACH01", "old.pdf", OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_error.code == "ATTACHMENT_EXISTS_DIFFERENT_BYTES"
    zot.create_items.assert_not_called()


def test_declared_pdf_without_digest_is_a_conflict_even_if_bytes_do_not_sniff(tmp_path):
    """Reviewer repro P1-N6 (b): existing newline-prefixed old.pdf (PDF MIME, no md5); incoming verified PDF."""
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    stored = b"\n" * 2000 + OLD  # header beyond the sniffing window
    zot = _zot([_pdf_child("LEGACY01", "old.pdf", md5=False)], {"LEGACY01": stored})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path, artifact_type="pdf")

    assert (result.attachment_key, result.attachment_error.code) == ("LEGACY01", "ATTACHMENT_EXISTS_DIFFERENT_BYTES")
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


@pytest.mark.parametrize("mime", ["application/x-pdf", "application/acrobat", "text/pdf", "Application/PDF"])
def test_pdf_ish_mime_counts_as_existing_pdf(tmp_path, mime):
    """Reviewer repro P1-3: old.bin with application/x-pdf vs verified new.bin."""
    path = tmp_path / "new.bin"
    path.write_bytes(NEW)
    zot = _zot([_child("ATTACH01", "old.bin", mime, OLD)], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path, artifact_type="pdf")

    assert (result.attachment_key, result.attachment_error.code) == ("ATTACH01", "ATTACHMENT_EXISTS_DIFFERENT_BYTES")
    zot.file.assert_not_called()  # the declared type alone decides; a digest is on record
    zot.create_items.assert_not_called()


@pytest.mark.parametrize("mime", ["application/x-download", "application/unknown", "application/force-download"])
def test_unknown_mime_with_digest_is_decided_by_stored_bytes(tmp_path, mime):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_child("BLOB0001", "file", mime, OLD)], {"BLOB0001": b"\n" + OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_key, result.attachment_error.code) == ("BLOB0001", "ATTACHMENT_EXISTS_DIFFERENT_BYTES")
    zot.file.assert_called_with("BLOB0001")
    zot.create_items.assert_not_called()


def test_unreadable_undetermined_sibling_fails_closed(tmp_path):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_child("BLOB0001", "file", "application/x-download", OLD)], {})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_key, result.attachment_error.code) == ("BLOB0001", "ATTACHMENT_CONFLICT")
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_declared_non_pdf_sibling_is_not_read(tmp_path):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_child("SNAP0001", "page.html", "text/html", b"<html>")], {})
    zot.create_items.side_effect = lambda items: {"successful": {"0": {"key": items[0]["key"]}}}

    ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    zot.create_items.assert_called_once()
    assert "SNAP0001" not in [c.args[0] for c in zot.file.call_args_list]


@pytest.mark.parametrize("link_mode", ["linked_file", "linked_url"])
@pytest.mark.parametrize("filename, content_type", [("copy.pdf", "application/pdf"), ("copy.bin", "")])
def test_linked_child_with_matching_digest_is_a_conflict_never_reused(tmp_path, link_mode, filename, content_type):
    """Reviewer repro P1-N2: a linked_file with the same MD5 and readable bytes must not be certified."""
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_child("LINKED01", filename, content_type, NEW, link_mode=link_mode)], {"LINKED01": NEW})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_status == "failed"
    assert (result.attachment_key, result.attachment_error.code) == ("LINKED01", "ATTACHMENT_EXISTS_LINKED")
    assert result.attachment_error.recoverable is False
    zot.file.assert_not_called()
    zot.create_items.assert_not_called()


def test_linked_child_with_matching_digest_blocks_non_pdf_too(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"plain text")
    body = b"plain text"
    zot = _zot([_child("LINKED01", "notes.txt", "text/plain", body, link_mode="linked_file")], {"LINKED01": body})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_error.code == "ATTACHMENT_EXISTS_LINKED"
    zot.create_items.assert_not_called()


def _run_with_deadline(function, seconds=10):
    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(value=function()), daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), "ingest blocked on the input file"
    return outcome["value"]


def test_fifo_input_fails_fast_without_reading(tmp_path):
    import os

    fifo = tmp_path / "paper.pdf"
    os.mkfifo(fifo)
    zot = _zot([], {})

    result = _run_with_deadline(lambda: ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=fifo))

    assert result.attachment_error.code == "ATTACHMENT_FILE_UNAVAILABLE"
    zot.upload_attachments.assert_not_called()


def test_device_input_is_refused_not_hashed_forever(tmp_path):
    zot = _zot([], {})

    result = _run_with_deadline(
        lambda: ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=ingest_module.Path("/dev/zero"))
    )

    assert result.attachment_error.code == "ATTACHMENT_FILE_UNAVAILABLE"


def test_oversized_input_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest_module, "_MAX_INGEST_BYTES", len(NEW) - 1)
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([], {})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_error.code == "ATTACHMENT_FILE_UNAVAILABLE"
    zot.upload_attachments.assert_not_called()


def test_empty_deterministic_child_is_not_completed_next_to_another_pdf(tmp_path):
    """An orphan child from a lost upload must not become a second PDF beside old.pdf."""
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    orphan_key = ingest_module._key("ordinary-ingest-attachment", "EXISTING", hashlib.sha256(NEW).hexdigest())
    orphan = _pdf_child(orphan_key, "new.pdf", md5=False)
    zot = _zot([_pdf_child("ATTACH01", "old.pdf", OLD), orphan], {"ATTACH01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_key, result.attachment_error.code) == ("ATTACH01", "ATTACHMENT_EXISTS_DIFFERENT_BYTES")
    zot.upload_attachments.assert_not_called()
    zot.create_items.assert_not_called()


def test_empty_deterministic_child_alone_is_completed(tmp_path):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    orphan_key = ingest_module._key("ordinary-ingest-attachment", "EXISTING", hashlib.sha256(NEW).hexdigest())
    files = {}
    zot = _zot([_pdf_child(orphan_key, "new.pdf", md5=False)], files)
    zot.upload_attachments.side_effect = lambda *a, **k: files.update({orphan_key: NEW})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert (result.attachment_status, result.attachment_key) == ("stored", orphan_key)
    zot.create_items.assert_not_called()


def test_legacy_pdf_without_md5_and_other_bytes_is_a_conflict(tmp_path):
    path = tmp_path / "new.pdf"
    path.write_bytes(NEW)
    zot = _zot([_pdf_child("LEGACY01", "old.pdf", md5=False)], {"LEGACY01": OLD})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_error.code == "ATTACHMENT_EXISTS_DIFFERENT_BYTES"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_concurrent_writer_for_same_parent_gets_busy(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(NEW)
    entered, release = threading.Event(), threading.Event()
    zot = _zot([], {})
    second = {}

    def slow_children(*args, **kwargs):
        entered.set()
        release.wait(5)
        return []

    zot.children.side_effect = slow_children
    zot.create_items.side_effect = RuntimeError("stop after the inventory")

    def first_writer():
        ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    thread = threading.Thread(target=first_writer)
    thread.start()
    try:
        assert entered.wait(5)
        other = _zot([], {})
        second["result"] = ingest_paper(other, other, title="Paper", doi=DOI, file_path=path)
    finally:
        release.set()
        thread.join(5)

    assert second["result"].attachment_error.code == "ZOTERO_LIBRARY_BUSY"
    assert second["result"].attachment_error.recoverable is True
    other.create_items.assert_not_called()
    other.upload_attachments.assert_not_called()


def test_lock_is_scoped_to_library_and_parent(tmp_path, monkeypatch):
    calls = []
    real = ingest_module._parent_lock

    def spy(zot, parent):
        calls.append(parent)
        return real(zot, parent)

    monkeypatch.setattr(ingest_module, "_parent_lock", spy)
    path = tmp_path / "paper.pdf"
    path.write_bytes(OLD)
    zot = _zot([_pdf_child("ATTACH01", "paper.pdf", OLD)], {"ATTACH01": OLD})
    assert ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path).attachment_status == "stored"
    assert calls == ["EXISTING"]
    assert len(list((tmp_path / "locks").iterdir())) == 1


def test_real_pyzotero_wire_retry_keeps_one_pdf(tmp_path):
    """Wire-level: second ingest with different bytes under the same DOI adds no child."""
    zot = Zotero("123", "group", "fixture-key")
    http = import_module(type(zot.client).__module__.split(".")[0])
    records, stored = [], {}
    version = 1

    def reply(body):
        return http.Response(200, json=body, headers={"Total-Results": str(len(body)), "Last-Modified-Version": "1"})

    def send(request):
        nonlocal version
        route, method = request.url.path, request.method
        if route == "/groups/123/items/top":
            return reply([{"data": {"key": "EXISTING", "itemType": "journalArticle", "DOI": DOI}}])
        if route == "/groups/123/items/EXISTING/children":
            return reply(records)
        if route == "/groups/123/items" and method == "POST":
            (draft,) = json.loads(request.content)
            records.append({"key": draft["key"], "data": draft})
            return reply({"successful": {"0": records[-1]}})
        for record in records:
            key = record["key"]
            if route == f"/groups/123/items/{key}/file":
                if method == "POST":
                    stored[key] = OLD
                    record["data"]["md5"] = hashlib.md5(OLD).hexdigest()
                    return reply({"exists": 1})
                if key in stored:
                    return http.Response(200, content=stored[key], headers={"Content-Type": "application/pdf"})
                return http.Response(404, text="missing")
        raise AssertionError(f"Unexpected HTTP operation {method} {route}")

    first_path, second_path = tmp_path / "a.pdf", tmp_path / "b.pdf"
    first_path.write_bytes(OLD)
    second_path.write_bytes(NEW)
    zot.client.close()
    with http.Client(transport=http.MockTransport(send)) as client:
        zot.client = client
        first = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=first_path)
        second = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=second_path)

    assert first.attachment_status == "stored"
    assert second.attachment_error.code == "ATTACHMENT_EXISTS_DIFFERENT_BYTES"
    assert len(records) == 1


# --- P1-6: one artifact binding ------------------------------------------------------


def test_file_that_differs_from_acquisition_binding_is_never_written(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(NEW)
    prov = ProvenanceMetadata(resolver_name="unpaywall", sha256=hashlib.sha256(OLD).hexdigest(), byte_count=len(OLD))
    zot = _zot([], {})

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path, provenance=prov)

    assert isinstance(result, PipelineError)
    assert result.code == "ARTIFACT_BINDING_MISMATCH"
    zot.create_items.assert_not_called()
    zot.upload_attachments.assert_not_called()


def test_readback_must_match_the_same_binding(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(NEW)
    zot = _zot([], {})

    def create(items):
        zot.children.return_value = [{"data": items[0]}]
        return {"successful": {"0": {"key": items[0]["key"]}}}

    zot.create_items.side_effect = create
    # Zotero hands back other bytes than the ones that were bound and uploaded.
    zot.file.side_effect = lambda key: OLD

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path)

    assert result.attachment_status == "failed"
    assert result.attachment_error.code == "ATTACHMENT_NOT_VERIFIED"


def test_recorded_digest_is_computed_not_trusted(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(NEW)
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = []
    zot.children.return_value = []
    zot.item_template.return_value = {"itemType": "journalArticle"}
    zot.create_items.side_effect = lambda items: {"successful": {"0": {"key": items[0]["key"]}}}
    zot.file.side_effect = lambda key: NEW

    result = ingest_paper(zot, zot, title="Paper", doi=DOI, file_path=path, provenance=ProvenanceMetadata())

    extra = zot.create_items.call_args_list[0].args[0][0]["extra"]
    assert f"sha256: {hashlib.sha256(NEW).hexdigest()}" in extra
    assert f"byte_count: {len(NEW)}" in extra
    assert result.provenance.sha256 == hashlib.sha256(NEW).hexdigest()


# --- P1-5: caller-supplied provenance ----------------------------------------------


def test_tool_never_records_caller_digest_or_authority_as_evidence(tmp_path, monkeypatch):
    path = tmp_path / "unrelated.pdf"
    path.write_bytes(NEW)
    captured = {}

    def fake_ingest(**kwargs):
        captured.update(kwargs)
        return ingest_module.IngestResult(item_key="ITEM0001")

    monkeypatch.setattr(ingest_tool, "ingest_paper", fake_ingest)
    monkeypatch.setattr(ingest_tool, "_get_write_client", lambda ctx: (MagicMock(), MagicMock()))
    claims = "\n".join(
        [
            "resolver_name: unpaywall",
            "license: cc-by",
            "access_source: oa",
            f"sha256: {'0' * 64}",
            "byte_count: 12",
            "artifact_type: pdf",
            "has_fulltext: true",
        ]
    )
    ingest_tool.ingest_paper_to_zotero(title="Paper", file_path=str(path), provenance=claims)

    prov = captured["provenance"]
    assert prov.sha256 is None and prov.byte_count is None
    assert prov.resolver_name is None and prov.license is None and prov.access_source is None
    assert (prov.artifact_type, prov.has_fulltext) == ("pdf", True)
    assert captured["caller_assertions"] == {"resolver_name": "unpaywall", "license": "cc-by", "access_source": "oa"}


def test_caller_assertions_are_labeled_in_the_item(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(NEW)
    zot = MagicMock()
    zot.request.headers = {}
    zot.top.return_value = []
    zot.children.return_value = []
    zot.item_template.return_value = {"itemType": "journalArticle"}
    zot.create_items.side_effect = lambda items: {"successful": {"0": {"key": items[0]["key"]}}}
    zot.file.side_effect = lambda key: NEW

    ingest_paper(
        zot,
        zot,
        title="Paper",
        doi=DOI,
        file_path=path,
        caller_assertions={"resolver_name": "unpaywall", "license": "cc-by"},
    )

    extra = zot.create_items.call_args_list[0].args[0][0]["extra"]
    lines = extra.splitlines()
    assert "caller_asserted_resolver_name: unpaywall" in lines
    assert "caller_asserted_license: cc-by" in lines
    assert not any(line.startswith(("resolver_name:", "license:")) for line in lines)


# --- P1-6: acquisition side --------------------------------------------------------


def _owned(tmp_path, body, declared_sha, declared_size):
    from types import SimpleNamespace

    owned = tmp_path / "owned.pdf"
    owned.write_bytes(body)
    return SimpleNamespace(file_path=str(owned), sha256=declared_sha, size_bytes=declared_size)


def _resolution():
    from zotero_mcp.acquisition.types import AccessLocation, AccessResolution

    location = AccessLocation(url="", access_method="institutional")
    return AccessResolution("doi", DOI, [location], location, {"title": "Paper"})


@pytest.mark.parametrize(
    "declared_sha, declared_size, code",
    [
        (hashlib.sha256(OLD).hexdigest(), len(NEW), "ARTIFACT_HASH_MISMATCH"),
        (hashlib.sha256(NEW).hexdigest(), len(NEW) + 1, "ARTIFACT_SIZE_MISMATCH"),
    ],
    ids=["hash", "size"],
)
def test_durable_output_must_equal_its_receipt(tmp_path, monkeypatch, declared_sha, declared_size, code):
    from zotero_mcp.tools import acquire_paper as acquire_module

    ingest = MagicMock()
    monkeypatch.setattr(acquire_module, "ingest_paper", ingest)
    result = _owned(tmp_path, NEW, declared_sha, declared_size)
    out = asyncio.run(
        acquire_module._owned_bridge_output(None, _resolution(), DOI, result, ProvenanceMetadata(), "Downloaded", True)
    )
    assert (out["status"], out["error_code"]) == ("failed", code)
    ingest.assert_not_called()


def test_durable_output_passes_its_binding_to_ingest(tmp_path, monkeypatch):
    from zotero_mcp.tools import acquire_paper as acquire_module

    seen = {}

    def fake_ingest(**kwargs):
        seen.update(kwargs)
        return ingest_module.IngestResult(item_key="ITEM0001", attachment_status="stored")

    monkeypatch.setattr(acquire_module, "ingest_paper", fake_ingest)
    monkeypatch.setattr(acquire_module, "_get_write_client", lambda ctx: (MagicMock(), MagicMock()))
    result = _owned(tmp_path, NEW, hashlib.sha256(NEW).hexdigest(), len(NEW))
    out = asyncio.run(
        acquire_module._owned_bridge_output(None, _resolution(), DOI, result, ProvenanceMetadata(), "Downloaded", True)
    )
    assert out["status"] == "complete"
    assert seen["artifact_type"] == "pdf"
    assert seen["provenance"].sha256 == hashlib.sha256(NEW).hexdigest()
    assert seen["provenance"].byte_count == len(NEW)
