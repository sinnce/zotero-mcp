"""Structural PDF validation for acquired artifacts.

A ``%PDF`` prefix or a matching hash only proves which bytes arrived, not that
they are a usable document: a truncated or partial transfer keeps the prefix
and hashes consistently. Every acquired PDF must parse with PyMuPDF (the ``pdf``
extra) without repair, must not need a password, must have at least one page,
and must end with an end-of-file marker. Without the parser, validation fails
closed.
"""

from __future__ import annotations

INVALID_PDF = "INVALID_PDF"
PDF_VALIDATOR_UNAVAILABLE = "PDF_VALIDATOR_UNAVAILABLE"

# The spec puts %%EOF at the end; tolerate trailing whitespace or a short tail.
_EOF_WINDOW = 1024


class PdfValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _parser():
    try:
        import pymupdf
    except ImportError:
        raise PdfValidationError(
            PDF_VALIDATOR_UNAVAILABLE, "PDF validation needs PyMuPDF (install the 'pdf' extra)"
        ) from None
    # MuPDF prints input-controlled diagnostics; keep them out of server output.
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    return pymupdf


def validate_pdf_bytes(body: bytes) -> int:
    """Return the page count of a structurally valid PDF, else raise ``PdfValidationError``."""
    pymupdf = _parser()
    if not isinstance(body, bytes) or not body.startswith(b"%PDF-"):
        raise PdfValidationError(INVALID_PDF, "Content is not a PDF")
    if b"%%EOF" not in body[-_EOF_WINDOW:]:
        raise PdfValidationError(INVALID_PDF, "PDF has no end-of-file marker (truncated)")
    try:
        with pymupdf.open(stream=body, filetype="pdf") as document:
            if not document.is_pdf or document.is_repaired or document.needs_pass:
                raise PdfValidationError(INVALID_PDF, "PDF is damaged, truncated or encrypted")
            pages = document.page_count
            if pages < 1:
                raise PdfValidationError(INVALID_PDF, "PDF has no pages")
            # Loading the first and last page forces their objects to parse.
            document.load_page(0)
            document.load_page(pages - 1)
            return pages
    except PdfValidationError:
        raise
    except Exception:
        raise PdfValidationError(INVALID_PDF, "PDF could not be parsed") from None
