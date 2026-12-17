"""Ingest orchestration — create Zotero item + optional attachment."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
from pathlib import Path

from pyzotero.errors import RequestEntityTooLargeError, ResourceNotFoundError

from .types import IngestResult, PipelineError, ProvenanceMetadata

_PAGE_SIZE = 100
_MAX_PAGES = 100
_KEY_ALPHABET = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"


def _key(*parts: str) -> str:
    value = int.from_bytes(hashlib.sha256(json.dumps(parts).encode()).digest(), "big")
    chars = []
    for _ in range(8):
        value, digit = divmod(value, len(_KEY_ALPHABET))
        chars.append(_KEY_ALPHABET[digit])
    return "".join(chars)


def _records(zot, method, *args):
    seen = set()
    first_version = None
    for start in range(0, _PAGE_SIZE * _MAX_PAGES, _PAGE_SIZE):
        batch = method(*args, start=start, limit=_PAGE_SIZE)
        if not isinstance(batch, list) or len(batch) > _PAGE_SIZE:
            raise ValueError("Unexpected Zotero inventory response")
        headers = zot.request.headers
        version = headers.get("Last-Modified-Version")
        if start == 0:
            first_version = version
        elif version != first_version:
            raise ValueError("Zotero inventory changed during pagination")
        total = headers.get("Total-Results")
        if isinstance(total, str) and len(batch) != min(_PAGE_SIZE, max(0, int(total) - start)):
            raise ValueError("Incomplete Zotero inventory")
        for row in batch:
            data = row["data"]
            key = data["key"]
            if not key or row.get("key", key) != key or key in seen:
                raise ValueError("Inconsistent Zotero inventory")
            seen.add(key)
            if not data.get("deleted"):
                yield data
        if len(batch) < _PAGE_SIZE:
            return
    raise ValueError("Zotero inventory exceeds the ingest pagination limit")


def _matches(data, doi, arxiv_id):
    stored_doi = data.get("DOI", "").strip().casefold()
    if doi and stored_doi:
        return stored_doi == doi
    return bool(
        arxiv_id
        and re.search(
            r"(?im)^arxiv\s*:\s*(?:https?://arxiv\.org/abs/)?" + re.escape(arxiv_id) + r"(?:v[0-9]+)?\s*$",
            data.get("extra", ""),
        )
    )


def _duplicate(zot, doi, arxiv_id):
    # Zotero quick search does not search the DOI field. Check top-level item
    # data; a search failure must never authorize a new write.
    keys = [data["key"] for data in _records(zot, zot.top) if _matches(data, doi, arxiv_id)]
    if len(keys) > 1:
        raise ValueError("Multiple Zotero items match the paper identifier")
    return keys[0] if keys else None


def _create(zot, data, expected_key, matches):
    # Version zero lets Zotero reject a concurrent insert or key collision
    # without overwriting an existing object.
    if expected_key:
        data.update(key=expected_key, version=0)
    try:
        response = zot.create_items([data])
        key = response.get("successful", {}).get("0", {}).get("key") or response.get("success", {}).get("0")
        if key and (not expected_key or key == expected_key):
            return key
    except Exception:
        if not expected_key:
            raise
    if expected_key:
        # A write timeout or a competing request can leave the item committed.
        saved = zot.item(expected_key)["data"]
        if saved.get("key") == expected_key and not saved.get("deleted") and matches(saved):
            return expected_key
    raise ValueError("Zotero item creation could not be confirmed")


def _file_hashes(path):
    sha256 = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha256.update(block)
            md5.update(block)
    return sha256.hexdigest(), md5.hexdigest()


class _AttachmentBytesMismatch(ValueError):
    pass


def _stored(zot, key, sha256):
    try:
        body = zot.file(key)
    except ResourceNotFoundError:
        return False
    if not isinstance(body, bytes):
        raise ValueError("Zotero attachment file response was not bytes")
    if hashlib.sha256(body).hexdigest() != sha256:
        raise _AttachmentBytesMismatch("Zotero attachment has different bytes")
    return True


def _attachment_error(result, code, message, *, recoverable=True):
    result.attachment_status = "failed"
    result.attachment_error = PipelineError(step="attach", code=code, message=message, recoverable=recoverable)
    return result


def _attach(zot, result, path):
    try:
        if not path.is_file():
            raise OSError("Missing file")
        sha256, md5 = _file_hashes(path)
    except OSError:
        return _attachment_error(result, "ATTACHMENT_FILE_UNAVAILABLE", "The requested file could not be read.")

    parent = result.item_key
    expected_key = _key("ordinary-ingest-attachment", parent, sha256)
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

    def matches(data):
        return (
            data.get("itemType") == "attachment"
            and data.get("parentItem") == parent
            and data.get("linkMode") == "imported_file"
            and data.get("filename") == path.name
        )

    try:
        candidates = [
            data
            for data in _records(zot, zot.children, parent)
            if data.get("itemType") == "attachment"
            and data.get("parentItem") == parent
            and data.get("linkMode") in ("imported_file", "imported_url")
            and (
                data["key"] == expected_key
                or data.get("filename") == path.name
                or data.get("md5") == md5
                # A renamed retry can be the same legacy partial write.
                or (
                    content_type == "application/pdf"
                    and not data.get("md5")
                    and (
                        data.get("contentType") == "application/pdf"
                        or data.get("filename", "").lower().endswith(".pdf")
                    )
                )
            )
        ]
        if len(candidates) > 1:
            return _attachment_error(
                result, "ATTACHMENT_CONFLICT", "Multiple Zotero attachments match the file.", recoverable=False
            )
        if candidates:
            child = candidates[0]
            result.attachment_key = child["key"]
            if _stored(zot, child["key"], sha256):
                result.attachment_status = "stored"
                return result
            if child["key"] != expected_key or not matches(child) or child.get("md5"):
                return _attachment_error(
                    result,
                    "ATTACHMENT_CONFLICT",
                    "The existing attachment could not be verified for this file.",
                    recoverable=False,
                )
        else:
            result.attachment_key = _create(
                zot,
                {
                    "itemType": "attachment",
                    "linkMode": "imported_file",
                    "parentItem": parent,
                    "title": path.name,
                    "contentType": content_type,
                    "filename": path.name,
                },
                expected_key,
                matches,
            )
    except _AttachmentBytesMismatch:
        return _attachment_error(
            result,
            "ATTACHMENT_CONFLICT",
            "The existing attachment contains different bytes.",
            recoverable=False,
        )
    except Exception:
        return _attachment_error(result, "ATTACHMENT_UNVERIFIED", "The Zotero attachment could not be reconciled.")

    try:
        # Passing a key tells Pyzotero to upload to this child. The API receives
        # a basename, while Pyzotero reads the file relative to basedir.
        zot.upload_attachments([{"key": result.attachment_key, "filename": path.name}], basedir=str(path.parent))
    except RequestEntityTooLargeError:
        return _attachment_error(result, "ATTACHMENT_QUOTA_EXCEEDED", "Zotero rejected the upload with HTTP 413.")
    except Exception:
        # A registration response can be lost after the bytes are stored.
        pass

    try:
        if _stored(zot, result.attachment_key, sha256):
            result.attachment_status = "stored"
            return result
    except Exception:
        pass
    return _attachment_error(result, "ATTACHMENT_NOT_VERIFIED", "Zotero did not confirm storage of the requested file.")


def ingest_paper(
    write_zot,
    read_zot,
    *,
    title: str,
    doi: str | None = None,
    arxiv_id: str | None = None,
    authors: str | list[str] | None = None,
    journal: str | None = None,
    year: str | None = None,
    abstract: str | None = None,
    file_path: Path | None = None,
    provenance: ProvenanceMetadata | None = None,
) -> IngestResult | PipelineError:
    if provenance is None:
        provenance = ProvenanceMetadata()

    doi_identity = doi.strip().casefold() if doi else None
    arxiv_identity = re.sub(r"v[0-9]+$", "", arxiv_id.strip(), flags=re.IGNORECASE) if arxiv_id else None
    try:
        existing_key = _duplicate(write_zot, doi_identity, arxiv_identity) if doi_identity or arxiv_identity else None
        local_key = None
        if not existing_key and read_zot is not write_zot and (doi_identity or arxiv_identity):
            local_key = _duplicate(read_zot, doi_identity, arxiv_identity)
    except Exception:
        return PipelineError(
            step="ingest",
            code="DUPLICATE_CHECK_FAILED",
            message="Could not verify a unique Zotero item for this identifier.",
            recoverable=True,
        )
    if existing_key or local_key:
        result = IngestResult(
            item_key=existing_key or local_key,
            provenance=ProvenanceMetadata(access_source="duplicate_detected"),
        )
        if file_path is None:
            return result
        if not existing_key:
            return _attachment_error(
                result, "ATTACHMENT_WRITE_ITEM_UNAVAILABLE", "The existing item was only found on the read client."
            )
        return _attach(write_zot, result, Path(file_path))

    try:
        template = write_zot.item_template("journalArticle")
    except Exception as e:
        return PipelineError(step="ingest", code="TEMPLATE_ERROR", message=str(e), recoverable=False)

    template["title"] = title
    if doi:
        template["DOI"] = doi
    if journal:
        template["publicationTitle"] = journal
    if year:
        template["date"] = year
    if abstract:
        template["abstractNote"] = abstract
    if authors:
        author_names = authors.split(",") if isinstance(authors, str) else authors
        template["creators"] = [
            {"creatorType": "author", "name": author_name.strip()}
            for author_name in author_names
            if author_name.strip()
        ]

    prov_lines = ["[Paper Ingest Provenance]"]
    for field in [
        "access_source",
        "resolver_name",
        "proxy_provider",
        "artifact_type",
        "extraction_backend",
        "fallback_reason",
        "license",
        "has_fulltext",
        "sha256",
        "byte_count",
    ]:
        val = getattr(provenance, field, None)
        if val is not None:
            prov_lines.append(f"{field}: {val}")
    if arxiv_identity:
        prov_lines.insert(0, f"arXiv: {arxiv_identity}")
    template["extra"] = "\n".join(prov_lines)

    # Calls without a persistent identifier retain their existing create behavior.
    expected_key = None
    if doi_identity:
        expected_key = _key("ordinary-ingest-doi", doi_identity)
    elif arxiv_identity:
        expected_key = _key("ordinary-ingest-arxiv", arxiv_identity)
    try:
        item_key = _create(
            write_zot,
            template,
            expected_key,
            lambda data: _matches(data, doi_identity, arxiv_identity),
        )
    except Exception:
        return PipelineError(
            step="ingest",
            code="CREATE_ERROR",
            message="Could not confirm Zotero item creation.",
            recoverable=bool(expected_key),
        )

    result = IngestResult(item_key=item_key, provenance=provenance)
    if file_path is not None:
        _attach(write_zot, result, Path(file_path))
        if result.attachment_error and not expected_key:
            result.attachment_error.recoverable = False
    return result
