from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
from fastmcp import Context

from zotero_mcp._app import mcp
from zotero_mcp.acquisition.bridge_client import BRIDGE_UNREACHABLE, BridgeClient

# Workstation layout defaults, relative to the current user's home. The real
# Zotero profile directory is machine-specific, so the xvfb fallback uses it
# only when ZOTERO_REAL_PROFILE names it.
ZOTERO_SERVICES_HELPER = Path.home() / ".local" / "bin" / "zotero-services-tmux"
ZOTERO_BINARY = Path.home() / ".local" / "opt" / "zotero" / "zotero"
ZOTERO_REAL_PROFILE = Path(os.environ["ZOTERO_REAL_PROFILE"]) if os.environ.get("ZOTERO_REAL_PROFILE") else None
BRIDGE_REPO = Path.home() / "zotero" / "packages" / "opencode-deep-research"
BRIDGE_SERVER_FILE = BRIDGE_REPO / "lib" / "bridge-server.ts"


def _zotero_local_port() -> int:
    try:
        return int(os.getenv("ZOTERO_LOCAL_PORT", "23119"))
    except ValueError:
        return 23119


def _wait_for_http_json(url: str, timeout_seconds: float) -> dict:
    deadline = time.monotonic() + max(timeout_seconds, 0)
    last_error = ""

    while True:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200:
                return {"healthy": True, "status_code": response.status_code, "error": None}
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        except Exception as exc:
            last_error = str(exc)

        if time.monotonic() >= deadline:
            return {"healthy": False, "status_code": None, "error": last_error}
        time.sleep(0.5)


def _wait_for_bridge_ready(client: BridgeClient, timeout_seconds: float) -> dict:
    """Poll the bridge's authenticated readiness endpoint through the 2.0.0 client.

    The bridge refuses every request without the caller token, so a bare GET
    cannot tell a running bridge from a stopped one.
    """
    deadline = time.monotonic() + max(timeout_seconds, 0)
    while True:
        health = client.health()
        if health.available:
            return {"healthy": True, "status_code": None, "error": None, "error_code": None}
        if time.monotonic() >= deadline:
            return {"healthy": False, "status_code": None, "error": health.message, "error_code": health.error_code}
        time.sleep(0.5)


def _start_zotero_runtime() -> dict:
    if ZOTERO_SERVICES_HELPER.exists():
        try:
            result = subprocess.run(
                [str(ZOTERO_SERVICES_HELPER), "start"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            return {
                "method": "zotero-services-tmux",
                "started": result.returncode == 0,
                "pid": None,
                "error": None if result.returncode == 0 else (result.stderr or result.stdout).strip(),
            }
        except Exception as exc:
            return {"method": "zotero-services-tmux", "started": False, "pid": None, "error": str(exc)}

    xvfb_run = shutil.which("xvfb-run")
    if not xvfb_run or not ZOTERO_BINARY.exists() or ZOTERO_REAL_PROFILE is None or not ZOTERO_REAL_PROFILE.exists():
        return {
            "method": "xvfb-run",
            "started": False,
            "pid": None,
            "error": "Missing zotero-services-tmux helper or xvfb/Zotero real profile fallback",
        }

    try:
        process = subprocess.Popen(
            [xvfb_run, "-a", str(ZOTERO_BINARY), "-profile", str(ZOTERO_REAL_PROFILE)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return {"method": "xvfb-run", "started": True, "pid": process.pid, "error": None}
    except Exception as exc:
        return {"method": "xvfb-run", "started": False, "pid": None, "error": str(exc)}


def _start_bridge_runtime() -> dict:
    systemctl = shutil.which("systemctl")
    if systemctl:
        try:
            result = subprocess.run(
                [systemctl, "--user", "start", "bridge-server"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if result.returncode == 0:
                return {"method": "systemctl", "started": True, "pid": None, "error": None}
        except Exception:
            pass

    bun = shutil.which("bun")
    if not bun or not BRIDGE_SERVER_FILE.exists():
        return {
            "method": "bun",
            "started": False,
            "pid": None,
            "error": "Missing bridge-server systemd unit or Bun fallback",
        }

    try:
        env = os.environ.copy()
        env.setdefault("BRIDGE_PORT", "9870")
        process = subprocess.Popen(
            [bun, "run", "lib/bridge-server.ts"],
            cwd=str(BRIDGE_REPO),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return {"method": "bun", "started": True, "pid": process.pid, "error": None}
    except Exception as exc:
        return {"method": "bun", "started": False, "pid": None, "error": str(exc)}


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


@mcp.tool()
def ensure_zotero_runtime(
    services: list[str] | None = None,
    start_if_down: bool = True,
    wait_seconds: int = 10,
    ctx: Context | None = None,
) -> dict:
    """Check and optionally recover the local Zotero API and browser bridge."""
    selected = services or ["zotero", "bridge"]
    unknown = sorted(set(selected) - {"zotero", "bridge"})
    if unknown:
        return {"status": "error", "error": f"Unknown service(s): {', '.join(unknown)}"}

    wait = max(0, min(int(wait_seconds), 60))
    result: dict[str, Any] = {"status": "ok", "start_if_down": start_if_down, "wait_seconds": wait}

    if "zotero" in selected:
        port = _zotero_local_port()
        url = f"http://127.0.0.1:{port}/api/users/0/items?limit=1"
        before = _wait_for_http_json(url, 0)
        start = {"method": None, "started": False, "pid": None, "error": None}
        after = before
        if not before["healthy"] and start_if_down:
            if ctx:
                ctx.info("Zotero local API is down; starting real Zotero runtime")
            start = _start_zotero_runtime()
            after = _wait_for_http_json(url, wait)
        result["zotero"] = {"url": url, "before": before, "start": start, "after": after}

    if "bridge" in selected:
        client = BridgeClient()
        url = f"{client.base_url}/bridge/health/ready"
        before = _wait_for_bridge_ready(client, 0)
        start = {"method": None, "started": False, "pid": None, "error": None}
        after = before
        # Only a transport failure means the bridge is down; a missing token, a
        # refused token or a bad URL is a configuration error a restart cannot fix.
        if not before["healthy"] and start_if_down and before["error_code"] == BRIDGE_UNREACHABLE:
            if ctx:
                ctx.info("Bridge server is down; starting bridge runtime")
            start = _start_bridge_runtime()
            after = _wait_for_bridge_ready(client, wait)
        result["bridge"] = {"url": url, "before": before, "start": start, "after": after}

    degraded = False
    for service in ("zotero", "bridge"):
        service_result = result.get(service)
        if not isinstance(service_result, dict):
            continue
        after = service_result.get("after")
        if isinstance(after, dict) and not after.get("healthy"):
            degraded = True

    if degraded:
        result["status"] = "degraded"

    return result
