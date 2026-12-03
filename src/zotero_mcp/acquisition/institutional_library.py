"""Commit a verified PDF to an explicitly pinned, unsynced local Zotero instance.

Uses the writable local API present in Zotero 10.0.8. It never enrolls a key,
uses a web API account, changes the current UI selection, or follows HTTP redirects.
The caller provides its private, persistent ownership root.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests

_API = "/api/users/0"
_ALPHABET = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"  # Zotero object-key alphabet
_MAX_BYTES = 10 * 1024 * 1024
_MAX_JSON = 2 * 1024 * 1024


class LibraryVerificationError(ValueError):
    def __init__(self, code="ZOTERO_LIBRARY_UNVERIFIED"):
        self.code = code
        super().__init__(code)


def _require(value):
    if not value:
        raise LibraryVerificationError()


def _key(value):
    _require(isinstance(value, str) and re.fullmatch(r"[23456789A-NP-Z]{8}", value))
    return value


def _stable_key(*parts):
    # A collision is resolved by verifying the actual object and refusing any overwrite.
    value = int.from_bytes(hashlib.sha256(json.dumps(parts).encode()).digest(), "big")
    chars = []
    for _ in range(8):
        value, digit = divmod(value, len(_ALPHABET))
        chars.append(_ALPHABET[digit])
    return "".join(chars)


class _Library:
    def __init__(self, session, spec):
        port = spec["zotero_port"]
        _require(type(port) is int and 1 <= port <= 65535)
        self.url = f"http://127.0.0.1:{port}"
        self.server = spec["zotero_server_id"]
        _require(isinstance(self.server, str) and re.fullmatch(r"[A-Za-z0-9]{12}", self.server))
        self.session = session
        self.session.trust_env = False

    def request(self, method, path, statuses, *, local_key=False, headers=None, **kwargs):
        hdr = {"Zotero-Server-ID": self.server, "Accept-Encoding": "identity", **(headers or {})}
        if local_key:
            key = os.environ.get("ZOTERO_INSTITUTIONAL_LOCAL_API_KEY")
            if not key:
                raise LibraryVerificationError("ZOTERO_LOCAL_WRITE_UNAVAILABLE")
            hdr["Zotero-API-Key"] = key
        with self.session.request(
            method, self.url + path, headers=hdr, timeout=5, allow_redirects=False, stream=True, **kwargs
        ) as response:
            _require(response.headers.get("Zotero-Server-ID") == self.server)
            if response.status_code in (401, 403):
                raise LibraryVerificationError("ZOTERO_LOCAL_WRITE_UNAVAILABLE")
            _require(response.status_code in statuses)
            data = bytearray()
            for part in response.iter_content(32768):
                data.extend(part)
                _require(len(data) <= _MAX_JSON)
            return response.status_code, response.headers, data

    def item(self, kind, key):
        code, _, raw = self.request("GET", f"{_API}/{kind}/{key}", (200, 404))
        if code == 404:
            return None
        return _record(json.loads(raw), key)

    def items(self, suffix):
        _, headers, raw = self.request("GET", f"{_API}/items/{suffix}?limit=100", (200,))
        rows = json.loads(raw)
        # This path is for the small, selected acceptance library. A truncated
        # inventory cannot establish that only one parent or attachment exists.
        _require(isinstance(rows, list) and len(rows) <= 100 and str(len(rows)) == headers.get("Total-Results"))
        return [_record(row, row["key"]) for row in rows]

    def create(self, data):
        # Verify the deterministic key is vacant before a version=0 create.
        _require(self.item("items", data["key"]) is None)
        _, _, raw = self.request("POST", _API + "/items", (200,), local_key=True, json=[dict(data, version=0)])
        response = json.loads(raw)
        _require(response.get("failed") == {} and response["successful"]["0"]["key"] == data["key"])


def _record(row, key):
    _key(key)
    _require(row["key"] == key and row["data"]["key"] == key and not row["data"].get("deleted"))
    return row["data"]


def _matches(doi, rows):
    return [row for row in rows if row.get("DOI", "").strip().casefold() == doi.casefold()]


def _pdf_children(api, parent):
    children = api.items(parent + "/children")
    pdfs = []
    for child in children:
        _require(child["parentItem"] == parent)
        if child["itemType"] == "attachment":
            if child.get("contentType") == "application/pdf" or child.get("filename", "").lower().endswith(".pdf"):
                _require(
                    child.get("contentType") == "application/pdf"
                    and child.get("linkMode") in ("imported_file", "imported_url")
                )
                pdfs.append(child)
    # Adding the first PDF must leave its complete inventory within the verification bound.
    _require(len(pdfs) <= 1 and (pdfs or len(children) < 100))
    return pdfs


def _readback(api, root_fd, storage, child, expected):
    name = child.get("filename")
    _require(isinstance(name, str) and 0 < len(name) <= 255 and Path(name).name == name and name not in (".", ".."))
    _, headers, _ = api.request("GET", f"{_API}/items/{child['key']}/file", (302,))
    loc = urlsplit(headers.get("Location", ""))
    _require(
        loc.scheme == "file"
        and not any((loc.netloc, loc.fragment, loc.query))
        and unquote(loc.path) == str(storage / child["key"] / name)
    )
    try:
        folder = os.open(child["key"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        finally:
            os.close(folder)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as doc:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(expected))
        retained = doc.read(_MAX_BYTES + 1)
        _require(retained == expected)
    return {"sha256": hashlib.sha256(retained).hexdigest(), "size_bytes": len(retained)}


def _saved(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and 0 < info.st_size <= 4096
        )
        raw = handle.read(4097)
        _require(len(raw) == info.st_size)
        result = json.loads(raw)
        _require(isinstance(result, dict))
        return result


def _persist(path, binding):
    staged = path.with_suffix(".partial")
    fd = os.open(staged, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(json.dumps(binding, sort_keys=True).encode())
        output.flush()
        os.fsync(output.fileno())
    os.replace(staged, path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _upload(api, job_dir, child, body, digest):
    path = job_dir / "institutional-zotero-upload.json"
    route = f"{_API}/items/{child}/file"
    cond = {"If-None-Match": "*"}
    binding = {"server_id": api.server, "child": child, "sha256": digest}
    stored = _saved(path)
    if stored is not None:
        token = stored.pop("upload_key")
        _require(stored == binding)
    else:
        _, _, raw = api.request(
            "POST",
            route,
            (200,),
            local_key=True,
            headers=cond,
            data={
                "md5": hashlib.md5(body, usedforsecurity=False).hexdigest(),
                "filename": "article.pdf",
                "mtime": 0,
                "filesize": len(body),
                "contentType": "application/pdf",
            },
        )
        data = json.loads(raw)
        if data == {"exists": 1}:
            return
        token = data["uploadKey"]
        _require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9]{32}", token))
        _require(data["url"] == f"{api.url}/api/local/uploads/{token}" and data["prefix"] == data["suffix"] == "")
        _persist(path, {**binding, "upload_key": token})
    _require(isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9]{32}", token))
    # Re-sending the same body to the same reserved local slot after process death
    # replaces its staged bytes. Zotero checks MD5, then SHA-256 readback below is authoritative.
    code, _, _ = api.request(
        "POST", "/api/local/uploads/" + token, (201, 404), headers={"Content-Type": "application/pdf"}, data=body
    )
    if code == 404:
        path.unlink()
        raise LibraryVerificationError("ZOTERO_UPLOAD_RESERVATION_EXPIRED")
    api.request("POST", route, (204,), local_key=True, headers=cond, data={"upload": token})


def _store(api, spec, doi, body, job_dir, root_fd, storage):
    coll = _key(spec["collection_key"])
    _require(api.item("collections", coll) is not None)
    title = spec["title"]
    receipt_path = job_dir / f"library-receipt-{coll}.json"
    pinned = _saved(receipt_path)
    if pinned is not None:
        _require(pinned.get("sha256") == hashlib.sha256(body).hexdigest() and pinned.get("size_bytes") == len(body))
    _require(isinstance(title, str) and title.strip() and len(title) <= 1024)
    inventory = api.items("top")
    rows = _matches(doi, inventory)
    # Reserve one slot for creation before the first mutation.
    _require(len(rows) <= 1 and (rows or len(inventory) < 100))
    if pinned is not None:
        _require(len(rows) == 1 and rows[0]["key"] == pinned.get("zotero_item_key"))
    if rows:
        parent = rows[0]["key"]
    else:
        parent = _stable_key(api.server, "parent", doi.casefold())
        api.create({"key": parent, "itemType": "journalArticle", "DOI": doi, "title": title, "collections": [coll]})

    def check_parent():
        matches = _matches(doi, api.items("top"))
        _require(len(matches) == 1 and matches[0]["key"] == parent)
        record = api.item("items", parent)
        _require(
            record
            and _matches(doi, [record])
            and coll in record["collections"]
            and record["itemType"] == "journalArticle"
            and record["title"] == title
        )

    check_parent()
    digest = hashlib.sha256(body).hexdigest()
    selected = _pdf_children(api, parent)
    new_key = _stable_key(api.server, "pdf", parent, digest)
    if pinned is not None:
        _require(len(selected) == 1 and selected[0]["key"] == pinned.get("zotero_attachment_key"))
    if not selected:
        api.create(
            {
                "key": new_key,
                "itemType": "attachment",
                "parentItem": parent,
                "linkMode": "imported_file",
                "contentType": "application/pdf",
                "filename": "article.pdf",
                "title": "Full Text PDF",
            }
        )
        selected = _pdf_children(api, parent)
        _require(len(selected) == 1 and selected[0]["key"] == new_key)
    child = selected[0]
    if not _readback(api, root_fd, storage, child, body):
        # Never fill an unrelated attachment with a missing file.
        _require(pinned is None and child["key"] == new_key and child["filename"] == "article.pdf")
        _upload(api, job_dir, new_key, body, digest)
    check_parent()
    children = _pdf_children(api, parent)
    _require(len(children) == 1 and children[0]["key"] == child["key"])
    reopened = api.item("items", child["key"])
    _require(reopened == children[0])
    retained = _readback(api, root_fd, storage, reopened, body)
    _require(retained)
    result = {
        "zotero_item_key": parent,
        "zotero_attachment_key": child["key"],
        "zotero_collection_key": coll,
        **retained,
    }
    if pinned is None:
        _persist(receipt_path, result)
    else:
        _require(result == pinned)
    (job_dir / "institutional-zotero-upload.json").unlink(missing_ok=True)
    return result


def validate_library_spec(library: dict, title: str) -> None:
    """Reject unconfigured storage before the institutional bridge is invoked."""
    try:
        _require(
            isinstance(library, dict)
            and set(library)
            == {
                "zotero_port",
                "zotero_server_id",
                "collection_key",
                "storage_root",
            }
        )
        _require(type(library["zotero_port"]) is int and 1 <= library["zotero_port"] <= 65535)
        _require(
            isinstance(library["zotero_server_id"], str)
            and re.fullmatch(r"[A-Za-z0-9]{12}", library["zotero_server_id"])
        )
        _key(library["collection_key"])
        _require(isinstance(title, str) and title.strip() and len(title) <= 1024)
        root = Path(library["storage_root"])
        _require(root.is_absolute() and root.is_dir() and root.resolve(strict=True) == root)
        if not os.environ.get("ZOTERO_INSTITUTIONAL_LOCAL_API_KEY"):
            raise LibraryVerificationError("ZOTERO_LOCAL_WRITE_UNAVAILABLE")
    except (OSError, TypeError, KeyError):
        raise LibraryVerificationError() from None


@contextmanager
def _paper_lock(root, api, doi):
    import fcntl

    # Serialize across independent bridge jobs for one DOI in this Zotero instance.
    # A different accepted byte stream has its own upload slot within that lock.
    dirname = hashlib.sha256(json.dumps([api.server, doi.casefold()]).encode()).hexdigest()
    directory = root / ("zotero-library-" + dirname)
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        _require(stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid())
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LibraryVerificationError("ZOTERO_LIBRARY_BUSY") from None
        yield directory
    finally:
        os.close(fd)


def store_verified_pdf(spec: dict, doi: str, body: bytes, job_dir: Path) -> dict:
    """Store or recover a paper, verifying one parent and its actual persisted PDF.

    `storage_root` is the absolute storage/ directory for the owner-selected local
    instance. All reads/writes use its enrolled server ID and user/0 library.
    """
    try:
        validate_library_spec({k: v for k, v in spec.items() if k != "title"}, spec["title"])
        storage = Path(spec["storage_root"])
        _require(storage.is_absolute() and storage.resolve(strict=True) == storage)
        _require(job_dir.is_dir() and not job_dir.is_symlink() and stat.S_IMODE(job_dir.stat().st_mode) == 0o700)
        _require(isinstance(doi, str) and doi.strip() and len(doi) <= 512)
        _require(isinstance(body, bytes) and 0 < len(body) <= _MAX_BYTES and body.startswith(b"%PDF-"))
        root_fd = os.open(storage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with requests.Session() as client:
                api = _Library(client, spec)
                with _paper_lock(job_dir, api, doi) as private_dir:
                    return _store(api, spec, doi, body, private_dir, root_fd, storage)
        finally:
            os.close(root_fd)
    except LibraryVerificationError:
        raise
    except (OSError, requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
        raise LibraryVerificationError() from None
