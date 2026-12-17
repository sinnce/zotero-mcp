"""Display-safe URLs and identifiers: structure is kept, credentials and signed parameters are not."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

_MAX_DISPLAY = 200


def redact_url(url: str) -> str:
    """Return ``url`` with scheme, host, port and path only.

    Userinfo, the whole query and the fragment are dropped: query strings carry
    signatures, tokens and session ids, sometimes as bare values. An unparsable
    value is never echoed.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except (TypeError, ValueError):
        return "<invalid url>"
    if not parts.scheme or not host:
        return "<invalid url>"
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))[:_MAX_DISPLAY]


def redact_identifier(raw) -> str:
    """A bounded, display-safe form of a caller-supplied paper identifier."""
    from .identifier import NormalizationError, normalize

    text = str(raw or "").strip()
    try:
        canonical = normalize(text)
    except NormalizationError:
        canonical = None
    if canonical is not None and canonical.type != "url":
        return f"{canonical.type}:{canonical.value}"[:_MAX_DISPLAY]
    if canonical is not None or "://" in text or text.lower().startswith(("http:", "https:")):
        return redact_url(text)
    return "<unparsed identifier>"
