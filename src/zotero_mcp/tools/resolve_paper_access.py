from __future__ import annotations
import asyncio
from zotero_mcp._app import mcp
from fastmcp import Context


@mcp.tool()
async def resolve_paper_access(identifier: str, ctx: Context) -> str:
    """Resolve a paper identifier (DOI, arXiv ID, URL) to open-access PDF locations.

    Returns a formatted string with all resolved access locations and metadata.
    """
    from zotero_mcp.acquisition.resolver import resolve_access
    from zotero_mcp.acquisition.config import load_acquisition_config
    from zotero_mcp.acquisition.url_redaction import redact_url

    config = load_acquisition_config()
    result = await resolve_access(identifier, config)

    shown_identifier = (
        redact_url(result.identifier_value) if result.identifier_type == "url" else result.identifier_value
    )
    lines = [f"Identifier: {result.identifier_type}:{shown_identifier}"]

    if result.metadata.get("error"):
        return f"Error: {result.metadata['error']}"

    if result.metadata.get("title"):
        lines.append(f"Title: {result.metadata['title']}")

    lines.append(f"Locations found: {len(result.locations)}")

    best = result.best_location
    if best:
        # Signed or credentialed URLs are shown without userinfo, fragment or query values.
        lines.append(f"Best URL: {redact_url(best.url)}")
        lines.append(f"Access method: {best.access_method}")
        if best.license:
            lines.append(f"License: {best.license}")
    else:
        lines.append("No open-access location found.")

    lines.append("")
    lines.append("[Paper Ingest Provenance - resolve step]")
    if best:
        # Identity is derived only from the actually selected location; it is
        # never inferred from the identifier type.
        lines.append(f"access_source: {best.access_method or 'unknown'}")
        lines.append(f"resolver_name: {getattr(best, 'resolver_name', None) or 'unknown'}")
        lines.append(f"license: {best.license or 'unknown'}")
    else:
        lines.append("access_source: none")
        lines.append("resolver_name: none")

    return "\n".join(lines)
