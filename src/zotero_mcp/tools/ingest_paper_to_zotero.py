from __future__ import annotations

from pathlib import Path

from fastmcp import Context

from zotero_mcp._app import mcp
from zotero_mcp.acquisition.ingest import ingest_paper
from zotero_mcp.acquisition.types import PipelineError, ProvenanceMetadata
from zotero_mcp.tools._helpers import _get_write_client

# Descriptive fields a caller may set directly.
_CALLER_DESCRIPTIVE_FIELDS = frozenset({"artifact_type", "extraction_backend", "has_fulltext", "quality_signal"})
# Authority claims only a trusted acquisition may establish; from a caller they
# are recorded as labeled, unverified assertions.
_CALLER_ASSERTED_FIELDS = frozenset(
    {"access_source", "resolver_name", "proxy_provider", "fallback_reason", "license", "bridge_session"}
)
# sha256 and byte_count are always computed from the attached file, never taken from a caller.


def _parse_caller_provenance(text: str | None) -> tuple[ProvenanceMetadata, dict[str, str]]:
    prov = ProvenanceMetadata()
    assertions: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if ":" not in line or line.startswith("["):
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if not val:
            continue
        if key in _CALLER_DESCRIPTIVE_FIELDS:
            if key == "has_fulltext":
                if val.lower() in ("true", "false"):
                    prov.has_fulltext = val.lower() == "true"
            else:
                setattr(prov, key, val)
        elif key in _CALLER_ASSERTED_FIELDS:
            assertions[key] = val
    return prov, assertions


@mcp.tool()
def ingest_paper_to_zotero(
    title: str,
    file_path: str | None = None,
    doi: str | None = None,
    arxiv_id: str | None = None,
    authors: str | None = None,
    journal: str | None = None,
    year: str | None = None,
    abstract: str | None = None,
    provenance: str | None = None,
    ctx: Context = None,
) -> str:
    """Ingest a paper into Zotero library with optional file attachment.

    Returns item key and status. Handles duplicates gracefully.
    """
    try:
        read_zot, write_zot = _get_write_client(ctx)
    except ValueError as e:
        return f"Error: Cannot write to Zotero — {e}. Set ZOTERO_API_KEY to enable write operations."
    except Exception as e:
        return f"Error connecting to Zotero: {e}"

    prov, assertions = _parse_caller_provenance(provenance)

    result = ingest_paper(
        write_zot=write_zot,
        read_zot=read_zot,
        title=title,
        doi=doi,
        arxiv_id=arxiv_id,
        authors=authors,
        journal=journal,
        year=year,
        abstract=abstract,
        file_path=Path(file_path) if file_path else None,
        provenance=prov,
        caller_assertions=assertions,
    )

    if isinstance(result, PipelineError):
        return f"Ingest failed: [{result.code}] {result.message}"

    if result.provenance.access_source == "duplicate_detected":
        lines = [f"Duplicate detected — existing item key: {result.item_key}"]
    else:
        lines = [f"Ingested: item key = {result.item_key}"]
    if result.attachment_error:
        error = result.attachment_error
        lines.append(f"Ingest partial: [{error.code}] {error.message}")
        if result.attachment_key:
            lines.append(f"Attachment record key: {result.attachment_key}")
        if not (doi or arxiv_id):
            lines.append("A new title-only ingest creates another item. Use the existing item key.")
    elif result.attachment_status == "stored":
        lines.append(f"Attachment key: {result.attachment_key}")
    elif result.provenance.access_source != "duplicate_detected":
        lines.append("No attachment requested")
    return "\n".join(lines)
