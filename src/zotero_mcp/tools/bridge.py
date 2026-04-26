from __future__ import annotations

from fastmcp import Context

from zotero_mcp._app import mcp
from zotero_mcp.acquisition.bridge_client import BridgeClient


@mcp.tool()
def check_bridge_health(ctx: Context | None = None) -> dict:
    """Check whether the local opencode-deep-research browser bridge is reachable."""
    client = BridgeClient()
    health = client.health()
    return {
        "status": "ok" if health.available else "unavailable",
        "available": health.available,
        "base_url": health.base_url,
        "bridge_status": health.status,
        "port": health.port,
        "message": health.message,
    }
