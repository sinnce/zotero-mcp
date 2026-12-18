"""Shared test fixtures for Zotero MCP tests."""

import hashlib
import tempfile

import pytest

from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult

_PDF_CACHE: dict = {}


@pytest.fixture(autouse=True)
def _ingest_lock_dir(tmp_path_factory, monkeypatch):
    """Keep per-parent ingest locks out of the real user state directory."""
    monkeypatch.setenv("ZOTERO_MCP_LOCK_DIR", str(tmp_path_factory.mktemp("ingest-locks")))


def make_pdf(tag="synthetic", pages: int = 1) -> bytes:
    """Deterministic, structurally valid synthetic PDF (acquisition validates real structure)."""
    import pymupdf

    key = (str(tag), pages)
    if key not in _PDF_CACHE:
        with pymupdf.open() as doc:
            for i in range(pages):
                doc.new_page().insert_text((72, 72), f"{tag} page {i + 1}")
            doc.set_metadata({})
            _PDF_CACHE[key] = doc.tobytes(no_new_id=True)
    return _PDF_CACHE[key]


class DummyContext:
    """No-op MCP context for unit tests."""

    def info(self, *_args, **_kwargs):
        return None

    def error(self, *_args, **_kwargs):
        return None

    def warn(self, *_args, **_kwargs):
        return None

    def warning(self, *_args, **_kwargs):
        return None


class FakeZotero:
    """Minimal pyzotero client stub. Extend per test file as needed."""

    def __init__(self):
        self.created = []
        self.updated = []
        self._items = []
        self._collections = []
        self._children = {}
        self.library_id = "12345"
        self.library_type = "user"

    def default_headers(self):
        # pyzotero's authenticated request headers; raw writes must reuse them.
        return {"Zotero-API-Version": "3", "Zotero-API-Key": "fake-api-key"}

    def item(self, item_key):
        for it in self._items:
            if it.get("key") == item_key:
                return it
        return {"key": item_key, "version": 1, "data": {"title": "Item " + item_key}}

    def items(self, **kwargs):
        return self._items

    def collections(self, **kwargs):
        return self._collections

    def children(self, item_key, **kwargs):
        return self._children.get(item_key, [])

    def create_items(self, items, **kwargs):
        self.created.extend(items)
        result = {}
        for i, item in enumerate(items):
            result[str(i)] = f"KEY{i:04d}"
        return {"success": result, "successful": {}, "failed": {}}

    def create_collections(self, colls, **kwargs):
        result = {}
        for i, c in enumerate(colls):
            result[str(i)] = f"COL{i:04d}"
        return {"success": result, "successful": {}, "failed": {}}

    def update_item(self, item, **kwargs):
        self.updated.append(item)
        # Simulate httpx.Response
        return _FakeResponse(204)

    def item_template(self, item_type):
        """Return a minimal Zotero item template."""
        base = {
            "itemType": item_type,
            "title": "",
            "creators": [],
            "tags": [],
            "collections": [],
            "relations": {},
            "date": "",
            "abstractNote": "",
            "url": "",
            "DOI": "",
            "extra": "",
        }
        if item_type in ("journalArticle", "preprint"):
            base.update(
                {
                    "publicationTitle": "",
                    "volume": "",
                    "issue": "",
                    "pages": "",
                    "ISSN": "",
                }
            )
        if item_type == "book":
            base.update(
                {
                    "publisher": "",
                    "place": "",
                    "ISBN": "",
                    "numPages": "",
                }
            )
        return base

    def addto_collection(self, collection_key, items, **kwargs):
        return _FakeResponse(204)

    def deletefrom_collection(self, collection_key, item, **kwargs):
        return _FakeResponse(204)

    def everything(self, method, *args, **kwargs):
        if callable(method):
            return method(*args, **kwargs)
        return method

    def collection_items(self, key, **kwargs):
        return [it for it in self._items if key in it.get("data", {}).get("collections", [])]

    def file(self, key, **kwargs):
        return b""

    def dump(self, key, filename=None, path=None):
        """Create a dummy file so code that checks os.path.exists passes."""
        if path and filename:
            import os

            filepath = os.path.join(path, filename)
            with open(filepath, "wb") as f:
                f.write(b"%PDF-1.4 fake")
        return None

    def num_collectionitems(self, key):
        return len(self.collection_items(key))


class _FakeResponse:
    """Minimal httpx.Response stub."""

    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text

    @property
    def is_success(self):
        return 200 <= self.status_code < 300


@pytest.fixture
def dummy_ctx():
    return DummyContext()


# Whether the bridge is configured decides the acquisition channel, so no
# test may inherit bridge settings from the developer environment.
_BRIDGE_ENV_VARS = (
    "BRIDGE_SERVER_URL",
    "ZOTERO_BRIDGE_TOKEN",
    "BRIDGE_AUTH_TOKEN",
    "BRIDGE_TOKEN",
    "BRIDGE_ALLOWED_DOMAINS",
)


@pytest.fixture(autouse=True)
def _isolate_bridge_env(monkeypatch):
    for name in _BRIDGE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake_zot():
    return FakeZotero()


@pytest.fixture
def bridge_artifact(tmp_path, monkeypatch):
    """Stage a real file and return a complete bridge result that declares it.

    Verified copies handed to the caller land in a per-test temp root rather
    than the system temp directory.
    """
    caller_tmp = tmp_path / "caller-tmp"
    caller_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(caller_tmp))

    def _make(name="paper.pdf", content=None):
        if content is None:
            content = make_pdf("staged bridge artifact")
        path = tmp_path / name
        path.write_bytes(content)
        return BridgeDownloadResult(
            status="complete",
            auth_state="ready",
            file_path=str(path),
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            content_type="application/pdf",
        )

    return _make
