"""Tests for zotero_get_attachment_receipt (synthetic bytes, MockTransport only)."""

import asyncio
import hashlib
import json
import os
import shutil
import sys
import time
from importlib import import_module

import pytest
from pyzotero import zotero

from zotero_mcp import client as _client
from zotero_mcp._app import mcp
from zotero_mcp.tools import retrieval

# Every request, response, stream and error below comes from the HTTP package of
# pyzotero's own client (httpx2 for pyzotero >=1.18), so the tool is exercised
# against the production client type and not a look-alike.
_PROBE = zotero.Zotero("1", "user", "probe")
PYZOTERO_CLIENT_TYPE = type(_PROBE.client)
_PROBE.client.close()
http = import_module(PYZOTERO_CLIENT_TYPE.__module__.split(".")[0])

SECRET = "SECRET-API-KEY-DO-NOT-LEAK"
PARENT = "PARENT01"
ATTACH = "ATTACH02"
SIBLING = "ATTACH01"


def _pdf(tag: bytes, size: int = 3000) -> bytes:
    body = b"%PDF-1.7\n" + tag + b"\n"
    return body + b"x" * max(0, size - len(body))


def _attachment(key, parent=PARENT, link_mode="imported_file", content_type="application/pdf", **extra):
    data = {
        "key": key,
        "itemType": "attachment",
        "linkMode": link_mode,
        "contentType": content_type,
        "filename": f"{key}.pdf",
        # Deliberately stale/forged metadata that must never be reported.
        "md5": "0" * 32,
        "mtime": 1,
    }
    if parent is not None:
        data["parentItem"] = parent
    data.update(extra)
    return {"key": key, "version": 1, "data": data}


def _parent(key=PARENT, item_type="journalArticle"):
    return {"key": key, "version": 1, "data": {"key": key, "itemType": item_type, "title": "Synthetic"}}


class TrackingStream(http.SyncByteStream):
    """Unconsumed chunked stream that records consumption and closing.

    httpx eagerly reads ``content=``/``json=`` responses, so every body served to
    the code under test goes through this genuine streaming path instead.
    """

    def __init__(self, chunks, error_after=None, delay=0.0, on_chunk=None):
        self.chunks = list(chunks)
        self.error_after = error_after
        self.delay = delay
        self.on_chunk = on_chunk
        self.consumed = 0
        self.closed = False

    def __iter__(self):
        for i, chunk in enumerate(self.chunks):
            if self.error_after is not None and i >= self.error_after:
                raise http.ReadError(f"boom {SECRET} /private/path")
            if self.delay:
                time.sleep(self.delay)
            if self.on_chunk:
                self.on_chunk()
            self.consumed += 1
            yield chunk

    def close(self):
        self.closed = True


def _stream_response(content: bytes, headers=None, status=200):
    """Streaming response with a truthful Content-Length unless overridden."""
    merged = {"Content-Length": str(len(content))}
    merged.update(headers or {})
    return http.Response(status, stream=TrackingStream([content] if content else []), headers=merged)


class FakeLibrary:
    """Serves canonical /items/{key} and /items/{key}/file for a fake Zotero API."""

    def __init__(self, local=False, library_id=None):
        self.local = local
        self.library_id = library_id or ("0" if local else "12345")
        # API-reported library object injected into served items (None = omitted).
        # The local /users/0 alias reports the real, nonzero user id.
        self.library_obj = {"type": "user", "id": 7654321 if local else int(self.library_id), "name": "Synthetic"}
        self.items = {}
        self.files = {}
        self.routes = {}
        self.requests = []

    def add(self, item):
        self.items[item["key"]] = item

    def serve_item(self, item):
        if self.library_obj is not None and "library" not in item:
            item = {**item, "library": self.library_obj}
        body = json.dumps(item).encode()
        return _stream_response(body, headers={"Content-Type": "application/json"})

    def handler(self, request: http.Request) -> http.Response:
        self.requests.append(request)
        prefix = f"/api/users/{self.library_id}/items/" if self.local else f"/users/{self.library_id}/items/"
        if (request.url.host, request.url.path) in self.routes:
            return self.routes[(request.url.host, request.url.path)](request)
        if request.url.host == "storage.example.com":
            return self.files["__s3__"](request)
        assert request.url.path.startswith(prefix)
        rest = request.url.path[len(prefix) :]
        if rest.endswith("/file"):
            key = rest[: -len("/file")]
            if key not in self.files:
                return http.Response(404, text=f"missing {SECRET}")
            return self.files[key](request)
        if rest not in self.items:
            return http.Response(404, text="Not found")
        return self.serve_item(self.items[rest])

    def file_paths(self):
        return [r.url.path for r in self.requests if r.url.path.endswith("/file")]


def _make_zot(lib: FakeLibrary):
    if lib.local:
        zot = zotero.Zotero(library_id=lib.library_id, library_type="user", api_key=None, local=True)
    else:
        zot = zotero.Zotero(library_id=lib.library_id, library_type="user", api_key=SECRET, local=False)
    zot.client.close()
    # Mirror production: pyzotero's own client type, authenticated client-level
    # headers, redirects enabled; only the transport is mocked.
    zot.client = http.Client(
        transport=http.MockTransport(lib.handler), headers=zot.default_headers(), follow_redirects=True
    )
    assert type(zot.client) is PYZOTERO_CLIENT_TYPE
    return zot


@pytest.fixture
def web(monkeypatch):
    lib = FakeLibrary(local=False)
    lib.add(_parent())
    zots = []

    def factory():
        zot = _make_zot(lib)
        zots.append(zot)
        return zot

    monkeypatch.setattr(_client, "get_zotero_client", factory)
    lib.zots = zots
    return lib


@pytest.fixture
def local(monkeypatch, tmp_path):
    lib = FakeLibrary(local=True)
    lib.add(_parent())
    lib.storage = tmp_path / "storage"
    lib.storage.mkdir()
    monkeypatch.setenv("ZOTERO_STORAGE_ROOT", str(lib.storage))
    zots = []

    def factory():
        zot = _make_zot(lib)
        zots.append(zot)
        return zot

    monkeypatch.setattr(_client, "get_zotero_client", factory)
    lib.zots = zots
    return lib


def _serve_bytes(content, headers=None):
    return lambda request: _stream_response(content, headers=headers)


def _redirect_to(uri):
    return lambda request: http.Response(302, headers={"Location": uri})


def _store(lib, key, content):
    folder = lib.storage / key
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{key}.pdf"
    path.write_bytes(content)
    return path


def _receipt(key=ATTACH, expected_parent_key=None):
    return retrieval.get_attachment_receipt(key, expected_parent_key=expected_parent_key)


def _code(result):
    assert result["status"] == "error"
    assert set(result) == {"schema_version", "status", "attachment_key", "error"}
    assert set(result["error"]) == {"code", "category"}
    return result["error"]["code"]


# ---------------------------------------------------------------------------
# Success paths
# ---------------------------------------------------------------------------


def test_exact_key_among_siblings_web(web):
    sibling_bytes, target_bytes = _pdf(b"sibling"), _pdf(b"target", 5000)
    web.add(_attachment(SIBLING))
    web.add(_attachment(ATTACH))
    web.files[SIBLING] = _serve_bytes(sibling_bytes)
    web.files[ATTACH] = _serve_bytes(target_bytes)

    result = _receipt(expected_parent_key=PARENT)

    assert result == {
        "schema_version": "zotero-attachment-receipt/1",
        "status": "ok",
        "attachment_key": ATTACH,
        "parent_key": PARENT,
        "library": {"type": "users", "id": "12345", "local": False},
        "link_mode": "imported_file",
        "byte_count": len(target_bytes),
        "sha256": hashlib.sha256(target_bytes).hexdigest(),
        "pdf_signature_valid": True,
    }
    assert web.file_paths() == [f"/users/12345/items/{ATTACH}/file"]
    assert "0" * 32 not in json.dumps(result)


def test_multi_chunk_stream_hash_and_client_closed(web):
    chunks = [b"%PDF-1.4\n", os.urandom(70_000), os.urandom(70_000)]
    stream = TrackingStream(chunks)
    web.add(_attachment(ATTACH, link_mode="imported_url"))
    web.files[ATTACH] = lambda request: http.Response(200, stream=stream)

    result = _receipt()

    content = b"".join(chunks)
    assert result["status"] == "ok"
    assert result["link_mode"] == "imported_url"
    assert result["byte_count"] == len(content)
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    assert stream.closed
    assert all(z.client.is_closed for z in web.zots)


def test_web_redirect_to_storage_strips_auth(web):
    content = _pdf(b"s3")
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _redirect_to("https://storage.example.com/bucket/obj?sig=abc")
    web.files["__s3__"] = _serve_bytes(content)

    result = _receipt()

    assert result["status"] == "ok"
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    s3 = [r for r in web.requests if r.url.host == "storage.example.com"]
    assert len(s3) == 1
    assert "authorization" not in s3[0].headers
    api = [r for r in web.requests if r.url.host == "api.zotero.org"]
    assert all(r.headers.get("authorization") == f"Bearer {SECRET}" for r in api)


class _ClientAuth(http.Auth):
    """Configured client-level auth flow, as a caller could set on zot.client."""

    def auth_flow(self, request):
        request.headers["X-Client-Auth"] = "CLIENT-AUTH-SECRET"
        request.headers["Authorization"] = "Bearer CLIENT-AUTH-SECRET"
        yield request


def _add_client_credentials(zot):
    zot.client.auth = _ClientAuth()
    zot.client.headers["Cookie"] = "session=HEADER-COOKIE-SECRET"
    zot.client.headers["Proxy-Authorization"] = "Basic PROXY-SECRET"
    zot.client.cookies.set("jar", "JAR-COOKIE-SECRET")
    return zot


def _assert_bare(request):
    dumped = repr(list(request.headers.raw))
    for needle in ("SECRET", "authorization", "Authorization", "cookie", "Cookie", "x-client-auth"):
        assert needle not in dumped, needle


def test_client_auth_and_cookies_never_reach_storage(web, monkeypatch):
    content = _pdf(b"s3")
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _redirect_to("https://storage.example.com/bucket/obj?sig=abc")
    web.files["__s3__"] = _serve_bytes(content)
    factory = _client.get_zotero_client
    monkeypatch.setattr(_client, "get_zotero_client", lambda: _add_client_credentials(factory()))

    result = _receipt()

    assert result["status"] == "ok"
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    s3 = [r for r in web.requests if r.url.host == "storage.example.com"]
    assert len(s3) == 1
    _assert_bare(s3[0])
    # Origin metadata and file requests still authenticate normally.
    api = [r for r in web.requests if r.url.host == "api.zotero.org"]
    assert len(api) == 3
    for r in api:
        assert r.headers["x-client-auth"] == "CLIENT-AUTH-SECRET"
        assert "HEADER-COOKIE-SECRET" in r.headers.get("cookie", "")


def test_auth_not_regained_after_leaving_origin(web, monkeypatch):
    content = _pdf(b"bounce")
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _redirect_to("https://storage.example.com/hop")
    web.routes[("storage.example.com", "/hop")] = _redirect_to("https://api.zotero.org/bounced/obj")
    web.routes[("api.zotero.org", "/bounced/obj")] = _serve_bytes(content)
    factory = _client.get_zotero_client
    monkeypatch.setattr(_client, "get_zotero_client", lambda: _add_client_credentials(factory()))

    result = _receipt()

    assert result["status"] == "ok"
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    hops = [r for r in web.requests if r.url.path in ("/hop", "/bounced/obj")]
    assert [r.url.path for r in hops] == ["/hop", "/bounced/obj"]
    for r in hops:
        _assert_bare(r)


@pytest.mark.parametrize(
    "location",
    [
        "https://user:pw@storage.example.com/obj",
        "https://token@storage.example.com/obj",
        "https://:pw@api.zotero.org/x",
    ],
)
def test_redirect_with_userinfo_rejected(web, location):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _redirect_to(location)
    web.files["__s3__"] = _serve_bytes(_pdf(b"x"))
    result = _receipt()
    assert _code(result) == "unsupported_transport"
    assert not any(r.url.host == "storage.example.com" for r in web.requests)
    assert len(web.file_paths()) == 1
    assert "pw" not in json.dumps(result)


def test_local_imported_copy_survives_source_deletion(local, tmp_path):
    source = tmp_path / "download" / "source.pdf"
    source.parent.mkdir()
    content = _pdf(b"persisted", 200_000)
    source.write_bytes(content)
    stored = _store(local, ATTACH, source.read_bytes())
    shutil.rmtree(source.parent)

    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())

    result = _receipt(expected_parent_key=PARENT)

    assert result["status"] == "ok"
    # Local /users/0 alias accepted although the API reports the real user id.
    assert result["library"] == {"type": "users", "id": "0", "local": True}
    assert result["byte_count"] == len(content)
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    assert all(z.client.is_closed for z in local.zots)


def test_local_linked_file_rejected_without_reading(local, tmp_path, monkeypatch):
    # A linked file lives outside Zotero storage, so it is never persisted proof.
    target = tmp_path / "elsewhere" / "linked.pdf"
    target.parent.mkdir()
    target.write_bytes(_pdf(b"linked"))
    local.add(_attachment(ATTACH, link_mode="linked_file"))
    local.files[ATTACH] = _redirect_to(target.as_uri())
    opened = []
    real_open = os.open
    monkeypatch.setattr(retrieval.os, "open", lambda p, *a, **k: opened.append(p) or real_open(p, *a, **k))

    assert _code(_receipt()) == "unsupported_link_mode"
    assert local.file_paths() == []
    assert opened == []


def test_local_imported_dangling_fails(local):
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to((local.storage / ATTACH / f"{ATTACH}.pdf").as_uri())
    failed = _receipt()
    assert _code(failed) == "missing_bytes"
    assert str(local.storage) not in json.dumps(failed)


def test_real_pyzotero_client_with_mocked_transport_only(web):
    # P1-1 regression: the receipt builds requests and timeouts for the configured
    # client's own HTTP package; mixing in httpx objects raised TypeError before.
    content = _pdf(b"real client")
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(content)
    result = _receipt()
    assert result["status"] == "ok", result
    assert result["sha256"] == hashlib.sha256(content).hexdigest()
    assert all(type(z.client) is PYZOTERO_CLIENT_TYPE for z in web.zots)
    assert len(web.file_paths()) == 1


def test_local_path_outside_storage_root_rejected(local, tmp_path):
    # Right key folder and filename, but not under the configured storage root.
    rogue = tmp_path / "elsewhere" / ATTACH / f"{ATTACH}.pdf"
    rogue.parent.mkdir(parents=True)
    rogue.write_bytes(_pdf(b"rogue"))
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(rogue.as_uri())
    assert _code(_receipt()) == "unexpected_file_location"


def test_local_filename_must_match_metadata(local):
    folder = local.storage / ATTACH
    folder.mkdir(parents=True)
    other = folder / "other.pdf"
    other.write_bytes(_pdf(b"sibling file"))
    local.add(_attachment(ATTACH))  # metadata filename is ATTACH02.pdf
    local.files[ATTACH] = _redirect_to(other.as_uri())
    assert _code(_receipt()) == "unexpected_file_location"


def test_local_dot_segments_rejected(local):
    stored = _store(local, ATTACH, _pdf(b"x"))
    local.add(_attachment(ATTACH))
    sneaky = f"{local.storage.as_uri()}/{ATTACH}/../{ATTACH}/{stored.name}"
    local.files[ATTACH] = _redirect_to(sneaky)
    assert _code(_receipt()) == "unexpected_file_location"


def test_local_symlinked_file_not_followed(local, tmp_path):
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(_pdf(b"outside storage"))
    folder = local.storage / ATTACH
    folder.mkdir(parents=True)
    (folder / f"{ATTACH}.pdf").symlink_to(outside)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to((folder / f"{ATTACH}.pdf").as_uri())
    assert _code(_receipt()) == "missing_bytes"


def test_local_symlinked_key_folder_not_followed(local, tmp_path):
    outside = tmp_path / "outside-folder"
    outside.mkdir()
    (outside / f"{ATTACH}.pdf").write_bytes(_pdf(b"outside storage"))
    (local.storage / ATTACH).symlink_to(outside, target_is_directory=True)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to((local.storage / ATTACH / f"{ATTACH}.pdf").as_uri())
    assert _code(_receipt()) == "missing_bytes"


def test_local_missing_storage_root_fails_closed(local, monkeypatch, tmp_path):
    stored = _store(local, ATTACH, _pdf(b"x"))
    monkeypatch.setenv("ZOTERO_STORAGE_ROOT", str(tmp_path / "no-such-storage"))
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())
    assert _code(_receipt()) == "unexpected_file_location"
    monkeypatch.setenv("ZOTERO_STORAGE_ROOT", "relative/storage")
    assert _code(_receipt()) == "storage_root_unavailable"


def test_local_file_rewritten_during_hash_rejected(local, monkeypatch):
    content = _pdf(b"original", 200_000)
    stored = _store(local, ATTACH, content)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())
    real_read = os.read
    state = {"done": False}

    def read_then_rewrite(fd, n):
        chunk = real_read(fd, n)
        if chunk and not state["done"]:
            state["done"] = True
            with open(stored, "ab") as handle:  # concurrent sync appends bytes
                handle.write(b"appended")
        return chunk

    monkeypatch.setattr(retrieval.os, "read", read_then_rewrite)
    assert _code(_receipt()) == "file_changed"


def test_local_file_replaced_during_hash_rejected(local, monkeypatch):
    content = _pdf(b"original", 200_000)
    stored = _store(local, ATTACH, content)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())
    real_read = os.read
    state = {"done": False}

    def read_then_replace(fd, n):
        chunk = real_read(fd, n)
        if chunk and not state["done"]:
            state["done"] = True
            replacement = stored.with_name("replacement.tmp")
            replacement.write_bytes(content)
            os.replace(replacement, stored)  # same bytes, different file
        return chunk

    monkeypatch.setattr(retrieval.os, "read", read_then_replace)
    assert _code(_receipt()) == "file_changed"


def test_local_nonzero_user_library_id_is_checked(monkeypatch, tmp_path):
    # Only the /users/0 alias may report a different user id.
    lib = FakeLibrary(local=True, library_id="1111")
    lib.library_obj = {"type": "user", "id": 2222}
    lib.storage = tmp_path / "storage"
    lib.storage.mkdir()
    monkeypatch.setenv("ZOTERO_STORAGE_ROOT", str(lib.storage))
    lib.add(_parent())
    lib.add(_attachment(ATTACH))
    stored = _store(lib, ATTACH, _pdf(b"x"))
    lib.files[ATTACH] = _redirect_to(stored.as_uri())
    monkeypatch.setattr(_client, "get_zotero_client", lambda: _make_zot(lib))
    assert _code(_receipt()) == "library_mismatch"
    assert lib.file_paths() == []


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc fd listing")
def test_local_file_descriptors_released(local):
    stored = _store(local, ATTACH, b"not a pdf at all")
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())

    before = len(os.listdir("/proc/self/fd"))
    for _ in range(5):
        assert _code(_receipt()) == "not_pdf_signature"
    assert len(os.listdir("/proc/self/fd")) == before


# ---------------------------------------------------------------------------
# Metadata / linkage validation (must fail before any byte fetch)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "item, code",
    [
        (_attachment(ATTACH, content_type="text/html"), "not_pdf_content_type"),
        (_attachment(ATTACH, link_mode="linked_url"), "unsupported_link_mode"),
        (_attachment(ATTACH, link_mode="embedded_image"), "unsupported_link_mode"),
        (_attachment(ATTACH, parent=None), "missing_parent"),
        (_attachment(ATTACH, parent=""), "missing_parent"),
        (_attachment(ATTACH, parent="NOPARENT"), "parent_not_found"),
        (_attachment(ATTACH, parent=SIBLING), "parent_invalid"),
        (_attachment(ATTACH, parent=ATTACH), "parent_invalid"),
        ({"key": ATTACH, "data": {"key": ATTACH, "itemType": "note"}}, "not_attachment"),
        ({"key": SIBLING, "data": _attachment(SIBLING)["data"]}, "key_mismatch"),
        ({"key": ATTACH, "data": _attachment(SIBLING)["data"]}, "key_mismatch"),
        # F2: trashed attachments are not persisted proof.
        (_attachment(ATTACH, deleted=1), "attachment_deleted"),
        (_attachment(ATTACH, deleted=True), "attachment_deleted"),
        # F3: API-reported library must match the configured web library and be well-shaped.
        ({**_attachment(ATTACH), "library": {"type": "user", "id": 99999}}, "library_mismatch"),
        ({**_attachment(ATTACH), "library": {"type": "group", "id": 12345}}, "library_mismatch"),
        ({**_attachment(ATTACH), "library": {"type": "users", "id": 12345}}, "library_mismatch"),
        ({**_attachment(ATTACH), "library": {"type": "user", "id": True}}, "library_mismatch"),
        ({**_attachment(ATTACH), "library": {"type": "user"}}, "library_mismatch"),
        ({**_attachment(ATTACH), "library": "users/12345"}, "library_mismatch"),
    ],
)
def test_validation_failures_fetch_no_bytes(web, item, code):
    web.add(_attachment(SIBLING))
    web.items[ATTACH] = item
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"))

    result = _receipt()

    assert _code(result) == code
    assert result["attachment_key"] == ATTACH
    assert web.file_paths() == []


def test_deleted_parent_rejected_without_byte_fetch(web):
    web.add({**_parent(), "data": {**_parent()["data"], "deleted": 1}})
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"))
    assert _code(_receipt()) == "parent_deleted"
    assert web.file_paths() == []


def test_parent_contradictory_remote_library_rejected(web):
    web.add({**_parent(), "library": {"type": "user", "id": 99999}})
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"))
    assert _code(_receipt()) == "library_mismatch"
    assert web.file_paths() == []


def test_local_attachment_and_parent_library_must_agree(local, tmp_path):
    # Local user ids are not checked against the "0" alias, but the two items must agree.
    stored = _store(local, ATTACH, _pdf(b"x"))
    local.add({**_parent(), "library": {"type": "user", "id": 1111}})
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())
    assert _code(_receipt()) == "library_mismatch"
    assert local.file_paths() == []


def test_library_object_omitted_is_accepted(web):
    web.library_obj = None
    content = _pdf(b"x")
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(content)
    result = _receipt()
    assert result["status"] == "ok"
    assert result["library"] == {"type": "users", "id": "12345", "local": False}


def test_same_key_distinct_libraries_distinguishable(monkeypatch):
    content = _pdf(b"same bytes")
    libs = {}
    for library_id in ("12345", "67890"):
        lib = FakeLibrary(local=False, library_id=library_id)
        lib.add(_parent())
        lib.add(_attachment(ATTACH))
        lib.files[ATTACH] = _serve_bytes(content)
        libs[library_id] = lib

    results = {}
    for library_id, lib in libs.items():
        monkeypatch.setattr(_client, "get_zotero_client", lambda lib=lib: _make_zot(lib))
        results[library_id] = _receipt()
        assert lib.file_paths() == [f"/users/{library_id}/items/{ATTACH}/file"]

    a, b = results["12345"], results["67890"]
    assert a["status"] == b["status"] == "ok"
    assert a["sha256"] == b["sha256"]
    assert a != b
    assert a["library"] == {"type": "users", "id": "12345", "local": False}
    assert b["library"] == {"type": "users", "id": "67890", "local": False}


def test_misrouted_library_response_rejected(monkeypatch):
    # Client configured for 67890 but the API answers with items of library 12345.
    lib = FakeLibrary(local=False, library_id="67890")
    lib.library_obj = {"type": "user", "id": 12345}
    lib.add(_parent())
    lib.add(_attachment(ATTACH))
    lib.files[ATTACH] = _serve_bytes(_pdf(b"x"))
    monkeypatch.setattr(_client, "get_zotero_client", lambda: _make_zot(lib))
    assert _code(_receipt()) == "library_mismatch"
    assert lib.file_paths() == []


def test_parent_note_is_not_owner(web):
    web.add(_parent("NOTEPAR1", item_type="note"))
    web.add(_attachment(ATTACH, parent="NOTEPAR1"))
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"))
    assert _code(_receipt()) == "parent_invalid"


def test_expected_parent_mismatch(web):
    web.add(_parent("OTHERPA1"))
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"))

    assert _code(_receipt(expected_parent_key="OTHERPA1")) == "parent_mismatch"
    assert web.file_paths() == []


def test_attachment_not_found(web):
    assert _code(_receipt()) == "not_found"


@pytest.mark.parametrize(
    "key, parent", [("attach02", None), ("ATT", None), ("ATTACH02/../X", None), (ATTACH, "bad key"), (None, None)]
)
def test_invalid_input_makes_no_requests(web, key, parent):
    result = _receipt(key, expected_parent_key=parent)
    assert _code(result) == "invalid_input"
    assert web.requests == []


def test_local_imported_path_outside_key_folder_rejected(local, tmp_path):
    rogue = tmp_path / "storage" / "OTHERKEY" / f"{ATTACH}.pdf"
    rogue.parent.mkdir(parents=True)
    rogue.write_bytes(_pdf(b"rogue"))
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(rogue.as_uri())
    assert _code(_receipt()) == "unexpected_file_location"


def _fd_count():
    return len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
def test_local_fifo_rejected_without_hang(local):
    folder = local.storage / ATTACH
    folder.mkdir(parents=True)
    fifo = folder / f"{ATTACH}.pdf"
    os.mkfifo(fifo)  # no writer: a blocking open or read would hang here
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(fifo.as_uri())

    before = _fd_count()
    started = time.monotonic()
    result = _receipt()

    assert _code(result) == "missing_bytes"
    assert time.monotonic() - started < 5
    assert _fd_count() == before
    assert str(fifo) not in json.dumps(result)


def test_local_directory_target_rejected(local):
    target = local.storage / ATTACH / f"{ATTACH}.pdf"
    target.mkdir(parents=True)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(target.as_uri())
    before = _fd_count()
    assert _code(_receipt()) == "missing_bytes"
    assert _fd_count() == before


def test_local_permission_error_access_denied(local, monkeypatch):
    stored = _store(local, ATTACH, _pdf(b"x"))
    real_open = os.open

    def guarded(path, flags, *args, **kwargs):
        # The file is opened relative to its key folder descriptor.
        if os.fspath(path) in (str(stored), stored.name):
            raise PermissionError(13, f"denied {SECRET}", str(stored))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(retrieval.os, "open", guarded)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())

    result = _receipt()
    assert _code(result) == "access_denied"
    dumped = json.dumps(result)
    assert SECRET not in dumped and str(stored) not in dumped


def test_local_file_uri_with_remote_netloc_rejected(local):
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(f"file://remotehost/share/{ATTACH}/x.pdf")
    assert _code(_receipt()) == "unsupported_transport"


def test_local_file_uri_after_off_origin_hop_rejected(local, monkeypatch):
    stored = _store(local, ATTACH, _pdf(b"would succeed if opened"))
    opened = []
    real_open = os.open

    def spy(path, flags, *args, **kwargs):
        opened.append(os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(retrieval.os, "open", spy)
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to("https://storage.example.com/hop")
    local.routes[("storage.example.com", "/hop")] = _redirect_to(stored.as_uri())

    assert _code(_receipt()) == "unsupported_transport"
    assert str(stored) not in opened
    assert [r.url.host for r in local.requests][-1] == "storage.example.com"


# ---------------------------------------------------------------------------
# Byte-level failures and bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content, code", [(b"", "empty_file"), (b"PK\x03\x04zip", "not_pdf_signature"), (b"%PD", "not_pdf_signature")]
)
def test_bad_bytes(web, content, code):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(content)
    assert _code(_receipt()) == code


def test_missing_file_bytes(web):
    web.add(_attachment(ATTACH))
    result = _receipt()
    assert _code(result) == "missing_bytes"
    assert SECRET not in json.dumps(result)


def test_too_large_declared_length_rejected_before_read(web):
    stream = TrackingStream([_pdf(b"x")])
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(
        200, stream=stream, headers={"Content-Length": str(64 * 1024 * 1024 + 1)}
    )
    assert _code(_receipt()) == "too_large"
    assert stream.consumed == 0
    assert stream.closed


def test_too_large_without_declared_length_stops_early(web, monkeypatch):
    monkeypatch.setattr(retrieval, "_RECEIPT_MAX_FILE_BYTES", 10_000)
    stream = TrackingStream([b"%PDF-" + b"a" * 4000] + [b"b" * 4000] * 50)
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(200, stream=stream)

    assert _code(_receipt()) == "too_large"
    assert stream.consumed <= 4
    assert stream.closed


def test_too_large_local_file(local, monkeypatch):
    monkeypatch.setattr(retrieval, "_RECEIPT_MAX_FILE_BYTES", 1000)
    stored = _store(local, ATTACH, _pdf(b"big", 5000))
    local.add(_attachment(ATTACH))
    local.files[ATTACH] = _redirect_to(stored.as_uri())
    assert _code(_receipt()) == "too_large"


def test_metadata_body_bounded(web, monkeypatch):
    monkeypatch.setattr(retrieval, "_RECEIPT_MAX_METADATA_BYTES", 100)
    item = _attachment(ATTACH, title="t" * 500)
    web.add(item)
    assert _code(_receipt()) == "metadata_too_large"


def test_stream_error_midway_no_leak(web):
    stream = TrackingStream([b"%PDF-1.4", b"more", b"more"], error_after=1)
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(200, stream=stream)

    result = _receipt()
    assert _code(result) == "stream_error"
    dumped = json.dumps(result)
    assert SECRET not in dumped and "/private/path" not in dumped and "boom" not in dumped
    assert stream.closed


def test_deadline_exceeded_during_stream(web, monkeypatch):
    monkeypatch.setattr(retrieval, "_RECEIPT_DEADLINE_S", 0.15)
    stream = TrackingStream([b"%PDF-1.4"] + [b"z" * 100] * 20, delay=0.05)
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(200, stream=stream)

    assert _code(_receipt()) == "deadline_exceeded"
    assert stream.consumed < 20
    assert stream.closed
    assert all(z.client.is_closed for z in web.zots)


class _FakeClock:
    """Synthetic monotonic clock substituted for retrieval's ``_time`` module."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


def test_slow_drip_deadline_checked_per_raw_chunk(web, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(retrieval, "_time", clock)

    def drip():
        clock.now += 1.0  # each 1-byte chunk "arrives" one second later

    # 10k one-byte chunks: well under any read timeout each, far past the deadline in total.
    stream = TrackingStream([b"%PDF-"] + [b"x"] * 10_000, on_chunk=drip)
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(200, stream=stream)

    result = _receipt()

    assert _code(result) == "deadline_exceeded"
    limit = int(retrieval._RECEIPT_DEADLINE_S)
    assert limit <= stream.consumed <= limit + 2
    assert stream.closed
    assert all(z.client.is_closed for z in web.zots)


def test_late_headers_exhaust_budget_body_unread(web, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(retrieval, "_time", clock)
    stream = TrackingStream([_pdf(b"late")])

    def late_headers(request):
        clock.now += retrieval._RECEIPT_DEADLINE_S + 1  # headers arrive after the deadline
        return http.Response(200, stream=stream, headers={"Content-Length": "100"})

    web.add(_attachment(ATTACH))
    web.files[ATTACH] = late_headers

    result = _receipt()

    assert _code(result) == "deadline_exceeded"
    assert stream.consumed == 0
    assert stream.closed
    assert all(z.client.is_closed for z in web.zots)


def test_late_metadata_headers_stop_before_parent_and_file(web, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(retrieval, "_time", clock)
    stream = TrackingStream([json.dumps({**_attachment(ATTACH), "library": web.library_obj}).encode()])

    def late(request):
        clock.now += retrieval._RECEIPT_DEADLINE_S + 1
        return http.Response(200, stream=stream)

    web.routes[("api.zotero.org", f"/users/12345/items/{ATTACH}")] = late
    assert _code(_receipt()) == "deadline_exceeded"
    assert stream.consumed == 0 and stream.closed
    assert [r.url.path for r in web.requests] == [f"/users/12345/items/{ATTACH}"]


def test_timeouts_capped_by_remaining_budget(web, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(retrieval, "_time", clock)
    content = _pdf(b"budget")
    web.add(_attachment(ATTACH))

    def slow_parent(request):
        clock.now += retrieval._RECEIPT_DEADLINE_S - 3.0  # leave 3 s for the file request
        return web.serve_item(web.items[PARENT])

    web.routes[("api.zotero.org", f"/users/12345/items/{PARENT}")] = slow_parent
    web.files[ATTACH] = _redirect_to("https://storage.example.com/obj")
    web.files["__s3__"] = _serve_bytes(content)

    result = _receipt()

    assert result["status"] == "ok"
    timeouts = [r.extensions["timeout"] for r in web.requests]
    full = {"connect": 10.0, "read": 15.0, "write": 15.0, "pool": 15.0}
    assert timeouts[0] == full  # attachment metadata, full budget
    assert timeouts[1] == full  # parent metadata, requested before the clock advanced
    for t in timeouts[2:]:  # API /file and bare off-origin storage hop
        assert t == {"connect": 3.0, "read": 3.0, "write": 3.0, "pool": 3.0}
    assert len(timeouts) == 4


def test_no_request_when_budget_already_spent(web, monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr(retrieval, "_time", clock)
    web.add(_attachment(ATTACH))

    def spend(request):
        clock.now += retrieval._RECEIPT_DEADLINE_S  # exactly exhausts the budget
        return web.serve_item(web.items[PARENT])

    web.routes[("api.zotero.org", f"/users/12345/items/{PARENT}")] = spend
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"))
    assert _code(_receipt()) == "deadline_exceeded"
    assert web.file_paths() == []


@pytest.mark.parametrize("declared", ["-1", "+5", "", "1e3", "5, 5"])
def test_malformed_content_length_rejected(web, declared):
    stream = TrackingStream([_pdf(b"x")])
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(200, stream=stream, headers={"Content-Length": declared})
    assert _code(_receipt()) == "upstream_error"
    assert stream.consumed == 0
    assert stream.closed


def test_negative_content_length_on_metadata_rejected(web):
    body = json.dumps(_attachment(ATTACH)).encode()
    web.routes[("api.zotero.org", f"/users/12345/items/{ATTACH}")] = lambda request: http.Response(
        200, stream=TrackingStream([body]), headers={"Content-Length": "-1"}
    )
    assert _code(_receipt()) == "upstream_error"
    assert web.file_paths() == []


@pytest.mark.parametrize(
    "exc, code",
    [
        (http.ConnectTimeout, "timeout"),
        (http.ReadTimeout, "timeout"),
        (http.ConnectError, "transport_error"),
    ],
)
def test_transport_exceptions_no_leak(web, exc, code):
    def boom(request):
        raise exc(f"failed {SECRET} {request.url}", request=request)

    web.add(_attachment(ATTACH))
    web.files[ATTACH] = boom
    result = _receipt()
    assert _code(result) == code
    dumped = json.dumps(result)
    assert SECRET not in dumped and "api.zotero.org" not in dumped


def test_unexpected_exception_is_internal_error(web):
    def boom(request):
        raise RuntimeError(f"{SECRET} /home/user/secret.pdf")

    web.add(_attachment(ATTACH))
    web.files[ATTACH] = boom
    result = _receipt()
    assert _code(result) == "internal_error"
    assert SECRET not in json.dumps(result) and "secret.pdf" not in json.dumps(result)


def test_client_unavailable(monkeypatch):
    def fail():
        raise ValueError(f"Missing env {SECRET}")

    monkeypatch.setattr(_client, "get_zotero_client", fail)
    result = _receipt()
    assert _code(result) == "client_unavailable"
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize(
    "location",
    [
        "file:///etc/passwd",
        "http://storage.example.com/obj",
        "ftp://storage.example.com/obj",
    ],
)
def test_web_mode_rejects_unsafe_redirects(web, location):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _redirect_to(location)
    web.files["__s3__"] = _serve_bytes(_pdf(b"x"))
    assert _code(_receipt()) == "unsupported_transport"
    assert not any(r.url.host == "storage.example.com" for r in web.requests)


def test_redirect_loop_bounded(web):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _redirect_to(f"/users/12345/items/{ATTACH}/file")
    assert _code(_receipt()) == "upstream_error"
    assert len(web.file_paths()) == retrieval._RECEIPT_MAX_REDIRECTS + 1


def test_compressed_transfer_rejected(web):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(_pdf(b"x"), headers={"Content-Encoding": "gzip"})
    assert _code(_receipt()) == "upstream_error"


def test_access_denied(web):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = lambda request: http.Response(403, text=f"denied {SECRET}")
    result = _receipt()
    assert _code(result) == "access_denied"
    assert SECRET not in json.dumps(result)


# ---------------------------------------------------------------------------
# MCP registration
# ---------------------------------------------------------------------------


def test_mcp_registration_and_schema():
    tool = asyncio.run(mcp.get_tool("zotero_get_attachment_receipt"))
    assert tool is not None
    assert tool.annotations is not None and tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    props = tool.parameters["properties"]
    assert set(props) == {"attachment_key", "expected_parent_key"}
    assert tool.parameters.get("required") == ["attachment_key"]
    assert tool.output_schema is not None
    assert tool.output_schema.get("type") == "object"


def _call_via_mcp(arguments):
    """Call the registered tool over an in-memory FastMCP client.

    The tool object registered on the global app is added to a separate app with
    no lifespan, so the production server_lifespan (config/semantic reads) never runs.
    """
    from fastmcp import Client, FastMCP

    async def run():
        tool = await mcp.get_tool("zotero_get_attachment_receipt")
        app = FastMCP("receipt-test")
        app.add_tool(tool)
        async with Client(app) as client:
            return await client.call_tool("zotero_get_attachment_receipt", arguments, raise_on_error=False)

    return asyncio.run(run())


def test_mcp_client_structured_content_ok_matches_direct(web):
    web.add(_attachment(ATTACH))
    web.files[ATTACH] = _serve_bytes(_pdf(b"mcp"))
    direct = _receipt(expected_parent_key=PARENT)
    assert direct["status"] == "ok"

    via = _call_via_mcp({"attachment_key": ATTACH, "expected_parent_key": PARENT})

    assert not via.is_error
    assert via.structured_content == direct
    assert "result" not in via.structured_content


def test_mcp_client_structured_content_error_matches_direct(web):
    direct = _receipt()
    assert _code(direct) == "not_found"

    via = _call_via_mcp({"attachment_key": ATTACH})

    assert not via.is_error
    assert via.structured_content == direct
    assert "result" not in via.structured_content


def test_error_codes_all_categorised():
    assert all(retrieval._RECEIPT_ERROR_CATEGORIES.values())
    assert "zotero_mcp.tools.retrieval" in sys.modules
