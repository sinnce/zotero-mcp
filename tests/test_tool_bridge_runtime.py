import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from zotero_mcp.tools import bridge

SECRET = "SECRET-DO-NOT-LEAK"
TOKEN = "t" * 40


def _ready_envelope():
    """A complete, valid bridge 2.0.0 readiness response."""
    response = Mock(status_code=200, headers={"content-type": "application/json"})
    response.json.return_value = {
        "contract_version": "2.0.0",
        "service": "pkb-browser-bridge",
        "status": "ready",
        "error_code": None,
        "capabilities": {"browser_get_version": True, "fetch_interception": True},
        "sessions": {"configured": 1, "ready": 1},
    }
    return response


def _healthy_zotero(url, timeout_seconds):
    return {"healthy": True, "status_code": 200, "error_code": None}


def _down_zotero(url, timeout_seconds):
    return {"healthy": False, "status_code": None, "error_code": "CONNECTION_FAILED"}


def _executable(path: Path, body="#!/bin/sh\nexit 0\n", mode=0o700):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(mode)
    return path


def _profile(root: Path, prefs=True):
    root.mkdir(mode=0o700)
    if prefs:
        (root / "prefs.js").write_text("// prefs\n")
        (root / "prefs.js").chmod(0o600)
    return root


# --- healthy and opt-in recovery --------------------------------------------------


def test_ensure_zotero_runtime_reports_healthy_services(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    monkeypatch.setattr(bridge, "_wait_for_http_json", _healthy_zotero)
    get = Mock(return_value=_ready_envelope())
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)
    start_zotero, start_bridge = Mock(), Mock()
    monkeypatch.setattr(bridge, "_start_zotero_runtime", start_zotero)
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start_bridge)

    result = bridge.ensure_zotero_runtime(wait_seconds=1)

    assert result["status"] == "ok"
    assert result["bridge"]["before"] == {"healthy": True, "error_code": None, "bridge_status": "ready"}
    assert result["bridge"]["endpoint"] == {"scheme": "http", "host": "127.0.0.1", "port": 9870, "local": True}
    start_zotero.assert_not_called()
    start_bridge.assert_not_called()


def test_recovery_is_opt_in(monkeypatch):
    monkeypatch.setattr(bridge, "_wait_for_http_json", _down_zotero)
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: "refused")
    start = Mock()
    monkeypatch.setattr(bridge, "_start_zotero_runtime", start)

    result = bridge.ensure_zotero_runtime(services=["zotero"], wait_seconds=0)

    assert result["start_if_down"] is False
    assert result["zotero"]["start"]["error_code"] == "NOT_REQUESTED"
    assert result["status"] == "degraded"
    start.assert_not_called()


def test_ensure_zotero_runtime_starts_zotero_when_port_refuses(monkeypatch):
    health_results = iter([_down_zotero(None, 0), _healthy_zotero(None, 0)])
    monkeypatch.setattr(bridge, "_wait_for_http_json", lambda url, timeout_seconds: next(health_results))
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: "refused")
    monkeypatch.setattr(
        bridge,
        "_start_zotero_runtime",
        lambda: {"method": "zotero-services-tmux", "started": True, "pid": None, "error_code": None},
    )

    result = bridge.ensure_zotero_runtime(services=["zotero"], start_if_down=True, wait_seconds=1)

    assert result["status"] == "ok"
    assert result["zotero"]["state"] == "refused"
    assert result["zotero"]["start"]["method"] == "zotero-services-tmux"
    assert result["zotero"]["after"]["healthy"] is True


@pytest.mark.parametrize("state", ["open", "timeout", "error"])
def test_running_or_slow_zotero_is_never_restarted(monkeypatch, state):
    # HTTP 500 or a timeout from a listening Zotero is a readiness problem, not a stopped process.
    monkeypatch.setattr(
        bridge,
        "_wait_for_http_json",
        lambda url, t: {"healthy": False, "status_code": 500, "error_code": "HTTP_STATUS"},
    )
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: state)
    start = Mock()
    monkeypatch.setattr(bridge, "_start_zotero_runtime", start)

    result = bridge.ensure_zotero_runtime(services=["zotero"], start_if_down=True, wait_seconds=0)

    assert result["zotero"]["state"] == state
    assert result["zotero"]["start"]["error_code"] == "NOT_DOWN"
    start.assert_not_called()


def test_ensure_zotero_runtime_starts_local_bridge_when_port_refuses(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    health_results = iter(
        [
            {"healthy": False, "error_code": "BRIDGE_UNREACHABLE", "bridge_status": "unreachable"},
            {"healthy": True, "error_code": None, "bridge_status": "ready"},
        ]
    )
    monkeypatch.setattr(bridge, "_wait_for_bridge_ready", lambda client, timeout_seconds: next(health_results))
    probed = []
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: probed.append((host, port)) or "refused")
    monkeypatch.setattr(
        bridge,
        "_start_bridge_runtime",
        lambda: {"method": "systemctl", "started": True, "pid": None, "error_code": None},
    )

    result = bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=1)

    assert probed == [("127.0.0.1", 9870)]
    assert result["status"] == "ok"
    assert result["bridge"]["start"]["method"] == "systemctl"


@pytest.mark.parametrize("state", ["timeout", "open"])
def test_unreachable_but_listening_local_bridge_is_not_started(monkeypatch, state):
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", Mock(side_effect=httpx.ReadTimeout("slow")))
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: state)
    start = Mock()
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start)

    result = bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=0)

    assert result["bridge"]["state"] == state
    start.assert_not_called()


def test_remote_bridge_is_never_started_locally(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("BRIDGE_SERVER_URL", "https://bridge.example.org:9443")
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", Mock(side_effect=httpx.ConnectError("x")))
    tcp = Mock()
    monkeypatch.setattr(bridge, "_tcp_state", tcp)
    start = Mock()
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start)

    result = bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=0)

    assert result["bridge"]["state"] == "remote"
    assert result["bridge"]["endpoint"]["local"] is False
    tcp.assert_not_called()
    start.assert_not_called()


def test_ensure_zotero_runtime_rejects_unknown_service():
    result = bridge.ensure_zotero_runtime(services=["zotero", "unknown"])

    assert result["status"] == "error"
    assert result["error_code"] == "UNKNOWN_SERVICE"


def test_ensure_zotero_runtime_does_not_restart_a_misconfigured_bridge(monkeypatch):
    # No token or URL is configured (conftest clears them): restarting cannot help.
    get = Mock()
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)
    start_bridge = Mock()
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start_bridge)

    result = bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=0)

    assert result["status"] == "degraded"
    assert result["bridge"]["before"]["error_code"] == "BRIDGE_NOT_CONFIGURED"
    start_bridge.assert_not_called()
    get.assert_not_called()


def test_ensure_zotero_runtime_probes_bridge_readiness_with_the_caller_token(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    get = Mock(return_value=_ready_envelope())
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)
    start_bridge = Mock()
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start_bridge)

    result = bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=0)

    url = get.call_args[0][0]
    assert url.endswith("/bridge/health/ready")
    assert get.call_args[1]["headers"]["Authorization"] == "Bearer " + TOKEN
    assert result["bridge"]["before"]["healthy"] is True
    assert result["bridge"]["state"] == "ready"
    assert result["status"] == "ok"
    start_bridge.assert_not_called()


# --- launcher and profile validation -----------------------------------------------


def test_fallback_needs_a_verified_real_profile_even_with_launchers_present(monkeypatch, tmp_path):
    # Binary availability is mocked on its own so only the profile guard can refuse.
    zotero_bin = _executable(tmp_path / "opt" / "zotero")
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", tmp_path / "missing-helper")
    monkeypatch.setattr(bridge, "ZOTERO_BINARY", zotero_bin)
    monkeypatch.setattr(bridge, "_system_binary", lambda name: _executable(tmp_path / "bin" / name))
    popen = Mock()
    monkeypatch.setattr(bridge.subprocess, "Popen", popen)

    for profile in (None, tmp_path / "missing-profile", _profile(tmp_path / "no-prefs", prefs=False)):
        monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", profile)
        result = bridge._start_zotero_runtime()
        assert (result["method"], result["started"], result["error_code"]) == ("xvfb-run", False, "PROFILE_UNVERIFIED")

    linked = tmp_path / "linked-profile"
    linked.symlink_to(_profile(tmp_path / "real-profile"), target_is_directory=True)
    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", linked)
    assert bridge._start_zotero_runtime()["error_code"] == "PROFILE_UNVERIFIED"
    popen.assert_not_called()

    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", tmp_path / "real-profile")
    popen.return_value.pid = 4242
    assert bridge._start_zotero_runtime() == {"method": "xvfb-run", "started": True, "pid": 4242, "error_code": None}
    assert popen.call_args[0][0][-1] == str(tmp_path / "real-profile")


def test_launchers_are_never_taken_from_path(monkeypatch, tmp_path):
    planted = _executable(tmp_path / "evil" / "xvfb-run")
    monkeypatch.setenv("PATH", str(planted.parent))
    monkeypatch.setattr(bridge, "_SYSTEM_BIN_DIRS", (tmp_path / "empty",))
    assert bridge._system_binary("xvfb-run") is None


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o600])
def test_untrusted_helper_is_not_run(monkeypatch, tmp_path, mode):
    helper = _executable(tmp_path / "zotero-services-tmux", mode=mode)
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", helper)
    monkeypatch.setattr(bridge, "_system_binary", lambda name: None)
    run = Mock()
    monkeypatch.setattr(bridge.subprocess, "run", run)

    result = bridge._start_zotero_runtime()

    run.assert_not_called()
    assert result["started"] is False


# --- diagnostics never leak ----------------------------------------------------------


def test_helper_failure_reports_code_not_output(monkeypatch, tmp_path):
    helper = _executable(tmp_path / "zotero-services-tmux", body=f"#!/bin/sh\necho {SECRET} /home/x >&2\nexit 3\n")
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", helper)

    result = bridge._start_zotero_runtime()

    assert result == {
        "method": "zotero-services-tmux",
        "started": False,
        "pid": None,
        "error_code": "HELPER_FAILED",
        "returncode": 3,
    }


def test_launch_exception_text_is_not_returned(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", _executable(tmp_path / "helper"))
    monkeypatch.setattr(bridge.subprocess, "run", Mock(side_effect=OSError(f"{SECRET} /private/path")))
    result = bridge._start_zotero_runtime()
    assert result["error_code"] == "LAUNCH_FAILED"
    assert SECRET not in json.dumps(result)


def test_http_probe_reports_codes_not_bodies(monkeypatch):
    monkeypatch.setattr(bridge.httpx, "get", Mock(return_value=Mock(status_code=500, text=f"oops {SECRET}")))
    result = bridge._wait_for_http_json("http://127.0.0.1:1/x", 0)
    assert result == {"healthy": False, "status_code": 500, "error_code": "HTTP_STATUS"}
    monkeypatch.setattr(bridge.httpx, "get", Mock(side_effect=httpx.ConnectError(f"{SECRET} refused")))
    result = bridge._wait_for_http_json("http://127.0.0.1:1/x", 0)
    assert result == {"healthy": False, "status_code": None, "error_code": "CONNECTION_FAILED"}


@pytest.mark.parametrize(
    "url",
    [
        f"http://user:{SECRET}@127.0.0.1:9870",
        f"http://127.0.0.1:9870/path?sig={SECRET}",
        f"not a url {SECRET}",
    ],
)
def test_bridge_diagnostics_never_echo_the_configured_url(monkeypatch, url):
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("BRIDGE_SERVER_URL", url)
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", Mock(side_effect=httpx.ConnectError("x")))
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: "timeout")

    health = bridge.check_bridge_health()
    runtime = bridge.ensure_zotero_runtime(services=["bridge"], wait_seconds=0)

    assert SECRET not in json.dumps(health) and SECRET not in json.dumps(runtime)
    assert "base_url" not in health


def test_check_bridge_health_reports_unconfigured_bridge_without_request(monkeypatch):
    # conftest clears every bridge env var, so the client has no token or URL.
    get = Mock()
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)

    result = bridge.check_bridge_health()

    assert result["status"] == "unavailable"
    assert result["available"] is False
    assert result["bridge_status"] == "not_configured"
    assert result["error_code"] == "BRIDGE_NOT_CONFIGURED"
    get.assert_not_called()


def test_tcp_state_distinguishes_refused_from_open():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert bridge._tcp_state("127.0.0.1", port) == "refused"
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        assert bridge._tcp_state("127.0.0.1", server.getsockname()[1]) == "open"


def test_launcher_output_never_reaches_the_server(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", _executable(tmp_path / "helper"))
    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    assert bridge._start_zotero_runtime()["started"] is True
    assert seen["stdout"] is subprocess.DEVNULL and seen["stderr"] is subprocess.DEVNULL
