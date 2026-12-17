"""Ingest orchestration — create Zotero item + optional attachment."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import mimetypes
import os
import re
import stat
import time
from contextlib import contextmanager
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


class PreflightTimeout(ValueError):
    """The inventory scan passed its aggregate deadline; nothing about the library is known."""


def _in_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise PreflightTimeout("Zotero inventory scan exceeded its deadline")


def _records(zot, method, *args, deadline=None):
    for _, data in _record_rows(zot, method, *args, deadline=deadline):
        yield data


def _record_rows(zot, method, *args, deadline=None):
    seen = set()
    first_version = None
    for start in range(0, _PAGE_SIZE * _MAX_PAGES, _PAGE_SIZE):
        _in_time(deadline)  # Before every page request: bounds the scan, not one HTTP call.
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
                yield row, data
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


def _duplicate(zot, doi, arxiv_id, deadline=None):
    # Zotero quick search does not search the DOI field. Check top-level item
    # data; a search failure must never authorize a new write.
    keys = [data["key"] for data in _records(zot, zot.top, deadline=deadline) if _matches(data, doi, arxiv_id)]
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


@dataclasses.dataclass(frozen=True)
class _Artifact:
    """One immutable binding of the file to ingest: every check uses these values."""

    sha256: str
    md5: str
    byte_count: int
    pdf_magic: bool = False


# Zotero's own per-file upload ceiling is far below this; it only bounds a read.
_MAX_INGEST_BYTES = 512 * 1024 * 1024
_READ_BLOCK = 1024 * 1024


# The PDF header may follow leading bytes; readers accept it within the first KiB.
_PDF_HEADER_WINDOW = 1024


def _pdf_signature(head: bytes) -> bool:
    return b"%PDF-" in head[:_PDF_HEADER_WINDOW]


class _UnreadableFile(Exception):
    pass


def _file_hashes(path) -> _Artifact:
    """Hash a regular file through one verified descriptor, with a byte cap.

    The open never blocks (a FIFO or device path fails the regular-file check
    instead of hanging), and the digest comes from the descriptor that passed it.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise _UnreadableFile() from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_INGEST_BYTES:
            raise _UnreadableFile()
        sha256 = hashlib.sha256()
        md5 = hashlib.md5(usedforsecurity=False)
        byte_count = 0
        head = b""
        while True:
            block = os.read(fd, _READ_BLOCK)
            if not block:
                break
            byte_count += len(block)
            if byte_count > _MAX_INGEST_BYTES:
                raise _UnreadableFile()
            if len(head) < _PDF_HEADER_WINDOW:
                head += block[: _PDF_HEADER_WINDOW - len(head)]
            sha256.update(block)
            md5.update(block)
        return _Artifact(sha256.hexdigest(), md5.hexdigest(), byte_count, _pdf_signature(head))
    except OSError:
        raise _UnreadableFile() from None
    finally:
        os.close(fd)


class _AttachmentBytesMismatch(ValueError):
    pass


def _stored(zot, key, artifact: _Artifact):
    """Read the persisted bytes back; True only for exactly the bound artifact."""
    try:
        body = zot.file(key)
    except ResourceNotFoundError:
        return False
    if not isinstance(body, bytes):
        raise ValueError("Zotero attachment file response was not bytes")
    if len(body) != artifact.byte_count or hashlib.sha256(body).hexdigest() != artifact.sha256:
        raise _AttachmentBytesMismatch("Zotero attachment has different bytes")
    return True


def _stored_bytes(zot, key):
    """The persisted bytes of an attachment, or ``None`` when Zotero has no file."""
    try:
        body = zot.file(key)
    except ResourceNotFoundError:
        return None
    if not isinstance(body, bytes):
        raise ValueError("Zotero attachment file response was not bytes")
    return body


class LockBusy(Exception):
    """Another process (or call) holds the exclusive lock for this identity."""


_LibraryBusy = LockBusy


def _lock_root() -> Path:
    configured = os.environ.get("ZOTERO_MCP_LOCK_DIR")
    if configured:
        return Path(configured)
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "zotero-mcp" / "ingest-locks"


@contextmanager
def exclusive_lock(identity: list[str]):
    """Hold a non-blocking exclusive file lock named by ``identity`` across processes.

    Contention raises ``LockBusy`` on entry instead of waiting. Without
    ``fcntl`` (non-POSIX) nothing is serialized.
    """
    try:
        import fcntl
    except ImportError:
        yield
        return
    root = _lock_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = hashlib.sha256(json.dumps(identity).encode()).hexdigest() + ".lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(root / name, flags, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockBusy() from None
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def _parent_lock(zot, parent):
    """Serialize attachment writes for one parent in one library across processes.

    A concurrent writer for the same parent gets ``LockBusy`` instead of
    racing the inventory; a retry then finds and verifies the stored PDF.
    """
    return exclusive_lock(
        [
            str(getattr(zot, "endpoint", "")),
            str(getattr(zot, "library_type", "")),
            str(getattr(zot, "library_id", "")),
            parent,
        ]
    )


def _attachment_error(result, code, message, *, recoverable=True):
    result.attachment_status = "failed"
    result.attachment_error = PipelineError(step="attach", code=code, message=message, recoverable=recoverable)
    return result


_IMPORTED = ("imported_file", "imported_url")
# Declared types that reliably exclude PDF content; anything else (untyped,
# unknown, octet-stream, x-download, ...) is decided by the stored bytes.
_NON_PDF_TYPES = re.compile(
    r"(text|image|audio|video|message|font)/|application/(epub|zip|json|xml|msword|vnd\.|x-tex|x-bibtex|rtf)",
    re.IGNORECASE,
)


def _pdf_declared(data):
    """Any metadata evidence of a PDF: a .pdf name or a PDF-ish MIME type (application/x-pdf, text/pdf, ...)."""
    mime = (data.get("contentType") or "").lower()
    return "pdf" in mime or "acrobat" in mime or data.get("filename", "").lower().endswith(".pdf")


def _pdf_excluded(data):
    return not _pdf_declared(data) and bool(_NON_PDF_TYPES.match(data.get("contentType") or ""))


def _attach(zot, result, path, artifact: _Artifact | None, is_pdf: bool = False):
    if artifact is None:
        return _attachment_error(
            result, "ATTACHMENT_FILE_UNAVAILABLE", "The requested file is not a readable regular file."
        )
    try:
        with _parent_lock(zot, result.item_key):
            # Any evidence makes it a PDF: verified type, a .pdf name or the signature.
            is_pdf = is_pdf or artifact.pdf_magic or path.name.lower().endswith(".pdf")
            return _attach_locked(zot, result, path, artifact, is_pdf)
    except _LibraryBusy:
        return _attachment_error(
            result, "ZOTERO_LIBRARY_BUSY", "Another ingest is writing an attachment for this item; retry."
        )
    except OSError:
        return _attachment_error(result, "ATTACHMENT_UNVERIFIED", "The ingest lock could not be acquired.")


def _conflict(result, data, code, message):
    result.attachment_key = data["key"]
    return _attachment_error(result, code, message, recoverable=False)


def _attach_locked(zot, result, path, artifact: _Artifact, is_pdf: bool):
    """Reuse, refuse or create the attachment for ``artifact`` under the parent.

    The inventory does not trust filenames or MIME types to find these bytes:
    every imported child with the deterministic key or the same MD5 is a
    candidate, and only verified stored bytes make it reusable. Linked
    attachments are outside Zotero storage and are never reused. For a PDF the
    parent keeps one PDF: any other PDF child is an explicit conflict.
    """
    parent = result.item_key
    md5 = artifact.md5
    expected_key = _key("ordinary-ingest-attachment", parent, artifact.sha256)
    content_type = "application/pdf" if is_pdf else (mimetypes.guess_type(path.name)[0] or "application/octet-stream")

    def matches(data):
        return (
            data.get("itemType") == "attachment"
            and data.get("parentItem") == parent
            and data.get("linkMode") == "imported_file"
            and data.get("filename") == path.name
        )

    def same(data):
        return data["key"] == expected_key or data.get("md5") == md5

    def equal(body):
        return (
            body is not None
            and len(body) == artifact.byte_count
            and hashlib.sha256(body).hexdigest() == artifact.sha256
        )

    try:
        children = [
            data
            for data in _records(zot, zot.children, parent)
            if data.get("itemType") == "attachment" and data.get("parentItem") == parent
        ]
        for data in children:
            if data.get("linkMode") not in _IMPORTED and (same(data) or (is_pdf and _pdf_declared(data))):
                return _conflict(
                    result,
                    data,
                    "ATTACHMENT_EXISTS_LINKED",
                    "The item has a linked attachment outside Zotero storage for this file; nothing was written.",
                )
        imported = [data for data in children if data.get("linkMode") in _IMPORTED]
        ours = [data for data in imported if same(data)]
        if len(ours) > 1:
            return _attachment_error(
                result, "ATTACHMENT_CONFLICT", "Multiple Zotero attachments match the file.", recoverable=False
            )
        if ours:
            child = ours[0]
            result.attachment_key = child["key"]
            if _stored(zot, child["key"], artifact):
                result.attachment_status = "stored"
                return result
            # Only our own deterministic child, created before its upload was lost, may be completed.
            if child["key"] != expected_key or not matches(child) or child.get("md5"):
                return _attachment_error(
                    result,
                    "ATTACHMENT_CONFLICT",
                    "The existing attachment could not be verified for this file.",
                    recoverable=False,
                )
        # Before any write (a new child or the upload into our empty one), the
        # rest of the inventory must allow it.
        others = [data for data in imported if data not in ours]
        if is_pdf:
            for data in others:
                declared = _pdf_declared(data)
                if not declared and _pdf_excluded(data):
                    continue
                if declared and data.get("md5"):
                    # A different digest on a declared PDF is a different PDF.
                    return _conflict(
                        result,
                        data,
                        "ATTACHMENT_EXISTS_DIFFERENT_BYTES",
                        "The item already has a different PDF; nothing was written.",
                    )
                # Metadata cannot settle it: only the stored bytes can.
                body = _stored_bytes(zot, data["key"])
                if equal(body):
                    result.attachment_key = data["key"]
                    result.attachment_status = "stored"
                    return result
                if body is None:
                    return _conflict(
                        result,
                        data,
                        "ATTACHMENT_CONFLICT",
                        "The item has an attachment whose bytes cannot be verified.",
                    )
                if declared or _pdf_signature(body):
                    # A declared PDF with other bytes is a conflict even if its bytes do not sniff as PDF.
                    return _conflict(
                        result,
                        data,
                        "ATTACHMENT_EXISTS_DIFFERENT_BYTES",
                        "The item already has a different PDF; nothing was written.",
                    )
        elif not ours:
            for data in others:
                if data.get("filename") == path.name:
                    result.attachment_key = data["key"]
                    if _stored(zot, data["key"], artifact):
                        result.attachment_status = "stored"
                        return result
                    return _attachment_error(
                        result,
                        "ATTACHMENT_CONFLICT",
                        "The existing attachment could not be verified for this file.",
                        recoverable=False,
                    )
        if not ours:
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
            "ATTACHMENT_EXISTS_DIFFERENT_BYTES" if is_pdf else "ATTACHMENT_CONFLICT",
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
        # Readback must match the same binding that was checked before writing.
        if _stored(zot, result.attachment_key, artifact):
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
    caller_assertions: dict[str, str] | None = None,
    artifact_type: str | None = None,
) -> IngestResult | PipelineError:
    """Create or reuse the Zotero item and attach ``file_path``.

    ``provenance`` comes from a trusted acquisition. Its ``sha256`` and
    ``byte_count``, when set, are the acquisition's artifact binding: the file
    is hashed once here and nothing is written if it differs. The recorded
    digest is always the one computed here. ``caller_assertions`` are
    unverified claims; they are recorded under a ``caller_asserted_`` prefix
    and never as provenance. ``artifact_type="pdf"`` comes from an acquisition
    that validated the document; otherwise the file's own ``%PDF-`` signature,
    never its name, decides whether the one-PDF-per-item rule applies.
    """
    if provenance is None:
        provenance = ProvenanceMetadata()

    artifact = None
    if file_path is not None:
        try:
            artifact = _file_hashes(Path(file_path))
        except _UnreadableFile:
            artifact = None
    is_pdf = artifact_type == "pdf"
    if artifact is not None and (
        (provenance.sha256 is not None and provenance.sha256 != artifact.sha256)
        or (provenance.byte_count is not None and provenance.byte_count != artifact.byte_count)
    ):
        return PipelineError(
            step="ingest",
            code="ARTIFACT_BINDING_MISMATCH",
            message="The file differs from the acquired artifact; nothing was written.",
            recoverable=False,
        )
    # Only digests computed from the bytes being attached are ever recorded.
    provenance = dataclasses.replace(
        provenance,
        sha256=artifact.sha256 if artifact else None,
        byte_count=artifact.byte_count if artifact else None,
    )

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
        return _attach(write_zot, result, Path(file_path), artifact, is_pdf)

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
    for field, value in sorted((caller_assertions or {}).items()):
        if re.fullmatch(r"[a-z_]{1,40}", field) and isinstance(value, str) and value.strip():
            prov_lines.append(f"caller_asserted_{field}: {' '.join(value.split())[:200]}")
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
        _attach(write_zot, result, Path(file_path), artifact, is_pdf)
        if result.attachment_error and not expected_key:
            result.attachment_error.recoverable = False
    return result


# Verified institutional ingest -------------------------------------------------
#
# Linux is the only Zotero writer for an institutional transfer. These helpers
# keep one parent per DOI with one PDF, and a provenance note whose key is
# derived from (parent, sha256), so a later job can tell that the stored PDF is
# the verified one without asking any publisher. The write itself is
# ``ingest_paper`` with its one-PDF-per-parent rule; these only look.

_VERIFIED_PDF_WINDOW = 1024


def provenance_note_key(parent: str, sha256: str) -> str:
    return _key("ingest-provenance", parent, sha256)


def _enclosure_length(row):
    """The stored file size Zotero reports in ``links.enclosure.length``, if any."""
    links = row.get("links")
    enclosure = links.get("enclosure") if isinstance(links, dict) else None
    length = enclosure.get("length") if isinstance(enclosure, dict) else None
    return length if type(length) is int and length >= 0 else None


def _children(zot, parent, deadline=None, sizes=None):
    """Attachments and notes of ``parent``; ``sizes`` (a dict) receives reported file sizes."""
    rows = []
    for row, data in _record_rows(zot, zot.children, parent, deadline=deadline):
        if data.get("parentItem") == parent:
            rows.append(data)
            if sizes is not None and _enclosure_length(row) is not None:
                sizes[data["key"]] = _enclosure_length(row)
    attachments = [data for data in rows if data.get("itemType") == "attachment"]
    notes = {data["key"]: data for data in rows if data.get("itemType") == "note"}
    return attachments, notes


def _declares_pdf(data):
    mime = (data.get("contentType") or "").lower()
    return "pdf" in mime or "acrobat" in mime or data.get("filename", "").lower().endswith(".pdf")


class ExistingPdfUnverified(ValueError):
    """A PDF is stored under the DOI's parent, but it cannot be verified as the article.

    It is neither a duplicate (that needs verified bytes) nor room for a new
    download (the one-PDF-per-parent rule would refuse a second PDF).
    """


def _stored_pdfs(zot, attachments, deadline=None, max_bytes=None, sizes=None):
    """Every child that is a PDF by its metadata or by its stored bytes, with those bytes.

    A linked PDF is outside Zotero storage and cannot be verified: it is refused.
    With ``max_bytes``, a file Zotero reports (``sizes``) as larger is refused
    before it is read, PDF or not (unread bytes cannot be ruled out as a PDF);
    a PDF found larger after the read is refused too.
    """
    found = []
    for data in attachments:
        declared = _declares_pdf(data)
        if data.get("linkMode") not in _IMPORTED:
            if declared:
                raise ExistingPdfUnverified("The parent has a linked PDF")
            continue
        _in_time(deadline)
        if max_bytes is not None and (sizes or {}).get(data["key"], 0) > max_bytes:
            raise ExistingPdfUnverified("The parent stores a file over the size limit")
        body = _stored_bytes(zot, data["key"])
        if declared or (body is not None and b"%PDF-" in body[:_VERIFIED_PDF_WINDOW]):
            if max_bytes is not None and body is not None and len(body) > max_bytes:
                raise ExistingPdfUnverified("The parent stores a PDF over the size limit")
            found.append((data, body))
    return found


def verified_pdf_preflight(
    zot, doi: str, verify, deadline: float | None = None, max_bytes: int | None = None
) -> dict | None:
    """The verified stored PDF for ``doi``, or ``None`` when the library has no PDF for it.

    Any stored PDF under the DOI's parent ends an institutional request before
    dispatch: the one-PDF-per-parent rule would refuse a second one. It is a
    duplicate only after ``verify(body)`` (the verifier new downloads pass)
    accepts its stored bytes; ``verify`` returns the article proof or raises.
    A PDF that cannot be verified (linked, missing file, more than one, or bytes
    the verifier refuses as ``ExistingPdfUnverified``) raises
    ``ExistingPdfUnverified``. ``provenance_note_key`` is set when the stored
    bytes are the ones a verified transfer recorded. ``deadline`` (monotonic)
    bounds the whole inventory scan with ``PreflightTimeout``; it is checked
    before every page and file request and before ``verify``, which has its own
    worker limits. ``max_bytes`` refuses a stored PDF over it, and any file
    Zotero reports as larger before reading it.
    """
    parent = _duplicate(zot, doi.strip().casefold(), None, deadline)
    if parent is None:
        return None
    sizes = {}
    attachments, notes = _children(zot, parent, deadline, sizes)
    pdfs = _stored_pdfs(zot, attachments, deadline, max_bytes, sizes)
    if not pdfs:
        return None
    (data, body), *rest = pdfs
    if rest or body is None:
        # More than one PDF, or a PDF entry without a stored file: not a duplicate, a conflict.
        raise ExistingPdfUnverified("The parent has no single stored PDF")
    _in_time(deadline)
    article = verify(body)
    digest = hashlib.sha256(body).hexdigest()
    note = provenance_note_key(parent, digest)
    return {
        "item_key": parent,
        "attachment_key": data["key"],
        "sha256": digest,
        "size_bytes": len(body),
        "provenance_note_key": note if note in notes else None,
        "article": article,
    }


def _note_html(lines: list[str]) -> str:
    from html import escape

    return "<p>" + "<br/>".join(escape(line) for line in lines) + "</p>"


def ensure_provenance_note(zot, parent: str, sha256: str, lines: list[str]) -> str:
    """Create, or find, the one provenance note for (parent, sha256)."""
    key = provenance_note_key(parent, sha256)
    marker = f"sha256: {sha256}"
    if marker not in lines:
        raise ValueError("Provenance note must name its digest")

    def matches(data):
        return data.get("itemType") == "note" and data.get("parentItem") == parent and marker in data.get("note", "")

    _, notes = _children(zot, parent)
    if key in notes:
        if not matches(notes[key]):
            raise ValueError("Provenance note key is taken by another note")
        return key
    return _create(zot, {"itemType": "note", "parentItem": parent, "note": _note_html(lines)}, key, matches)


def single_pdf_readback(zot, parent: str, attachment_key: str, sha256: str, size: int) -> None:
    """After a write: exactly one PDF under ``parent``, holding exactly these bytes."""
    attachments, _ = _children(zot, parent)
    pdfs = _stored_pdfs(zot, attachments)
    if len(pdfs) != 1 or pdfs[0][0]["key"] != attachment_key:
        raise ValueError("Parent does not hold exactly the one verified PDF")
    body = pdfs[0][1]
    if body is None or len(body) != size or hashlib.sha256(body).hexdigest() != sha256:
        raise ValueError("Stored PDF differs from the verified transfer")
