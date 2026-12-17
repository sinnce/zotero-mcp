"""A small stateful Zotero Web API stand-in for ingest tests (pyzotero surface only).

State is a JSON file so a killed process and its retry see the same library.
``kill`` names one write step after which the process SIGKILLs itself once
(the write is committed but the caller never sees the reply).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

from pyzotero.errors import ResourceNotFoundError


class FakeZotero:
    endpoint = "https://api.zotero.org"
    library_type = "users"
    library_id = "424242"

    def __init__(self, state: Path, kill: str | None = None, kill_marker: Path | None = None):
        self.state = Path(state)
        self.kill = kill
        self.kill_marker = kill_marker
        self.request = SimpleNamespace(headers={})
        if not self.state.exists():
            self._save({"items": {}, "files": {}, "writes": []})

    # persistence ----------------------------------------------------------
    def _load(self):
        return json.loads(self.state.read_text())

    def _save(self, data):
        tmp = self.state.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        os.replace(tmp, self.state)

    def _maybe_die(self, step):
        if self.kill == step and self.kill_marker is not None and not self.kill_marker.exists():
            self.kill_marker.write_text(step)
            os.kill(os.getpid(), signal.SIGKILL)

    # reads ------------------------------------------------------------------
    @staticmethod
    def _page(rows, start, limit):
        return [{"key": r["key"], "data": dict(r)} for r in rows[start : start + limit]]

    def top(self, start=0, limit=100):
        rows = [d for d in self._load()["items"].values() if "parentItem" not in d and not d.get("deleted")]
        return self._page(sorted(rows, key=lambda d: d["key"]), start, limit)

    def children(self, parent, start=0, limit=100):
        rows = [d for d in self._load()["items"].values() if d.get("parentItem") == parent]
        return self._page(sorted(rows, key=lambda d: d["key"]), start, limit)

    def item(self, key):
        data = self._load()["items"].get(key)
        if data is None:
            raise ResourceNotFoundError()
        return {"key": key, "data": dict(data)}

    def file(self, key):
        raw = self._load()["files"].get(key)
        if raw is None:
            raise ResourceNotFoundError()
        return base64.b64decode(raw)

    def item_template(self, kind):
        return {"itemType": kind, "title": "", "creators": [], "DOI": "", "extra": ""}

    # writes -----------------------------------------------------------------
    def create_items(self, items):
        data = self._load()
        (item,) = items
        key = item.get("key")
        if key in data["items"]:
            return {"successful": {}, "success": {}, "failed": {"0": {"code": 412, "message": "exists"}}}
        stored = {k: v for k, v in item.items() if k != "version"}
        data["items"][key] = stored
        data["writes"].append(["create", key, stored.get("itemType")])
        self._save(data)
        self._maybe_die("after_create_" + stored.get("itemType", ""))
        return {"successful": {"0": {"key": key, "data": stored}}, "success": {"0": key}, "failed": {}}

    def upload_attachments(self, attachments, basedir=None):
        (attachment,) = attachments
        body = (Path(basedir) / attachment["filename"]).read_bytes()
        data = self._load()
        key = attachment["key"]
        data["files"][key] = base64.b64encode(body).decode()
        data["items"][key]["md5"] = hashlib.md5(body).hexdigest()
        data["writes"].append(["upload", key, len(body)])
        self._save(data)
        self._maybe_die("after_upload")
        return {"success": [attachment], "failure": [], "unchanged": []}

    # assertions ---------------------------------------------------------------
    def summary(self, doi):
        data = self._load()
        items = data["items"]
        parents = [d for d in items.values() if "parentItem" not in d and d.get("DOI", "").casefold() == doi.casefold()]
        children = [d for d in items.values() if parents and d.get("parentItem") == parents[0]["key"]]
        pdfs = [d for d in children if d.get("itemType") == "attachment" and d.get("contentType") == "application/pdf"]
        notes = [d for d in children if d.get("itemType") == "note"]
        return {
            "parents": len(parents),
            "pdfs": len(pdfs),
            "notes": len(notes),
            "pdf_sha256": [
                hashlib.sha256(base64.b64decode(data["files"][d["key"]])).hexdigest()
                for d in pdfs
                if d["key"] in data["files"]
            ],
            "filenames": [d.get("filename") for d in pdfs],
            "writes": data["writes"],
        }
