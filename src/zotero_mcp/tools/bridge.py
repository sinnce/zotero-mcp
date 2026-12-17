from __future__ import annotations

import os
import socket
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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


# Launchers are taken only from these fixed locations, never from PATH.
_SYSTEM_BIN_DIRS = (Path("/usr/bin"), Path("/bin"), Path("/usr/local/bin"))
_BUN_CANDIDATES = (Path.home() / ".bun" / "bin" / "bun", Path("/usr/local/bin/bun"), Path("/usr/bin/bun"))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _zotero_local_port() -> int:
    try:
        port = int(os.getenv("ZOTERO_LOCAL_PORT", "23119"))
    except ValueError:
        return 23119
    return port if 0 < port < 65536 else 23119


def _trusted_file(path: Path | None, *, executable: bool) -> bool:
    """An absolute regular file (no symlink) owned by root or this user and not group/world-writable."""
    if path is None or not path.is_absolute():
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid in (0, os.getuid())
        and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        and (not executable or bool(info.st_mode & stat.S_IXUSR))
    )


def _trusted_profile(path: Path | None) -> bool:
    """A real Zotero profile: an absolute directory (no symlink) owned by this user with prefs.js."""
    if path is None or not path.is_absolute():
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        and _trusted_file(path / "prefs.js", executable=False)
    )


def _system_binary(name: str) -> Path | None:
    for directory in _SYSTEM_BIN_DIRS:
        candidate = directory / name
        if _trusted_file(candidate, executable=True):
            return candidate
    return None


def _tcp_state(host: str, port: int, timeout: float = 1.0) -> str:
    """``refused`` means nothing listens: the only state in which a local start can help."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return "open"
    except ConnectionRefusedError:
        return "refused"
    except TimeoutError:
        return "timeout"
    except OSError:
        return "error"


def _wait_for_http_json(url: str, timeout_seconds: float) -> dict:
    """Probe a local HTTP endpoint; diagnostics are bounded codes, never bodies or exception text."""
    deadline = time.monotonic() + max(timeout_seconds, 0)
    while True:
        status_code = None
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200:
                return {"healthy": True, "status_code": 200, "error_code": None}
            status_code, error_code = response.status_code, "HTTP_STATUS"
        except httpx.ConnectError:
            error_code = "CONNECTION_FAILED"
        except httpx.TimeoutException:
            error_code = "TIMEOUT"
        except Exception:
            error_code = "TRANSPORT_ERROR"
        if time.monotonic() >= deadline:
            return {"healthy": False, "status_code": status_code, "error_code": error_code}
        time.sleep(0.5)


def _bridge_endpoint(client: BridgeClient) -> dict | None:
    """Scheme, host and port of a valid configured bridge URL; nothing else from it is ever returned."""
    if not getattr(client, "_base_url_valid", False):
        return None
    try:
        parsed = urlsplit(client.base_url)
        host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    return {"scheme": parsed.scheme, "host": host, "port": port, "local": host in _LOOPBACK_HOSTS}


def _wait_for_bridge_ready(client: BridgeClient, timeout_seconds: float) -> dict:
    """Poll the bridge's authenticated readiness endpoint through the 2.0.0 client.

    The bridge refuses every request without the caller token, so a bare GET
    cannot tell a running bridge from a stopped one.
    """
    deadline = time.monotonic() + max(timeout_seconds, 0)
    while True:
        health = client.health()
        if health.available:
            return {"healthy": True, "error_code": None, "bridge_status": health.status}
        if time.monotonic() >= deadline:
            return {"healthy": False, "error_code": health.error_code, "bridge_status": health.status}
        time.sleep(0.5)


def _not_started(method: str | None, error_code: str) -> dict:
    return {"method": method, "started": False, "pid": None, "error_code": error_code}


def _start_zotero_runtime() -> dict:
    if _trusted_file(ZOTERO_SERVICES_HELPER, executable=True):
        try:
            result = subprocess.run(
                [str(ZOTERO_SERVICES_HELPER), "start"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return _not_started("zotero-services-tmux", "HELPER_TIMEOUT")
        except OSError:
            return _not_started("zotero-services-tmux", "LAUNCH_FAILED")
        if result.returncode != 0:
            return {**_not_started("zotero-services-tmux", "HELPER_FAILED"), "returncode": result.returncode}
        return {"method": "zotero-services-tmux", "started": True, "pid": None, "error_code": None}

    xvfb_run = _system_binary("xvfb-run")
    if xvfb_run is None or not _trusted_file(ZOTERO_BINARY, executable=True):
        return _not_started("xvfb-run", "LAUNCHER_UNAVAILABLE")
    if not _trusted_profile(ZOTERO_REAL_PROFILE):
        return _not_started("xvfb-run", "PROFILE_UNVERIFIED")
    try:
        process = subprocess.Popen(
            [str(xvfb_run), "-a", str(ZOTERO_BINARY), "-profile", str(ZOTERO_REAL_PROFILE)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return _not_started("xvfb-run", "LAUNCH_FAILED")
    return {"method": "xvfb-run", "started": True, "pid": process.pid, "error_code": None}


def _start_bridge_runtime() -> dict:
    systemctl = _system_binary("systemctl")
    if systemctl is not None:
        try:
            result = subprocess.run(
                [str(systemctl), "--user", "start", "bridge-server"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if result.returncode == 0:
                return {"method": "systemctl", "started": True, "pid": None, "error_code": None}
        except (OSError, subprocess.TimeoutExpired):
            pass

    bun = next((candidate for candidate in _BUN_CANDIDATES if _trusted_file(candidate, executable=True)), None)
    if bun is None or not _trusted_file(BRIDGE_SERVER_FILE, executable=False):
        return _not_started("bun", "LAUNCHER_UNAVAILABLE")
    try:
        env = os.environ.copy()
        env.setdefault("BRIDGE_PORT", "9870")
        process = subprocess.Popen(
            [str(bun), "run", "lib/bridge-server.ts"],
            cwd=str(BRIDGE_REPO),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return _not_started("bun", "LAUNCH_FAILED")
    return {"method": "bun", "started": True, "pid": process.pid, "error_code": None}


@mcp.tool()
def check_bridge_health(ctx: Context | None = None) -> dict:
    """Check whether the local opencode-deep-research browser bridge is reachable."""
    client = BridgeClient()
    health = client.health()
    return {
        "status": "ok" if health.available else "unavailable",
        "available": health.available,
        "endpoint": _bridge_endpoint(client),
        "bridge_status": health.status,
        "error_code": health.error_code,
        "message": health.message,
    }


@mcp.tool()
def ensure_zotero_runtime(
    services: list[str] | None = None,
    start_if_down: bool = False,
    wait_seconds: int = 10,
    ctx: Context | None = None,
) -> dict:
    """Check the local Zotero API and browser bridge; start them only when asked.

    Starting is opt-in (``start_if_down=True``) and happens only for a local
    service whose port refuses connections. HTTP errors, timeouts, a remote or
    malformed bridge URL and auth failures are reported, never "fixed" by a launch.
    """
    selected = services or ["zotero", "bridge"]
    unknown = sorted(set(selected) - {"zotero", "bridge"})
    if unknown:
        return {
            "status": "error",
            "error_code": "UNKNOWN_SERVICE",
            "services": sorted(set(selected) & {"zotero", "bridge"}),
        }

    wait = max(0, min(int(wait_seconds), 60))
    result: dict[str, Any] = {"status": "ok", "start_if_down": start_if_down, "wait_seconds": wait}

    if "zotero" in selected:
        port = _zotero_local_port()
        url = f"http://127.0.0.1:{port}/api/users/0/items?limit=1"
        before = _wait_for_http_json(url, 0)
        start = _not_started(None, None)
        after = before
        state = "ready" if before["healthy"] else _tcp_state("127.0.0.1", port)
        if state == "refused" and start_if_down:
            if ctx:
                ctx.info("Zotero local API is not listening; starting the local Zotero runtime")
            start = _start_zotero_runtime()
            after = _wait_for_http_json(url, wait) if start["started"] else before
        elif not before["healthy"]:
            start = _not_started(None, "NOT_REQUESTED" if state == "refused" else "NOT_DOWN")
        result["zotero"] = {"port": port, "state": state, "before": before, "start": start, "after": after}

    if "bridge" in selected:
        client = BridgeClient()
        endpoint = _bridge_endpoint(client)
        before = _wait_for_bridge_ready(client, 0)
        start = _not_started(None, None)
        after = before
        state = "ready" if before["healthy"] else "unhealthy"
        # Only a local bridge whose port refuses connections is down; auth,
        # URL, readiness and remote failures are configuration errors.
        if not before["healthy"] and before["error_code"] == BRIDGE_UNREACHABLE and endpoint is not None:
            state = _tcp_state(endpoint["host"], endpoint["port"]) if endpoint["local"] else "remote"
        if state == "refused" and start_if_down:
            if ctx:
                ctx.info("Local bridge server is not listening; starting bridge runtime")
            start = _start_bridge_runtime()
            after = _wait_for_bridge_ready(client, wait) if start["started"] else before
        elif not before["healthy"]:
            start = _not_started(None, "NOT_REQUESTED" if state == "refused" else "NOT_DOWN")
        result["bridge"] = {"endpoint": endpoint, "state": state, "before": before, "start": start, "after": after}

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
