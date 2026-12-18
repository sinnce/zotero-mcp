"""Structural PDF validation for acquired artifacts, in a bounded local worker.

A ``%PDF`` prefix or a matching hash only proves which bytes arrived, not that
they are a usable document: a truncated or partial transfer keeps the prefix
and hashes consistently. Every acquired PDF must parse with PyMuPDF (the ``pdf``
extra) without repair, must not need a password, must have at least one page,
every page must load, and the file must end with an end-of-file marker.

Native parsing of untrusted bytes never runs in the server process: a separate
interpreter parses the document under wall-clock, CPU and memory limits and
answers with a fixed result code. Without the parser, validation fails closed.
A positive verdict is bound to the SHA-256 of the exact bytes that were parsed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

INVALID_PDF = "INVALID_PDF"
PDF_VALIDATOR_UNAVAILABLE = "PDF_VALIDATOR_UNAVAILABLE"
PDF_VALIDATION_LIMIT = "PDF_VALIDATION_LIMIT"
CODES = frozenset({INVALID_PDF, PDF_VALIDATOR_UNAVAILABLE, PDF_VALIDATION_LIMIT})

MAX_PDF_BYTES = 256 * 1024 * 1024
# The spec puts %%EOF at the end; tolerate trailing whitespace or a short tail.
_EOF_WINDOW = 1024
_WALL_SECONDS = 30
_CPU_SECONDS = 20
_MEMORY_BYTES = 1024**3
_VERDICT_CACHE_SIZE = 64

_MESSAGES = {
    INVALID_PDF: "PDF is damaged, truncated, encrypted or has no loadable pages",
    PDF_VALIDATOR_UNAVAILABLE: "PDF validation needs PyMuPDF (install the 'pdf' extra)",
    PDF_VALIDATION_LIMIT: "PDF could not be validated within the parser's time and memory limits",
}


class PdfValidationError(ValueError):
    def __init__(self, code: str, message: str | None = None):
        message = message or _MESSAGES[code]
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PdfVerdict:
    """A positive verdict for exactly the bytes with this digest and length."""

    sha256: str
    byte_count: int
    pages: int


# Positive verdicts only, keyed by digest: the same bytes are never parsed twice.
_VERDICTS: OrderedDict[str, PdfVerdict] = OrderedDict()


# MuPDF diagnostics that mean the file's structure or a content stream is broken
# (as opposed to benign notes such as a substituted font or a repaired outline tree).
_STRUCTURAL_DIAGNOSTIC = re.compile(
    r"repairing PDF document|syntax error|format error|cannot load|cannot find object|object out of range|"
    r"expected '?obj|zlib|flate|premature end|unexpected end|invalid xref|broken xref|corrupt",
    re.IGNORECASE,
)


def _inspect(body: bytes) -> int:
    import pymupdf

    # MuPDF prints input-controlled diagnostics; keep them out of any output.
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    pymupdf.TOOLS.reset_mupdf_warnings()
    with pymupdf.open(stream=body, filetype="pdf") as document:
        if not document.is_pdf or document.is_repaired or document.needs_pass:
            raise PdfValidationError(INVALID_PDF)
        pages = document.page_count
        if pages < 1:
            raise PdfValidationError(INVALID_PDF)
        # Every page is loaded and its content streams are interpreted (a display
        # list runs the whole page). MuPDF silently repairs a damaged page or
        # content-stream object while doing so, so the repair state and its
        # diagnostics are checked afterwards.
        for number in range(pages):
            document.load_page(number).get_displaylist()
        if document.is_repaired or _STRUCTURAL_DIAGNOSTIC.search(pymupdf.TOOLS.mupdf_warnings() or ""):
            raise PdfValidationError(INVALID_PDF)
        return pages


def _worker() -> None:
    try:
        import resource

        # Darwin's dyld shared-cache mappings exceed the Linux virtual-address cap.
        memory = resource.RLIMIT_DATA if sys.platform == "darwin" else resource.RLIMIT_AS
        for name, limit in ((memory, _MEMORY_BYTES), (resource.RLIMIT_CPU, _CPU_SECONDS), (resource.RLIMIT_CORE, 0)):
            _, hard = resource.getrlimit(name)
            value = min(hard, limit) if hard != resource.RLIM_INFINITY else limit
            resource.setrlimit(name, (value, value))
        try:
            import pymupdf
        except ImportError:
            raise PdfValidationError(PDF_VALIDATOR_UNAVAILABLE) from None
        if sys.argv[1:] == ["--check-parser"]:
            with pymupdf.open() as probe:
                probe.new_page()
                body = probe.tobytes()
        else:
            body = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
        result = {"pages": _inspect(body)}
    except PdfValidationError as exc:
        result = {"error": exc.code}
    except MemoryError:
        result = {"error": PDF_VALIDATION_LIMIT}
    except Exception:
        result = {"error": INVALID_PDF}
    sys.stdout.buffer.write(json.dumps(result).encode())


def _worker_argv(check_parser: bool) -> list[str]:
    argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
    return argv + ["--check-parser"] if check_parser else argv


def _run_worker(body: bytes, *, check_parser: bool = False) -> int:
    if os.name != "posix":
        raise PdfValidationError(PDF_VALIDATOR_UNAVAILABLE)
    try:
        process = subprocess.run(
            _worker_argv(check_parser),
            input=body,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            cwd="/",
            timeout=_WALL_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:  # the worker has been killed when this is raised
        raise PdfValidationError(PDF_VALIDATION_LIMIT) from None
    except OSError:
        raise PdfValidationError(PDF_VALIDATOR_UNAVAILABLE) from None
    if process.returncode < 0:  # killed by a signal: CPU limit or a native crash
        raise PdfValidationError(PDF_VALIDATION_LIMIT)
    try:
        result = json.loads(process.stdout[:4096])
    except ValueError:
        raise PdfValidationError(INVALID_PDF) from None
    if process.returncode != 0 or not isinstance(result, dict):
        raise PdfValidationError(INVALID_PDF)
    if "error" in result:
        code = result["error"]
        raise PdfValidationError(code if code in CODES else INVALID_PDF)
    pages = result.get("pages")
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
        raise PdfValidationError(INVALID_PDF)
    return pages


def pdf_validator_available() -> bool:
    """True only when the bounded worker can actually load PyMuPDF and parse a document."""
    try:
        return _run_worker(b"", check_parser=True) >= 1
    except PdfValidationError:
        return False


def verify_pdf(body: bytes) -> PdfVerdict:
    """Return the verdict for a structurally valid PDF, else raise ``PdfValidationError``."""
    if not isinstance(body, bytes) or not body.startswith(b"%PDF-") or len(body) > MAX_PDF_BYTES:
        raise PdfValidationError(INVALID_PDF)
    if b"%%EOF" not in body[-_EOF_WINDOW:]:
        raise PdfValidationError(INVALID_PDF, "PDF has no end-of-file marker (truncated)")
    digest = hashlib.sha256(body).hexdigest()
    cached = _VERDICTS.get(digest)
    if cached is not None and cached.byte_count == len(body):
        _VERDICTS.move_to_end(digest)
        return cached
    verdict = PdfVerdict(digest, len(body), _run_worker(body))
    _VERDICTS[digest] = verdict
    while len(_VERDICTS) > _VERDICT_CACHE_SIZE:
        _VERDICTS.popitem(last=False)
    return verdict


def validate_pdf_bytes(body: bytes) -> int:
    """Return the page count of a structurally valid PDF, else raise ``PdfValidationError``."""
    return verify_pdf(body).pages


if __name__ == "__main__":
    _worker()
