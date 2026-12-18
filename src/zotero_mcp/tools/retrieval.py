"""Retrieval tool functions — read-only access to Zotero items, collections, tags, libraries, and feeds."""

import hashlib
import json
import logging as _logging
import os
import re
import stat
import tempfile
import time as _time
from contextlib import suppress
from importlib import import_module
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from fastmcp import Context

from zotero_mcp import client as _client
from zotero_mcp import utils as _utils
from zotero_mcp._app import mcp
from zotero_mcp.config_paths import get_config_path
from zotero_mcp.tools import _helpers


@mcp.tool(
    name="zotero_get_item_metadata",
    description="Get detailed metadata for a specific Zotero item by its key. If the metadata and abstract don't contain the specific information you need, use zotero_get_item_fulltext to read the full paper — but note that fulltext retrieval is resource-intensive and should not be used for searching; use zotero_search_items or zotero_semantic_search instead.",
)
def get_item_metadata(
    item_key: str, include_abstract: bool = True, format: Literal["markdown", "bibtex"] = "markdown", *, ctx: Context
) -> str:
    """
    Get detailed metadata for a Zotero item.

    Args:
        item_key: Zotero item key/ID
        include_abstract: Whether to include the abstract in the output (markdown format only)
        format: Output format - 'markdown' for detailed metadata or 'bibtex' for BibTeX citation
        ctx: MCP context

    Returns:
        Formatted item metadata (markdown or BibTeX)
    """
    _ret_logger = _logging.getLogger("zotero_mcp.retrieval")
    try:
        ctx.info(f"Fetching metadata for item {item_key} in {format} format")
        zot = _client.get_zotero_client()

        t0 = _time.monotonic()
        item = zot.item(item_key)
        _ret_logger.debug(f"[METADATA] zot.item({item_key}): {_time.monotonic() - t0:.2f}s")
        if not item:
            return f"No item found with key: {item_key}"

        if format == "bibtex":
            return _client.generate_bibtex(item)
        else:
            return _client.format_item_metadata(item, include_abstract)

    except Exception as e:
        ctx.error(f"Error fetching item metadata: {str(e)}")
        return f"Error fetching item metadata: {str(e)}"


@mcp.tool(
    name="zotero_get_item_fulltext",
    description="Get the full text content of a Zotero item by its key. WARNING: Returns the entire paper text (often 10K+ tokens). Only use when you need to read the actual paper content, not just metadata. Do NOT use this for searching — use zotero_search_items or zotero_semantic_search instead. Avoid calling this on multiple papers in one conversation unless the user specifically asks to read them.",
)
def get_item_fulltext(item_key: str, *, ctx: Context) -> str:
    """
    Get the full text content of a Zotero item.

    Args:
        item_key: Zotero item key/ID
        ctx: MCP context

    Returns:
        Markdown-formatted item full text
    """
    try:
        ctx.info(f"Fetching full text for item {item_key}")
        zot = _client.get_zotero_client()

        # First get the item metadata
        item = zot.item(item_key)
        if not item:
            return f"No item found with key: {item_key}"

        # Get item metadata in markdown format
        metadata = _client.format_item_metadata(item, include_abstract=True)

        # In local mode, prefer direct local DB/storage extraction first.
        # This avoids pyzotero dump() failures on linked file:// attachments
        # when using remote clients over SSE/HTTP.
        local_extract_error_msg = None
        try:
            from zotero_mcp.local_db import LocalZoteroReader

            if _utils.is_local_mode():
                config_path = get_config_path()
                zotero_db_path = None
                pdf_max_pages = None
                fulltext_display_max = None

                if config_path.exists():
                    try:
                        with open(config_path, encoding="utf-8") as _f:
                            _cfg = json.load(_f)
                            semantic_cfg = _cfg.get("semantic_search", {})
                            zotero_db_path = semantic_cfg.get("zotero_db_path")
                            extraction_cfg = semantic_cfg.get("extraction", {})
                            pdf_max_pages = extraction_cfg.get("pdf_max_pages")
                            # Separate display limit for when Claude reads papers
                            # (reduces token usage vs. indexing which can be higher)
                            fulltext_display_max = extraction_cfg.get("fulltext_display_max_pages")
                    except Exception:
                        pass

                # Use display limit if configured, otherwise fall back to
                # pdf_max_pages, with a default cap of 10 pages.
                DEFAULT_FULLTEXT_DISPLAY_MAX = 10
                if fulltext_display_max is not None:
                    pdf_max_pages = fulltext_display_max
                elif pdf_max_pages is None:
                    pdf_max_pages = DEFAULT_FULLTEXT_DISPLAY_MAX

                with LocalZoteroReader(db_path=zotero_db_path, pdf_max_pages=pdf_max_pages) as reader:
                    local_item = reader.get_item_by_key(item_key)
                    if local_item:
                        extracted = reader.extract_fulltext_for_item(local_item.item_id)
                        if extracted and extracted[0]:
                            # Skip timeout sentinel — don't show "__EXTRACTION_TIMEOUT__" as content
                            if isinstance(extracted, tuple) and len(extracted) >= 2 and extracted[1] == "timeout":
                                ctx.info("PDF extraction timed out — skipping local fulltext")
                            else:
                                source = extracted[1] if len(extracted) > 1 else "file"
                                ctx.info(f"Retrieved full text from local storage ({source})")
                                return _helpers._prepend_size_warning(
                                    f"{metadata}\n\n---\n\n## Full Text\n\n{extracted[0]}",
                                    "Consider using zotero_semantic_search to find specific content instead of reading full papers.",
                                )
        except Exception as local_extract_error:
            local_extract_error_msg = str(local_extract_error)
            ctx.info(f"Local extraction fallback not available: {str(local_extract_error)}")

        # Try to get attachment details
        attachment = _client.get_attachment_details(zot, item)
        if not attachment:
            return f"{metadata}\n\n---\n\nNo suitable attachment found for this item."

        ctx.info(f"Found attachment: {attachment.key} ({attachment.content_type})")

        # Try fetching full text from Zotero's full text index first
        try:
            full_text_data = zot.fulltext_item(attachment.key)
            if full_text_data and "content" in full_text_data and full_text_data["content"]:
                ctx.info("Successfully retrieved full text from Zotero's index")
                return _helpers._prepend_size_warning(
                    f"{metadata}\n\n---\n\n## Full Text\n\n{full_text_data['content']}",
                    "Consider using zotero_semantic_search to find specific content instead of reading full papers.",
                )
        except Exception as fulltext_error:
            ctx.info(f"Couldn't retrieve indexed full text: {str(fulltext_error)}")

        # If we couldn't get indexed full text, try to download and convert the file
        try:
            ctx.info(f"Attempting to download and convert attachment {attachment.key}")

            # Download the file to a temporary location

            with tempfile.TemporaryDirectory() as tmpdir:
                file_path = os.path.join(tmpdir, attachment.filename or f"{attachment.key}.pdf")
                zot.dump(attachment.key, filename=os.path.basename(file_path), path=tmpdir)

                if os.path.exists(file_path):
                    ctx.info(f"Downloaded file to {file_path}, converting to markdown")
                    converted_text = _client.convert_to_markdown(file_path)
                    return _helpers._prepend_size_warning(
                        f"{metadata}\n\n---\n\n## Full Text\n\n{converted_text}",
                        "Consider using zotero_semantic_search to find specific content instead of reading full papers.",
                    )
                else:
                    return f"{metadata}\n\n---\n\nFile download failed."
        except Exception as download_error:
            ctx.error(f"Error downloading/converting file: {str(download_error)}")
            if local_extract_error_msg:
                return (
                    f"{metadata}\n\n---\n\nError accessing attachment: {str(download_error)}\n\n"
                    f"Local extraction fallback error: {local_extract_error_msg}"
                )
            return f"{metadata}\n\n---\n\nError accessing attachment: {str(download_error)}"

    except Exception as e:
        ctx.error(f"Error fetching item full text: {str(e)}")
        return f"Error fetching item full text: {str(e)}"


@mcp.tool(name="zotero_get_collections", description="List all collections in your Zotero library.")
def get_collections(limit: int | str | None = None, *, ctx: Context) -> str:
    """
    List all collections in your Zotero library.

    Args:
        limit: Maximum number of collections to return
        ctx: MCP context

    Returns:
        Markdown-formatted list of collections
    """
    try:
        ctx.info("Fetching collections")
        zot = _client.get_zotero_client()

        limit = _helpers._normalize_limit(limit, default=100, max_val=5000)

        collections = _helpers._paginate(zot.collections, max_items=limit)

        # Always return the header, even if empty
        output = ["# Zotero Collections", ""]

        if not collections:
            output.append("No collections found in your Zotero library.")
            return "\n".join(output)

        # Create a mapping of collection IDs to their data
        collection_map = {c["key"]: c for c in collections}

        # Create a mapping of parent to child collections
        # Only add entries for collections that actually exist
        hierarchy = {}
        for coll in collections:
            parent_key = coll["data"].get("parentCollection")
            # Handle various representations of "no parent"
            if parent_key in ["", None] or not parent_key:
                parent_key = None  # Normalize to None

            if parent_key not in hierarchy:
                hierarchy[parent_key] = []
            hierarchy[parent_key].append(coll["key"])

        # Function to recursively format collections
        def format_collection(key, level=0):
            if key not in collection_map:
                return []

            coll = collection_map[key]
            name = coll["data"].get("name", "Unnamed Collection")

            # Create indentation for hierarchy
            indent = "  " * level
            lines = [f"{indent}- **{name}** (Key: {key})"]

            # Add children if they exist
            child_keys = hierarchy.get(key, [])
            for child_key in sorted(child_keys):  # Sort for consistent output
                lines.extend(format_collection(child_key, level + 1))

            return lines

        # Start with top-level collections (those with None as parent)
        top_level_keys = hierarchy.get(None, [])

        if not top_level_keys:
            # If no clear hierarchy, just list all collections
            output.append("Collections (flat list):")
            for coll in sorted(collections, key=lambda x: x["data"].get("name", "")):
                name = coll["data"].get("name", "Unnamed Collection")
                key = coll["key"]
                output.append(f"- **{name}** (Key: {key})")
        else:
            # Display hierarchical structure
            for key in sorted(top_level_keys):
                output.extend(format_collection(key))

        return "\n".join(output)

    except Exception as e:
        ctx.error(f"Error fetching collections: {str(e)}")
        error_msg = f"Error fetching collections: {str(e)}"
        return f"# Zotero Collections\n\n{error_msg}"


def _build_attachment_extra(info):
    """Build extra_fields dict from attachment_info for format_item_result."""
    if not info:
        return None
    parts = []
    if info.get("has_pdf"):
        parts.append("PDF")
    att_count = info.get("attachment_count", 0)
    if att_count:
        parts.append(f"{att_count} attachment{'s' if att_count != 1 else ''}")
    if info.get("has_notes"):
        parts.append("has notes")
    return {"Attachments": ", ".join(parts)} if parts else None


@mcp.tool(
    name="zotero_get_collection_items",
    description="Get all items in a specific Zotero collection. Supports detail='keys_only' (minimal), 'summary' (default, no abstracts), or 'full' (with abstracts). Includes PDF/notes indicators. TIP: To find papers on a specific topic, use zotero_semantic_search instead — it's faster and returns only relevant results.",
)
def get_collection_items(
    collection_key: str,
    detail: Literal["keys_only", "summary", "full"] = "summary",
    limit: int | str | None = 50,
    *,
    ctx: Context,
) -> str:
    """
    Get all items in a specific Zotero collection.

    Args:
        collection_key: The collection key/ID
        limit: Maximum number of items to return
        ctx: MCP context

    Returns:
        Markdown-formatted list of items in the collection
    """
    try:
        ctx.info(f"Fetching items for collection {collection_key}")
        zot = _client.get_zotero_client()

        # First get the collection details
        try:
            collection = zot.collection(collection_key)
            collection_name = collection["data"].get("name", "Unnamed Collection")
        except Exception:
            collection_name = f"Collection {collection_key}"

        limit = _helpers._normalize_limit(limit, default=50)

        # Fetch all items (includes children mixed in with parents)
        all_items = _helpers._paginate(zot.collection_items, collection_key)
        if not all_items:
            return f"No items found in collection: {collection_name} (Key: {collection_key})"

        # Build attachment/note summary from already-fetched children (zero extra API calls)
        attachment_info = {}
        for item in all_items:
            data = item.get("data", {})
            item_type = data.get("itemType", "")
            parent_key = data.get("parentItem", "")
            if not parent_key:
                continue
            if parent_key not in attachment_info:
                attachment_info[parent_key] = {"has_pdf": False, "attachment_count": 0, "has_notes": False}
            if item_type == "attachment":
                attachment_info[parent_key]["attachment_count"] += 1
                if data.get("contentType", "") == "application/pdf":
                    attachment_info[parent_key]["has_pdf"] = True
            elif item_type == "note":
                attachment_info[parent_key]["has_notes"] = True

        # Filter to parent items only (exclude attachments, notes, annotations)
        child_types = {"attachment", "note", "annotation"}
        parent_items = [item for item in all_items if item.get("data", {}).get("itemType", "") not in child_types]

        if not parent_items:
            return f"No items found in collection: {collection_name} (Key: {collection_key})"

        # Apply display limit after filtering
        if limit and len(parent_items) > limit:
            display_items = parent_items[:limit]
            truncated = True
        else:
            display_items = parent_items
            truncated = False

        # Format items as markdown based on detail level
        output = [f"# Items in Collection: {collection_name} ({len(parent_items)} items)", ""]

        for i, item in enumerate(display_items, 1):
            key = item.get("key", "")
            info = attachment_info.get(key, {})

            if detail == "keys_only":
                data = item.get("data", {})
                title = data.get("title", "Untitled")
                date = data.get("date", "")
                flags = []
                if info.get("has_pdf"):
                    flags.append("PDF")
                if info.get("has_notes"):
                    flags.append("Notes")
                flag_str = f" [{', '.join(flags)}]" if flags else ""
                output.append(f"- `{key}` | {title} ({date}){flag_str}")

            elif detail == "full":
                extra = _build_attachment_extra(info)
                output.extend(
                    _utils.format_item_result(item, index=i, abstract_len=None, include_tags=True, extra_fields=extra)
                )

            else:  # "summary" (default)
                extra = _build_attachment_extra(info)
                output.extend(
                    _utils.format_item_result(item, index=i, abstract_len=0, include_tags=True, extra_fields=extra)
                )

        if truncated:
            output.append(
                f"\n*Showing {limit} of {len(parent_items)} items. Increase the limit parameter to see more.*"
            )

        result = "\n".join(output)
        if detail == "full":
            result = _helpers._prepend_size_warning(result, 'Use detail="summary" for a lighter response.')
        return result

    except Exception as e:
        ctx.error(f"Error fetching collection items: {str(e)}")
        return f"Error fetching collection items: {str(e)}"


@mcp.tool(
    name="zotero_get_item_children", description="Get all child items (attachments, notes) for a specific Zotero item."
)
def get_item_children(item_key: str, *, ctx: Context) -> str:
    """
    Get all child items (attachments, notes) for a specific Zotero item.

    Args:
        item_key: Zotero item key/ID
        ctx: MCP context

    Returns:
        Markdown-formatted list of child items
    """
    try:
        ctx.info(f"Fetching children for item {item_key}")
        zot = _client.get_zotero_client()

        # First get the parent item details
        try:
            parent = zot.item(item_key)
            parent_title = parent["data"].get("title", "Untitled Item")
        except Exception:
            parent_title = f"Item {item_key}"

        # Then get the children
        children = zot.children(item_key)
        if not children:
            return f"No child items found for: {parent_title} (Key: {item_key})"

        # Format children as markdown
        output = [f"# Child Items for: {parent_title}", ""]

        # Group children by type
        attachments = []
        notes = []
        others = []

        for child in children:
            data = child.get("data", {})
            item_type = data.get("itemType", "unknown")

            if item_type == "attachment":
                attachments.append(child)
            elif item_type == "note":
                notes.append(child)
            else:
                others.append(child)

        # Format attachments
        if attachments:
            output.append("## Attachments")
            for i, att in enumerate(attachments, 1):
                data = att.get("data", {})
                title = data.get("title", "Untitled")
                key = att.get("key", "")
                content_type = data.get("contentType", "Unknown")
                filename = data.get("filename", "")

                output.append(f"{i}. **{title}**")
                output.append(f"   - Key: {key}")
                output.append(f"   - Type: {content_type}")
                if filename:
                    output.append(f"   - Filename: {filename}")
                output.append("")

        # Format notes
        if notes:
            output.append("## Notes")
            for i, note in enumerate(notes, 1):
                data = note.get("data", {})
                title = data.get("title", "Untitled Note")
                key = note.get("key", "")
                note_text = data.get("note", "")

                # Clean up HTML in notes
                note_text = note_text.replace("<p>", "").replace("</p>", "\n\n")
                note_text = note_text.replace("<br/>", "\n").replace("<br>", "\n")

                # Limit note length for display
                if len(note_text) > 500:
                    note_text = note_text[:500] + "...\n\n(Note truncated)"

                output.append(f"{i}. **{title}**")
                output.append(f"   - Key: {key}")
                output.append(f"   - Content:\n```\n{note_text}\n```")
                output.append("")

        # Format other item types
        if others:
            output.append("## Other Items")
            for i, other in enumerate(others, 1):
                data = other.get("data", {})
                title = data.get("title", "Untitled")
                key = other.get("key", "")
                item_type = data.get("itemType", "unknown")

                output.append(f"{i}. **{title}**")
                output.append(f"   - Key: {key}")
                output.append(f"   - Type: {item_type}")
                output.append("")

        return "\n".join(output)

    except Exception as e:
        ctx.error(f"Error fetching item children: {str(e)}")
        return f"Error fetching item children: {str(e)}"


@mcp.tool(
    name="zotero_get_items_children",
    description="Get child items (attachments, notes) for MULTIPLE Zotero items in one call. Much more efficient than calling get_item_children repeatedly.",
)
def get_items_children(item_keys: list[str] | str, *, ctx: Context) -> str:
    """
    Get child items for multiple Zotero items in a single call.

    Args:
        item_keys: List of item keys (or JSON string, or comma-separated string)
        ctx: MCP context
    """
    try:
        zot = _client.get_zotero_client()
        keys = _helpers._normalize_str_list_input(item_keys, "item_keys")

        if not keys:
            return "Error: No item keys provided."

        # Batch-resolve parent titles (50 per API call)
        parent_titles = {}
        for batch_start in range(0, len(keys), 50):
            batch = keys[batch_start : batch_start + 50]
            try:
                items = zot.items(itemKey=",".join(batch))
                for item in items:
                    k = item.get("key", "")
                    parent_titles[k] = item.get("data", {}).get("title", "Untitled")
            except Exception as e:
                ctx.warn(f"Batch parent lookup failed: {e}")
                for k in batch:
                    parent_titles.setdefault(k, f"(key: {k})")

        output = [f"# Children for {len(keys)} items", ""]

        for key in keys:
            title = parent_titles.get(key, f"(key: {key})")
            output.append(f"## {title} (`{key}`)")

            try:
                children = zot.children(key)
            except Exception as e:
                output.append(f"  Error fetching children: {e}")
                output.append("")
                continue

            if not children:
                output.append("  No child items.")
                output.append("")
                continue

            for child in children:
                data = child.get("data", {})
                child_type = data.get("itemType", "unknown")
                child_key = child.get("key", "")

                if child_type == "attachment":
                    ct = data.get("contentType", "")
                    fn = data.get("filename", "")
                    link = data.get("linkMode", "")
                    output.append(f"  - [{child_key}] Attachment: {fn or '(no filename)'} ({ct}) [{link}]")

                elif child_type == "note":
                    note_text = _utils.clean_html(data.get("note", ""))[:150]
                    output.append(f"  - [{child_key}] Note: {note_text}...")

                elif child_type == "annotation":
                    ann_text = data.get("annotationText", "")[:100]
                    ann_type = data.get("annotationType", "")
                    output.append(f"  - [{child_key}] {ann_type}: {ann_text}...")

                else:
                    output.append(f"  - [{child_key}] {child_type}: {data.get('title', '')}")

            output.append("")

        return "\n".join(output)

    except ValueError as e:
        return f"Input error: {e}"
    except Exception as e:
        ctx.error(f"Error fetching items children: {str(e)}")
        return f"Error fetching items children: {str(e)}"


@mcp.tool(name="zotero_get_tags", description="Get all tags used in your Zotero library.")
def get_tags(limit: int | str | None = None, *, ctx: Context) -> str:
    """
    Get all tags used in your Zotero library.

    Args:
        limit: Maximum number of tags to return
        ctx: MCP context

    Returns:
        Markdown-formatted list of tags
    """
    try:
        ctx.info("Fetching tags")
        zot = _client.get_zotero_client()

        limit = _helpers._normalize_limit(limit, default=500, max_val=5000)

        # Use _paginate instead of zot.everything() to avoid RLock pickling
        tags = _helpers._paginate(zot.tags)
        if not tags:
            return "No tags found in your Zotero library."

        # Format tags as markdown
        total_count = len(tags)
        output = [f"# Zotero Tags ({total_count} total)", ""]

        # Sort tags alphabetically
        sorted_tags = sorted(tags)

        # Apply display limit
        truncated = False
        if limit and len(sorted_tags) > limit:
            sorted_tags = sorted_tags[:limit]
            truncated = True

        # Group tags alphabetically
        current_letter = None
        for tag in sorted_tags:
            first_letter = tag[0].upper() if tag else "#"

            if first_letter != current_letter:
                current_letter = first_letter
                output.append(f"## {current_letter}")

            output.append(f"- `{tag}`")

        if truncated:
            output.append(f"\n*Showing {limit} of {total_count} tags. Increase the limit parameter to see more.*")

        return "\n".join(output)

    except Exception as e:
        ctx.error(f"Error fetching tags: {str(e)}")
        return f"Error fetching tags: {str(e)}"


@mcp.tool(
    name="zotero_list_libraries",
    description="List all accessible Zotero libraries (user library, group libraries, and RSS feeds). Use this to discover available libraries before switching with zotero_switch_library.",
)
def list_libraries(*, ctx: Context) -> str:
    """
    List all accessible Zotero libraries.

    In local mode, reads directly from the SQLite database.
    In web mode, queries groups via the Zotero API.

    Returns:
        Markdown-formatted list of libraries with item counts.
    """
    try:
        ctx.info("Listing accessible libraries")
        local = os.getenv("ZOTERO_LOCAL", "").lower() in ["true", "yes", "1"]
        override = _client.get_active_library()

        output = ["# Zotero Libraries", ""]

        # Show active library context
        if override:
            output.append(f"> **Active library:** ID={override['library_id']}, type={override['library_type']}")
            output.append("")

        if local:
            from zotero_mcp.local_db import LocalZoteroReader

            reader = LocalZoteroReader()
            try:
                libraries = reader.get_libraries()

                # User library
                user_libs = [library for library in libraries if library["type"] == "user"]
                if user_libs:
                    output.append("## User Library")
                    for lib in user_libs:
                        output.append(f"- **My Library** — {lib['itemCount']} items (libraryID={lib['libraryID']})")
                    output.append("")

                # Group libraries
                group_libs = [library for library in libraries if library["type"] == "group"]
                if group_libs:
                    output.append("## Group Libraries")
                    for lib in group_libs:
                        desc = f" — {lib['groupDescription']}" if lib.get("groupDescription") else ""
                        output.append(
                            f"- **{lib['groupName']}** — {lib['itemCount']} items (groupID={lib['groupID']}){desc}"
                        )
                    output.append("")

                # Feeds
                feed_libs = [library for library in libraries if library["type"] == "feed"]
                if feed_libs:
                    output.append("## RSS Feeds")
                    for lib in feed_libs:
                        output.append(
                            f"- **{lib['feedName']}** — {lib['itemCount']} items (libraryID={lib['libraryID']})"
                        )
                    output.append("")
            finally:
                reader.close()
        else:
            # Web mode: query groups via pyzotero
            zot = _client.get_zotero_client()
            output.append("## User Library")
            output.append(f"- **My Library** (libraryID={os.getenv('ZOTERO_LIBRARY_ID', '?')})")
            output.append("")

            try:
                groups = zot.groups()
                if groups:
                    output.append("## Group Libraries")
                    for group in groups:
                        gdata = group.get("data", {})
                        output.append(f"- **{gdata.get('name', 'Unknown')}** (groupID={group.get('id', '?')})")
                    output.append("")
            except Exception:
                output.append("*Could not retrieve group libraries.*\n")

            output.append("*Note: RSS feeds are only accessible in local mode.*")

        output.append("")
        output.append("Use `zotero_switch_library` to switch to a different library.")

        return "\n".join(output)

    except Exception as e:
        ctx.error(f"Error listing libraries: {str(e)}")
        return f"Error listing libraries: {str(e)}"


@mcp.tool(
    name="zotero_switch_library",
    description="Switch the active Zotero library context. All subsequent tool calls will operate on the selected library. Use zotero_list_libraries first to see available options. Pass library_type='default' to reset to the original environment variable configuration.",
)
def switch_library(
    library_id: str,
    library_type: str = "group",
    *,
    ctx: Context,
) -> str:
    """
    Switch the active library for all subsequent MCP tool calls.

    Args:
        library_id: The library/group ID to switch to.
            For user library: "0" (local mode) or your user ID (web mode).
            For group libraries: the groupID (e.g. "6069773").
        library_type: "user", "group", or "default" to reset to env var defaults.
        ctx: MCP context

    Returns:
        Confirmation message with active library details.
    """
    try:
        # TODO(human): Implement validate_library_switch() below
        if library_type == "default":
            _client.clear_active_library()
            ctx.info("Reset to default library configuration")
            return (
                "Switched back to default library configuration "
                f"(ZOTERO_LIBRARY_ID={os.getenv('ZOTERO_LIBRARY_ID', '0')}, "
                f"ZOTERO_LIBRARY_TYPE={os.getenv('ZOTERO_LIBRARY_TYPE', 'user')})"
            )

        error = validate_library_switch(library_id, library_type)
        if error:
            return error

        _client.set_active_library(library_id, library_type)
        ctx.info(f"Switched to library {library_id} (type={library_type})")

        # Verify the switch works by making a test call
        try:
            zot = _client.get_zotero_client()
            zot.add_parameters(limit=1)
            zot.items()
            return (
                f"Successfully switched to library **{library_id}** "
                f"(type={library_type}). All tools now operate on this library."
            )
        except Exception as e:
            # Roll back on failure
            _client.clear_active_library()
            return (
                f"Error: Could not access library {library_id} (type={library_type}): {e}. Reverted to default library."
            )

    except Exception as e:
        ctx.error(f"Error switching library: {str(e)}")
        return f"Error switching library: {str(e)}"


def validate_library_switch(library_id: str, library_type: str) -> str | None:
    """Validate a library switch request before applying it.

    Returns an error message string if the switch should be rejected,
    or None if the switch is valid and should proceed.
    """
    if library_type not in ("user", "group", "feed"):
        return f"Invalid library_type '{library_type}'. Must be 'user', 'group', or 'feed'."

    # In local mode, verify the library actually exists in the database
    local = os.getenv("ZOTERO_LOCAL", "").lower() in ["true", "yes", "1"]
    if local:
        try:
            from zotero_mcp.local_db import LocalZoteroReader

            reader = LocalZoteroReader()
            try:
                libraries = reader.get_libraries()
                if library_type == "group":
                    valid_ids = {str(library["groupID"]) for library in libraries if library["type"] == "group"}
                    if library_id not in valid_ids:
                        return f"Group '{library_id}' not found. Available groups: {', '.join(sorted(valid_ids))}"
                elif library_type == "feed":
                    valid_ids = {str(library["libraryID"]) for library in libraries if library["type"] == "feed"}
                    if library_id not in valid_ids:
                        return (
                            f"Feed with libraryID '{library_id}' not found. "
                            f"Available feeds: {', '.join(sorted(valid_ids))}"
                        )
            finally:
                reader.close()
        except Exception:
            pass  # If DB unavailable, skip validation — the test call will catch it

    return None


@mcp.tool(
    name="zotero_list_feeds",
    description="List all RSS feed subscriptions in your local Zotero installation. Shows feed names, URLs, item counts, and last check times. Local mode only.",
)
def list_feeds(*, ctx: Context) -> str:
    """
    List all RSS feed subscriptions from the local Zotero database.

    Returns:
        Markdown-formatted list of RSS feeds.
    """
    try:
        local = os.getenv("ZOTERO_LOCAL", "").lower() in ["true", "yes", "1"]
        if not local:
            return "RSS feeds are only accessible in local mode (ZOTERO_LOCAL=true)."

        ctx.info("Listing RSS feeds")
        from zotero_mcp.local_db import LocalZoteroReader

        reader = LocalZoteroReader()
        try:
            feeds = reader.get_feeds()
            if not feeds:
                return "No RSS feeds found in your Zotero installation."

            output = ["# RSS Feeds", ""]
            for feed in feeds:
                last_check = feed["lastCheck"] or "never"
                error = f" (error: {feed['lastCheckError']})" if feed.get("lastCheckError") else ""
                output.append(f"### {feed['name']}")
                output.append(f"- **URL:** {feed['url']}")
                output.append(f"- **Items:** {feed['itemCount']}")
                output.append(f"- **Last checked:** {last_check}{error}")
                output.append(f"- **Library ID:** {feed['libraryID']}")
                output.append("")

            output.append("Use `zotero_get_feed_items` with a feed's library ID to view its items.")
            return "\n".join(output)
        finally:
            reader.close()

    except Exception as e:
        ctx.error(f"Error listing feeds: {str(e)}")
        return f"Error listing feeds: {str(e)}"


@mcp.tool(
    name="zotero_get_feed_items",
    description="Get items from a specific RSS feed by its library ID. Use zotero_list_feeds first to find feed library IDs. Local mode only.",
)
def get_feed_items(
    library_id: int,
    limit: int = 20,
    *,
    ctx: Context,
) -> str:
    """
    Retrieve items from a specific RSS feed.

    Args:
        library_id: The libraryID of the feed (from zotero_list_feeds).
        limit: Maximum number of items to return.
        ctx: MCP context

    Returns:
        Markdown-formatted list of feed items.
    """
    try:
        local = os.getenv("ZOTERO_LOCAL", "").lower() in ["true", "yes", "1"]
        if not local:
            return "RSS feed items are only accessible in local mode (ZOTERO_LOCAL=true)."

        ctx.info(f"Fetching items from feed (libraryID={library_id})")
        from zotero_mcp.local_db import LocalZoteroReader

        reader = LocalZoteroReader()
        try:
            # Verify this is actually a feed
            feeds = reader.get_feeds()
            feed_info = next((f for f in feeds if f["libraryID"] == library_id), None)
            if not feed_info:
                valid_ids = [str(f["libraryID"]) for f in feeds]
                return f"No feed found with libraryID={library_id}. Valid feed IDs: {', '.join(valid_ids)}"

            items = reader.get_feed_items(library_id, limit=limit)
            if not items:
                return f"No items found in feed '{feed_info['name']}'."

            output = [f"# Feed: {feed_info['name']}", f"**URL:** {feed_info['url']}", ""]

            for item in items:
                read_status = "Read" if item.get("readTime") else "Unread"
                title = item.get("title") or "Untitled"
                output.append(f"### {title}")
                output.append(f"- **Status:** {read_status}")
                if item.get("creators"):
                    output.append(f"- **Authors:** {item['creators']}")
                if item.get("url"):
                    output.append(f"- **URL:** {item['url']}")
                output.append(f"- **Added:** {item.get('dateAdded', 'unknown')}")
                if item.get("abstract"):
                    abstract = _utils.clean_html(item["abstract"])
                    if len(abstract) > 200:
                        abstract = abstract[:200] + "..."
                    output.append(f"- **Abstract:** {abstract}")
                output.append("")

            return "\n".join(output)
        finally:
            reader.close()

    except Exception as e:
        ctx.error(f"Error fetching feed items: {str(e)}")
        return f"Error fetching feed items: {str(e)}"


@mcp.tool(name="zotero_get_recent", description="Get recently added items to your Zotero library.")
def get_recent(limit: int | str = 10, *, ctx: Context) -> str:
    """
    Get recently added items to your Zotero library.

    Args:
        limit: Number of items to return
        ctx: MCP context

    Returns:
        Markdown-formatted list of recent items
    """
    try:
        ctx.info(f"Fetching {limit} recent items")
        zot = _client.get_zotero_client()

        limit = _helpers._normalize_limit(limit, default=10)

        # Get recent items
        items = zot.items(limit=limit, sort="dateAdded", direction="desc")
        if not items:
            return "No items found in your Zotero library."

        # Format items as markdown
        output = [f"# {limit} Most Recently Added Items", ""]

        for i, item in enumerate(items, 1):
            added = item.get("data", {}).get("dateAdded", "Unknown")
            output.extend(
                _utils.format_item_result(
                    item,
                    index=i,
                    abstract_len=0,
                    include_tags=False,
                    extra_fields={"Added": added},
                )
            )

        return "\n".join(output)

    except Exception as e:
        ctx.error(f"Error fetching recent items: {str(e)}")
        return f"Error fetching recent items: {str(e)}"


# ---------------------------------------------------------------------------
# Persisted PDF attachment receipt (read-only, bounded)
# ---------------------------------------------------------------------------

_RECEIPT_SCHEMA_VERSION = "zotero-attachment-receipt/1"
_RECEIPT_MAX_FILE_BYTES = 64 * 1024 * 1024
_RECEIPT_MAX_METADATA_BYTES = 1024 * 1024
_RECEIPT_CHUNK_BYTES = 64 * 1024
# Per-socket-operation timeouts, each further capped by the remaining deadline budget.
_RECEIPT_READ_TIMEOUT_S = 15.0
_RECEIPT_CONNECT_TIMEOUT_S = 10.0
_RECEIPT_DEADLINE_S = 60.0
_RECEIPT_MAX_REDIRECTS = 3
# Only Zotero-managed copies are persisted proof; linked files live outside storage.
_RECEIPT_LINK_MODES = frozenset({"imported_file", "imported_url"})
_RECEIPT_CHILD_TYPES = frozenset({"attachment", "note", "annotation"})
_ZOTERO_KEY_RE = re.compile(r"[A-Z0-9]{8}")

_RECEIPT_ERROR_CATEGORIES = {
    "invalid_input": "input",
    "not_found": "validation",
    "key_mismatch": "validation",
    "not_attachment": "validation",
    "not_pdf_content_type": "validation",
    "unsupported_link_mode": "validation",
    "missing_parent": "validation",
    "parent_mismatch": "validation",
    "parent_not_found": "validation",
    "parent_invalid": "validation",
    "attachment_deleted": "validation",
    "parent_deleted": "validation",
    "library_mismatch": "validation",
    "unexpected_file_location": "validation",
    "storage_root_unavailable": "validation",
    "file_changed": "bytes",
    "missing_bytes": "bytes",
    "empty_file": "bytes",
    "not_pdf_signature": "bytes",
    "too_large": "bounds",
    "metadata_too_large": "bounds",
    "deadline_exceeded": "bounds",
    "timeout": "bounds",
    "unsupported_transport": "transport",
    "access_denied": "transport",
    "upstream_error": "transport",
    "stream_error": "transport",
    "transport_error": "transport",
    "client_unavailable": "transport",
    "internal_error": "internal",
}


class _ReceiptError(Exception):
    """Carries only a stable error code; never exception text, paths or bodies."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _receipt_failure(attachment_key: str | None, code: str) -> dict[str, Any]:
    return {
        "schema_version": _RECEIPT_SCHEMA_VERSION,
        "status": "error",
        "attachment_key": attachment_key,
        "error": {"code": code, "category": _RECEIPT_ERROR_CATEGORIES.get(code, "internal")},
    }


def _receipt_check_deadline(deadline: float) -> None:
    if _time.monotonic() > deadline:
        raise _ReceiptError("deadline_exceeded")


def _receipt_http(obj):
    """The HTTP package behind a configured client or response (pyzotero >=1.18 uses httpx2).

    Requests, timeouts, URLs and exceptions must come from the same package as the
    client; mixing httpx objects into an httpx2 client raises TypeError.
    """
    return import_module(type(obj).__module__.split(".")[0])


def _receipt_timeout(http, deadline: float):
    """Per-operation timeouts, never longer than the remaining deadline budget."""
    remaining = deadline - _time.monotonic()
    if remaining <= 0:
        raise _ReceiptError("deadline_exceeded")
    return http.Timeout(min(_RECEIPT_READ_TIMEOUT_S, remaining), connect=min(_RECEIPT_CONNECT_TIMEOUT_S, remaining))


def _receipt_same_origin(a, b) -> bool:
    return (a.scheme, a.host, a.port) == (b.scheme, b.host, b.port)


_RECEIPT_CREDENTIAL_HEADERS = ("authorization", "proxy-authorization", "zotero-api-key", "cookie")


def _receipt_send(zot, url: str, deadline: float, *, params=None, strip_auth: bool = False):
    """Send one streamed GET through the configured client, never following redirects.

    With ``strip_auth`` (any hop after leaving the API origin) the request is built
    bare, bypassing client-level headers and cookies, and sent with ``auth=None``
    so no configured credential can be reapplied.
    """
    http = _receipt_http(zot.client)
    timeout = _receipt_timeout(http, deadline)
    try:
        if strip_auth:
            request = http.Request(
                "GET",
                url,
                headers={"Accept-Encoding": "identity"},
                extensions={"timeout": timeout.as_dict()},
            )
            for name in _RECEIPT_CREDENTIAL_HEADERS:
                if name in request.headers:
                    del request.headers[name]
            response = zot.client.send(request, stream=True, follow_redirects=False, auth=None)
        else:
            headers = dict(zot.default_headers())
            headers["Accept-Encoding"] = "identity"
            request = zot.client.build_request("GET", url, params=params, headers=headers, timeout=timeout)
            response = zot.client.send(request, stream=True, follow_redirects=False)
    except http.TimeoutException:
        raise _ReceiptError("timeout") from None
    except http.UnsupportedProtocol:
        raise _ReceiptError("unsupported_transport") from None
    except http.HTTPError:
        raise _ReceiptError("transport_error") from None
    # Headers may have arrived late; do not start reading a body past the deadline.
    try:
        _receipt_check_deadline(deadline)
    except _ReceiptError:
        response.close()
        raise
    return response


def _receipt_check_status(response, missing_code: str) -> None:
    if response.status_code == 200:
        return
    if response.status_code in (404, 410):
        raise _ReceiptError(missing_code)
    if response.status_code in (401, 403):
        raise _ReceiptError("access_denied")
    raise _ReceiptError("upstream_error")


def _receipt_iter_body(response, limit: int, deadline: float, too_large_code: str):
    """Yield raw body chunks, failing before or as soon as ``limit`` would be exceeded."""
    http = _receipt_http(response)
    declared = response.headers.get("content-length")
    if declared is not None:
        # Digits only: rejects negative, signed, empty and list-valued lengths.
        if re.fullmatch(r"[0-9]+", declared.strip()) is None:
            raise _ReceiptError("upstream_error")
        if int(declared) > limit:
            raise _ReceiptError(too_large_code)
    # Raw bytes must be the persisted bytes; reject transfer compression.
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise _ReceiptError("upstream_error")
    total = 0
    try:
        # No chunk_size: httpx would re-buffer, delaying limit/deadline checks.
        for chunk in response.iter_raw():
            total += len(chunk)
            if total > limit:
                raise _ReceiptError(too_large_code)
            _receipt_check_deadline(deadline)
            yield chunk
    except http.TimeoutException:
        raise _ReceiptError("timeout") from None
    except http.HTTPError:
        raise _ReceiptError("stream_error") from None


def _receipt_digest(chunks) -> tuple[int, str]:
    """Hash streamed chunks in memory; require non-empty bytes with a PDF signature."""
    hasher = hashlib.sha256()
    head = b""
    total = 0
    for chunk in chunks:
        if len(head) < 5:
            head += chunk[: 5 - len(head)]
        hasher.update(chunk)
        total += len(chunk)
    if total == 0:
        raise _ReceiptError("empty_file")
    if head != b"%PDF-":
        raise _ReceiptError("not_pdf_signature")
    return total, hasher.hexdigest()


def _receipt_base_url(zot) -> str:
    return f"{zot.endpoint.rstrip('/')}/{zot.library_type}/{zot.library_id}"


def _receipt_check_library(zot, item: dict[str, Any]) -> tuple[str, str] | None:
    """Validate the API-reported ``library`` object against the configured client.

    pyzotero stores ``library_type`` plural ("users"/"groups"); the API reports it
    singular. The id is always checked, except when the local client is configured
    with the ``/users/0`` alias, which legitimately reports the real user id. Returns the reported
    (type, id) for cross-item comparison, or None when the API omits it.
    """
    if "library" not in item:
        return None
    library = item["library"]
    if not isinstance(library, dict):
        raise _ReceiptError("library_mismatch")
    lib_type, lib_id = library.get("type"), library.get("id")
    if not isinstance(lib_type, str) or isinstance(lib_id, bool) or not isinstance(lib_id, (int, str)):
        raise _ReceiptError("library_mismatch")
    if lib_type != str(zot.library_type).removesuffix("s"):
        raise _ReceiptError("library_mismatch")
    local_alias = getattr(zot, "local", False) and lib_type == "user" and str(zot.library_id) == "0"
    if not local_alias and str(lib_id) != str(zot.library_id):
        raise _ReceiptError("library_mismatch")
    return lib_type, str(lib_id)


def _receipt_fetch_item(
    zot, key: str, deadline: float, missing_code: str, mismatch_code: str
) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """Fetch canonical /items/{key} JSON with a bounded body; verify exact key and library."""
    response = _receipt_send(zot, f"{_receipt_base_url(zot)}/items/{key}", deadline, params={"format": "json"})
    try:
        _receipt_check_status(response, missing_code)
        body = b"".join(_receipt_iter_body(response, _RECEIPT_MAX_METADATA_BYTES, deadline, "metadata_too_large"))
    finally:
        response.close()
    try:
        item = json.loads(body)
    except ValueError:
        raise _ReceiptError("upstream_error") from None
    if not isinstance(item, dict) or item.get("key") != key:
        raise _ReceiptError(mismatch_code)
    data = item.get("data")
    if not isinstance(data, dict) or data.get("key", key) != key:
        raise _ReceiptError(mismatch_code)
    return data, _receipt_check_library(zot, item)


def _receipt_storage_root() -> Path:
    """Zotero's managed storage directory: ``ZOTERO_STORAGE_ROOT`` or ``~/Zotero/storage``."""
    configured = os.getenv("ZOTERO_STORAGE_ROOT")
    root = Path(configured) if configured else Path.home() / "Zotero" / "storage"
    if not root.is_absolute():
        raise _ReceiptError("storage_root_unavailable")
    return root


def _receipt_file_identity(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _receipt_hash_local_file(location: str, key: str, filename: Any, deadline: float) -> tuple[int, str]:
    """Read the file:// target the local Zotero API redirected to for this exact key.

    Only reached from a local-mode redirect issued by the configured endpoint. The
    target must be exactly ``<storage root>/<attachment key>/<metadata filename>``;
    the key folder and file are opened relative to the storage root without
    following symlinks. Regular files only, size checked via fstat before reading,
    streamed in bounded chunks, and the file identity, size and timestamps are
    re-checked after hashing so a concurrent rewrite cannot yield a receipt.
    """
    if (
        not isinstance(filename, str)
        or not 0 < len(filename) <= 255
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
    ):
        raise _ReceiptError("unexpected_file_location")
    parsed = urlparse(location)
    if parsed.netloc not in ("", "localhost"):
        raise _ReceiptError("unsupported_transport")
    if parsed.query or parsed.fragment:
        raise _ReceiptError("unexpected_file_location")
    path = unquote(parsed.path)
    if re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
    if "\x00" in path or not os.path.isabs(path):
        raise _ReceiptError("unsupported_transport")

    root = _receipt_storage_root()
    allowed = {os.path.join(str(root), key, filename), os.path.join(os.path.realpath(root), key, filename)}
    if os.path.normpath(path) != path or path not in allowed:
        raise _ReceiptError("unexpected_file_location")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    try:
        root_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | cloexec)
    except OSError:
        raise _ReceiptError("storage_root_unavailable") from None
    try:
        try:
            folder_fd = os.open(key, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow | cloexec, dir_fd=root_fd)
        except PermissionError:
            raise _ReceiptError("access_denied") from None
        except OSError:
            raise _ReceiptError("missing_bytes") from None
        try:
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | nofollow | cloexec | getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(filename, flags, dir_fd=folder_fd)
            except PermissionError:
                raise _ReceiptError("access_denied") from None
            except OSError:
                raise _ReceiptError("missing_bytes") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise _ReceiptError("missing_bytes")
                if st.st_size > _RECEIPT_MAX_FILE_BYTES:
                    raise _ReceiptError("too_large")

                def _chunks():
                    total = 0
                    while True:
                        _receipt_check_deadline(deadline)
                        try:
                            chunk = os.read(fd, _RECEIPT_CHUNK_BYTES)
                        except OSError:
                            raise _ReceiptError("stream_error") from None
                        if not chunk:
                            return
                        total += len(chunk)
                        if total > _RECEIPT_MAX_FILE_BYTES:
                            raise _ReceiptError("too_large")
                        yield chunk

                byte_count, sha256 = _receipt_digest(_chunks())
                # The hashed bytes must be the whole, unchanged file still at that name.
                try:
                    after = os.fstat(fd)
                    named = os.stat(filename, dir_fd=folder_fd, follow_symlinks=False)
                except OSError:
                    raise _ReceiptError("file_changed") from None
                identity = _receipt_file_identity(st)
                if (
                    _receipt_file_identity(after) != identity
                    or _receipt_file_identity(named) != identity
                    or byte_count != st.st_size
                ):
                    raise _ReceiptError("file_changed")
                return byte_count, sha256
            finally:
                os.close(fd)
        finally:
            os.close(folder_fd)
    finally:
        os.close(root_fd)


def _receipt_hash_file(zot, key: str, filename: Any, deadline: float) -> tuple[int, str]:
    """Stream /items/{key}/file from the configured API, following bounded, safe redirects."""
    origin = _receipt_http(zot.client).URL(zot.endpoint)
    url = f"{_receipt_base_url(zot)}/items/{key}/file"
    strip_auth = False
    for _ in range(_RECEIPT_MAX_REDIRECTS + 1):
        response = _receipt_send(zot, url, deadline, strip_auth=strip_auth)
        try:
            if response.is_redirect:
                location = response.headers.get("location", "")
                if urlparse(location).scheme.lower() == "file":
                    if not (getattr(zot, "local", False) and _receipt_same_origin(response.url, origin)):
                        raise _ReceiptError("unsupported_transport")
                    return _receipt_hash_local_file(location, key, filename, deadline)
                try:
                    target = response.url.join(location)
                except Exception:
                    raise _ReceiptError("upstream_error") from None
                # Userinfo would make httpx synthesise BasicAuth; never accept it.
                if target.userinfo:
                    raise _ReceiptError("unsupported_transport")
                same_origin = _receipt_same_origin(target, origin)
                if not same_origin and target.scheme != "https":
                    raise _ReceiptError("unsupported_transport")
                # Sticky: once off-origin, later hops (even back to origin) stay bare.
                strip_auth = strip_auth or not same_origin
                url = str(target)
                continue
            _receipt_check_status(response, "missing_bytes")
            return _receipt_digest(_receipt_iter_body(response, _RECEIPT_MAX_FILE_BYTES, deadline, "too_large"))
        finally:
            response.close()
    raise _ReceiptError("upstream_error")


@mcp.tool(
    name="zotero_get_attachment_receipt",
    description="Read-only receipt for a persisted Zotero PDF attachment: validates the exact attachment key, its PDF content type, Zotero-managed (imported) link mode and owning parent item, then streams the stored file bytes (bounded) through the configured Zotero API and returns their byte count and SHA-256. Returns structured JSON; failures carry a stable error code only.",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def get_attachment_receipt(attachment_key: str, expected_parent_key: str | None = None) -> dict[str, Any]:
    """
    Produce a byte-level receipt for one persisted PDF attachment.

    Args:
        attachment_key: Exact Zotero attachment item key (8 uppercase alphanumerics)
        expected_parent_key: Optional key the attachment's owning parent must equal

    Returns:
        Structured receipt dict, schema ``zotero-attachment-receipt/1``
    """
    deadline = _time.monotonic() + _RECEIPT_DEADLINE_S
    key_ok = isinstance(attachment_key, str) and _ZOTERO_KEY_RE.fullmatch(attachment_key) is not None
    parent_ok = expected_parent_key is None or (
        isinstance(expected_parent_key, str) and _ZOTERO_KEY_RE.fullmatch(expected_parent_key) is not None
    )
    if not (key_ok and parent_ok):
        return _receipt_failure(attachment_key if key_ok else None, "invalid_input")

    zot = None
    try:
        try:
            zot = _client.get_zotero_client()
        except Exception:
            raise _ReceiptError("client_unavailable") from None

        data, attachment_library = _receipt_fetch_item(zot, attachment_key, deadline, "not_found", "key_mismatch")
        if data.get("deleted"):
            raise _ReceiptError("attachment_deleted")
        if data.get("itemType") != "attachment":
            raise _ReceiptError("not_attachment")
        if data.get("contentType") != "application/pdf":
            raise _ReceiptError("not_pdf_content_type")
        link_mode = data.get("linkMode")
        if link_mode not in _RECEIPT_LINK_MODES:
            raise _ReceiptError("unsupported_link_mode")
        parent_key = data.get("parentItem")
        if not isinstance(parent_key, str) or _ZOTERO_KEY_RE.fullmatch(parent_key) is None:
            raise _ReceiptError("missing_parent")
        if expected_parent_key is not None and parent_key != expected_parent_key:
            raise _ReceiptError("parent_mismatch")

        parent, parent_library = _receipt_fetch_item(zot, parent_key, deadline, "parent_not_found", "parent_invalid")
        if parent.get("deleted"):
            raise _ReceiptError("parent_deleted")
        parent_type = parent.get("itemType")
        if not isinstance(parent_type, str) or not parent_type or parent_type in _RECEIPT_CHILD_TYPES:
            raise _ReceiptError("parent_invalid")
        if attachment_library and parent_library and attachment_library != parent_library:
            raise _ReceiptError("library_mismatch")

        byte_count, sha256 = _receipt_hash_file(zot, attachment_key, data.get("filename"), deadline)
        return {
            "schema_version": _RECEIPT_SCHEMA_VERSION,
            "status": "ok",
            "attachment_key": attachment_key,
            "parent_key": parent_key,
            "library": {"type": zot.library_type, "id": str(zot.library_id), "local": bool(zot.local)},
            "link_mode": link_mode,
            "byte_count": byte_count,
            "sha256": sha256,
            "pdf_signature_valid": True,
        }
    except _ReceiptError as e:
        return _receipt_failure(attachment_key, e.code)
    except Exception:
        return _receipt_failure(attachment_key, "internal_error")
    finally:
        # get_zotero_client() builds a fresh client per call; release its pool.
        client = getattr(zot, "client", None)
        if client is not None:
            with suppress(Exception):
                client.close()
