"""Exercise the Zotero 10 writable local API shape with a disposable loopback library."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

from zotero_mcp.acquisition.institutional_library import LibraryVerificationError, store_verified_pdf

DOI = "10.5555/local-fixture"
BODY = b"%PDF-1.4\nsynthetic file contents\n%%EOF\n"
SERVER = "LocalFixture"
COLL = "CCC22222"
TOKEN = "a" * 32


class ZoteroFixture:
    def __init__(self, directory):
        self.directory = directory
        self.records = {}
        self.upload = None
        self.created = []
        self.posts = []
        self.cut = None
        self.location_override = None
        self.server_id = SERVER

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, data=None, **headers):
                body = b"" if data is None else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Zotero-Server-ID", fixture.server_id)
                self.send_header("Content-Length", str(len(body)))
                for key, value in headers.items():
                    self.send_header(key, str(value))
                self.end_headers()
                self.wfile.write(body)

            @staticmethod
            def row(data):
                return {"key": data["key"], "version": 3, "data": dict(data, version=3)}

            def do_GET(self):
                assert self.headers.get("Zotero-API-Key") is None
                path = self.path.split("?")[0].split("/")
                assert path[:4] == ["", "api", "users", "0"] and self.headers["Zotero-Server-ID"] == SERVER
                if path[4:] == ["collections", COLL]:
                    return self.respond(200, self.row({"key": COLL, "name": "Fixture"}))
                key = path[5]
                if path[-1] in ("top", "children"):
                    selected = [
                        x
                        for x in fixture.records.values()
                        if x.get("parentItem") == (key if path[-1] == "children" else None)
                    ]
                    return self.respond(200, [self.row(x) for x in selected], **{"Total-Results": len(selected)})
                if path[-1] == "file":
                    stored = fixture.directory / key / fixture.records[key]["filename"]
                    return self.respond(302, Location=fixture.location_override or stored.as_uri())
                row = fixture.records.get(key)
                return self.respond(200, self.row(row)) if row else self.respond(404)

            def close_after(self, cut):
                if fixture.cut == cut:
                    fixture.cut = None
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return True

            def do_POST(self):
                assert self.headers["Zotero-Server-ID"] == SERVER
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                fixture.posts.append(self.path)
                if self.path == "/api/users/0/items":
                    assert self.headers["Zotero-API-Key"] == "synthetic-local-key"
                    (row,) = json.loads(raw)
                    key = row["key"]
                    assert row["version"] == 0 and key not in fixture.records
                    fixture.records[key] = row
                    fixture.created.append(row["itemType"])
                    if self.close_after(row["itemType"]):
                        return
                    return self.respond(200, {"successful": {"0": self.row(row)}, "failed": {}})
                if self.path == "/api/local/uploads/" + TOKEN:
                    assert "Zotero-API-Key" not in self.headers
                    if not fixture.upload:
                        return self.respond(404)
                    assert hashlib.md5(raw).hexdigest() == fixture.upload["md5"]
                    fixture.upload["bytes"] = raw
                    if self.close_after("bytes"):
                        return
                    return self.respond(201)
                assert self.path.endswith("/file") and self.headers["If-None-Match"] == "*"
                assert self.headers["Zotero-API-Key"] == "synthetic-local-key"
                key = self.path.split("/")[-2]
                fields = parse_qs(raw.decode())
                if "upload" in fields:
                    assert fields["upload"] == [TOKEN]
                    dest = fixture.directory / key / "article.pdf"
                    dest.parent.mkdir(exist_ok=True)
                    dest.write_bytes(fixture.upload["bytes"])
                    fixture.upload = None
                    if self.close_after("register"):
                        return
                    return self.respond(204)
                fixture.upload = {"md5": fields["md5"][0]}
                url = f"http://{self.headers['Host']}/api/local/uploads/{TOKEN}"
                return self.respond(
                    200, {"url": url, "uploadKey": TOKEN, "prefix": "", "suffix": "", "contentType": "application/pdf"}
                )

        return Handler


@pytest.fixture
def library(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir()
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    fixture = ZoteroFixture(storage)
    with ThreadingHTTPServer(("127.0.0.1", 0), fixture.handler()) as http:
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        monkeypatch.setenv("ZOTERO_INSTITUTIONAL_LOCAL_API_KEY", "synthetic-local-key")
        spec = {
            "title": "Fixture paper",
            "zotero_port": http.server_port,
            "zotero_server_id": SERVER,
            "storage_root": str(storage),
            "collection_key": COLL,
        }
        try:
            yield fixture, spec, job
        finally:
            http.shutdown()
            thread.join()


@pytest.mark.parametrize("cut", [None, "journalArticle", "attachment", "bytes", "register"])
def test_confirm_actual_file_and_resume_after_lost_response(library, cut):
    fixture, spec, job = library
    fixture.cut = cut
    if cut:
        with pytest.raises(LibraryVerificationError):
            store_verified_pdf(spec, DOI, BODY, job)
    first = store_verified_pdf(spec, DOI, BODY, job)
    writes = len(fixture.posts)
    second = store_verified_pdf(spec, DOI, BODY, job)
    assert first == second
    assert fixture.created == ["journalArticle", "attachment"] and len(fixture.posts) == writes
    assert first["sha256"] == hashlib.sha256(BODY).hexdigest() and first["size_bytes"] == len(BODY)
    path = fixture.directory / first["zotero_attachment_key"] / "article.pdf"
    assert path.read_bytes() == BODY
    assert fixture.records[first["zotero_item_key"]]["collections"] == [COLL]
    assert fixture.records[first["zotero_attachment_key"]]["parentItem"] == first["zotero_item_key"]


@pytest.mark.parametrize(
    "defect", ["bytes", "remote", "outside", "symlink", "wrong_parent", "second_parent", "wrong_collection", "instance"]
)
def test_untrusted_library_readback_rejected(library, defect):
    fixture, spec, job = library
    first = store_verified_pdf(spec, DOI, BODY, job)
    writes = len(fixture.posts)
    key = first["zotero_attachment_key"]
    parent = first["zotero_item_key"]
    path = fixture.directory / key / "article.pdf"
    if defect == "bytes":
        path.write_bytes(BODY.replace(b"contents", b"different"))
    elif defect == "remote":
        fixture.location_override = "https://example.invalid/attachment.pdf"
    elif defect == "outside":
        fixture.location_override = (job / "article.pdf").as_uri()
    elif defect == "symlink":
        dest = job / "linked.pdf"
        path.rename(dest)
        path.symlink_to(dest)
    elif defect == "wrong_parent":
        fixture.records[key]["parentItem"] = "DDD22222"
    elif defect == "second_parent":
        fixture.records["DDD22222"] = {**fixture.records[parent], "key": "DDD22222"}
    elif defect == "wrong_collection":
        fixture.records[parent]["collections"] = []
    else:
        fixture.server_id = "OtherServer1"
    with pytest.raises(LibraryVerificationError):
        store_verified_pdf(spec, DOI, BODY, job)
    assert len(fixture.posts) == writes and fixture.created == ["journalArticle", "attachment"]


def test_replay_refuses_replaced_attachment_even_when_bytes_match(library):
    fixture, spec, job = library
    original = store_verified_pdf(spec, DOI, BODY, job)
    first = original["zotero_attachment_key"]
    changed = "DDD33333"
    attachment = fixture.records.pop(first)
    fixture.records[changed] = {**attachment, "key": changed}
    (fixture.directory / first).rename(fixture.directory / changed)
    before = list(fixture.posts)
    with pytest.raises(LibraryVerificationError):
        store_verified_pdf(spec, DOI, BODY, job)
    assert fixture.posts == before


def test_existing_valid_import_is_reused_without_mutation(library):
    fixture, spec, job = library
    parent, child = "DDD33333", "AAA44444"
    fixture.records[parent] = {
        "key": parent,
        "itemType": "journalArticle",
        "DOI": DOI,
        "title": spec["title"],
        "collections": [COLL],
    }
    fixture.records[child] = {
        "key": child,
        "itemType": "attachment",
        "parentItem": parent,
        "linkMode": "imported_url",
        "contentType": "application/pdf",
        "filename": "retained.pdf",
    }
    folder = fixture.directory / child
    folder.mkdir()
    (folder / "retained.pdf").write_bytes(BODY)
    receipt = store_verified_pdf(spec, DOI, BODY, job)
    assert (receipt["zotero_item_key"], receipt["zotero_attachment_key"]) == (parent, child)
    assert not fixture.posts


def test_no_local_authority_no_http_or_mutation(library, monkeypatch):
    fixture, spec, job = library
    monkeypatch.delenv("ZOTERO_INSTITUTIONAL_LOCAL_API_KEY")
    with pytest.raises(LibraryVerificationError, match="ZOTERO_LOCAL_WRITE_UNAVAILABLE"):
        store_verified_pdf(spec, DOI, BODY, job)
    assert not fixture.posts


def test_at_inventory_limit_refuses_before_parent_creation(library):
    fixture, spec, job = library
    alphabet = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"
    for i in range(100):
        key = "AAAAAA" + alphabet[i // 32] + alphabet[i % 32]
        fixture.records[key] = {"key": key, "itemType": "journalArticle", "title": "Unrelated work"}
    with pytest.raises(LibraryVerificationError):
        store_verified_pdf(spec, DOI, BODY, job)
    assert not fixture.posts
