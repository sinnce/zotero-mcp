from __future__ import annotations

import os
import re
import shlex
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
from zotero_mcp.acquisition.pdf_validation import pdf_validator_available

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
# Zotero's built-in HTTP server port unless the profile sets another one.
_ZOTERO_DEFAULT_PORT = 23119
_ZOTERO_PORT_PREF = re.compile(
    r'^\s*user_pref\(\s*"extensions\.zotero\.httpServer\.port"\s*,\s*([0-9]{1,5})\s*\)\s*;', re.M
)
# The bridge server's own defaults (opencode-deep-research lib/bridge-server.ts).
_BRIDGE_DEFAULT_PORT = 9870
_BRIDGE_DEFAULT_HOST = "127.0.0.1"
# Recovery declined: the launcher's configured endpoint cannot be shown to equal the probed one.
ENDPOINT_UNVERIFIED = "ENDPOINT_UNVERIFIED"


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


def _profile_port(profile: Path) -> int | None:
    """The HTTP port the real Zotero profile serves on, from its own prefs.js."""
    try:
        with open(profile / "prefs.js", "rb") as stream:
            text = stream.read(4 * 1024 * 1024 + 1)
    except OSError:
        return None
    if len(text) > 4 * 1024 * 1024:
        return None
    ports = _ZOTERO_PORT_PREF.findall(text.decode("utf-8", "replace"))
    if len(ports) > 1:
        return None
    port = int(ports[0]) if ports else _ZOTERO_DEFAULT_PORT
    return port if 0 < port < 65536 else None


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


def _start_zotero_runtime(port: int) -> dict:
    """Start local Zotero only through a launcher shown to serve the probed ``port``.

    The workstation helper starts its own fixed profile on Zotero's default
    port, so it is used only for that port. The xvfb fallback launches the
    verified real profile (``ZOTERO_REAL_PROFILE``), whose prefs.js fixes the
    port it will listen on.
    """
    if port == _ZOTERO_DEFAULT_PORT and _trusted_file(ZOTERO_SERVICES_HELPER, executable=True):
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
    if _profile_port(ZOTERO_REAL_PROFILE) != port:
        return _not_started("xvfb-run", ENDPOINT_UNVERIFIED)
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


def _bridge_bind(endpoint: dict | None) -> tuple[str, int] | None:
    """The (host, port) a local bridge server must bind to serve exactly ``endpoint``."""
    if not endpoint or not endpoint["local"] or endpoint["scheme"] != "http":
        return None
    host = "::1" if endpoint["host"] == "::1" else _BRIDGE_DEFAULT_HOST
    return host, endpoint["port"]


def _systemd_bridge_bind(systemctl: Path) -> tuple[str, tuple[str, int] | None]:
    """``("absent", None)``, ``("unknown", None)`` or ``("loaded", (host, port))`` for the user unit."""
    try:
        shown = subprocess.run(
            [
                str(systemctl),
                "--user",
                "show",
                "bridge-server",
                "--property=LoadState",
                "--property=Environment",
                "--property=EnvironmentFiles",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", None
    if shown.returncode != 0:
        return "unknown", None
    fields = {}
    for line in shown.stdout[:65536].decode("utf-8", "replace").splitlines():
        name, _, value = line.partition("=")
        fields[name] = value
    if fields.get("LoadState") == "not-found":
        return "absent", None
    # Values from an EnvironmentFile are invisible here, so the port cannot be established.
    if fields.get("LoadState") != "loaded" or fields.get("EnvironmentFiles"):
        return "unknown", None
    try:
        environment = dict(item.split("=", 1) for item in shlex.split(fields.get("Environment", "")) if "=" in item)
        # Without an explicit BRIDGE_PORT the user manager's environment decides: unknown.
        port = int(environment["BRIDGE_PORT"])
    except (KeyError, ValueError):
        return "unknown", None
    return "loaded", (environment.get("BRIDGE_HOST", _BRIDGE_DEFAULT_HOST), port)


def _start_bridge_runtime(endpoint: dict | None) -> dict:
    """Start a local bridge that will serve exactly the probed ``endpoint``, or decline."""
    bind = _bridge_bind(endpoint)
    if bind is None:
        return _not_started(None, ENDPOINT_UNVERIFIED)
    systemctl = _system_binary("systemctl")
    if systemctl is not None:
        state, unit_bind = _systemd_bridge_bind(systemctl)
        if state == "unknown" or (state == "loaded" and unit_bind != bind):
            # A unit exists but serves (or may serve) another endpoint: never start a second bridge.
            return _not_started("systemctl", ENDPOINT_UNVERIFIED)
        if state == "loaded":
            try:
                result = subprocess.run(
                    [str(systemctl), "--user", "start", "bridge-server"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return _not_started("systemctl", "HELPER_TIMEOUT")
            except OSError:
                return _not_started("systemctl", "LAUNCH_FAILED")
            if result.returncode != 0:
                return {**_not_started("systemctl", "HELPER_FAILED"), "returncode": result.returncode}
            return {"method": "systemctl", "started": True, "pid": None, "error_code": None}

    bun = next((candidate for candidate in _BUN_CANDIDATES if _trusted_file(candidate, executable=True)), None)
    if bun is None or not _trusted_file(BRIDGE_SERVER_FILE, executable=False):
        return _not_started("bun", "LAUNCHER_UNAVAILABLE")
    try:
        env = os.environ.copy()
        # Bind the fallback to the probed endpoint, never to an ambient or default port.
        env["BRIDGE_HOST"], env["BRIDGE_PORT"] = bind[0], str(bind[1])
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
            start = _start_zotero_runtime(port)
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
            start = _start_bridge_runtime(endpoint)
            after = _wait_for_bridge_ready(client, wait) if start["started"] else before
        elif not before["healthy"]:
            start = _not_started(None, "NOT_REQUESTED" if state == "refused" else "NOT_DOWN")
        result["bridge"] = {"endpoint": endpoint, "state": state, "before": before, "start": start, "after": after}

    # PDF acquisition fails closed without the validator (the ``pdf`` extra).
    pdf_ready = pdf_validator_available()
    result["capabilities"] = {"pdf_validation": pdf_ready}
    if not pdf_ready:
        result["capabilities"]["pdf_validation_error_code"] = "PDF_VALIDATOR_UNAVAILABLE"
        result["capabilities"]["remedy"] = 'Install the pdf extra: uv tool install "zotero-mcp-server[pdf]"'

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
