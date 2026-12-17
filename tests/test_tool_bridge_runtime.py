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


def _profile(root: Path, prefs=True, port=None):
    root.mkdir(mode=0o700)
    if prefs:
        text = "// prefs\n"
        if port is not None:
            text += f'user_pref("extensions.zotero.httpServer.port", {port});\n'
        (root / "prefs.js").write_text(text)
        (root / "prefs.js").chmod(0o600)
    return root


def _real_profile(monkeypatch, tmp_path, port=None):
    """A verified real profile serving the default (or the given) port."""
    profile = _profile(tmp_path / "real-profile", port=port)
    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", profile)
    return profile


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
        lambda port: {"method": "zotero-services-tmux", "started": True, "pid": None, "error_code": None, "port": port},
    )

    result = bridge.ensure_zotero_runtime(services=["zotero"], start_if_down=True, wait_seconds=1)

    assert result["status"] == "ok"
    assert result["zotero"]["state"] == "refused"
    assert result["zotero"]["start"]["method"] == "zotero-services-tmux"
    assert result["zotero"]["start"]["port"] == 23119  # recovery is bound to the probed port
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
        lambda endpoint: {"method": "systemctl", "started": True, "pid": None, "error_code": None, "for": endpoint},
    )

    result = bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=1)

    assert probed == [("127.0.0.1", 9870)]
    assert result["status"] == "ok"
    assert result["bridge"]["start"]["method"] == "systemctl"
    assert result["bridge"]["start"]["for"] == {"scheme": "http", "host": "127.0.0.1", "port": 9870, "local": True}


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
        result = bridge._start_zotero_runtime(23119)
        assert (result["method"], result["started"], result["error_code"]) == ("xvfb-run", False, "PROFILE_UNVERIFIED")

    linked = tmp_path / "linked-profile"
    linked.symlink_to(_profile(tmp_path / "real-profile"), target_is_directory=True)
    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", linked)
    assert bridge._start_zotero_runtime(23119)["error_code"] == "PROFILE_UNVERIFIED"
    popen.assert_not_called()

    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", tmp_path / "real-profile")
    popen.return_value.pid = 4242
    assert bridge._start_zotero_runtime(23119) == {
        "method": "xvfb-run",
        "started": True,
        "pid": 4242,
        "error_code": None,
    }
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

    result = bridge._start_zotero_runtime(23119)

    run.assert_not_called()
    assert result["started"] is False


# --- diagnostics never leak ----------------------------------------------------------


def test_helper_failure_reports_code_not_output(monkeypatch, tmp_path):
    helper = _executable(tmp_path / "zotero-services-tmux", body=f"#!/bin/sh\necho {SECRET} /home/x >&2\nexit 3\n")
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", helper)

    result = bridge._start_zotero_runtime(23119)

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
    result = bridge._start_zotero_runtime(23119)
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
    assert bridge._start_zotero_runtime(23119)["started"] is True
    assert seen["stdout"] is subprocess.DEVNULL and seen["stderr"] is subprocess.DEVNULL


# --- recovery is bound to the probed endpoint ----------------------------------------


def _xvfb_only(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", tmp_path / "missing-helper")
    monkeypatch.setattr(bridge, "ZOTERO_BINARY", _executable(tmp_path / "opt" / "zotero"))
    monkeypatch.setattr(bridge, "_system_binary", lambda name: _executable(tmp_path / "bin" / name))
    popen = Mock()
    popen.return_value.pid = 7
    monkeypatch.setattr(bridge.subprocess, "Popen", popen)
    return popen


@pytest.mark.parametrize("prefs_port, probed", [(23120, 23119), (None, 23120)])
def test_zotero_is_not_started_for_a_profile_serving_another_port(monkeypatch, tmp_path, prefs_port, probed):
    popen = _xvfb_only(monkeypatch, tmp_path)
    _real_profile(monkeypatch, tmp_path, port=prefs_port)

    result = bridge._start_zotero_runtime(probed)

    assert (result["method"], result["started"], result["error_code"]) == ("xvfb-run", False, "ENDPOINT_UNVERIFIED")
    popen.assert_not_called()


def test_fixed_port_helper_is_never_used_for_another_port(monkeypatch, tmp_path):
    # The helper starts its own profile on 23119; for any other probed port only the verified profile may start.
    popen = _xvfb_only(monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", _executable(tmp_path / "helper"))
    profile = _real_profile(monkeypatch, tmp_path, port=23120)
    run = Mock()
    monkeypatch.setattr(bridge.subprocess, "run", run)

    assert bridge._start_zotero_runtime(23120)["method"] == "xvfb-run"
    run.assert_not_called()
    assert popen.call_args[0][0][-1] == str(profile)

    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", None)
    assert bridge._start_zotero_runtime(23120)["error_code"] == "PROFILE_UNVERIFIED"
    run.assert_not_called()


def test_helper_serves_the_default_port_without_an_env_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", _executable(tmp_path / "helper"))
    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", None)
    monkeypatch.setattr(bridge.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0))
    assert bridge._start_zotero_runtime(23119)["method"] == "zotero-services-tmux"


def test_ambiguous_profile_port_is_unverified(monkeypatch, tmp_path):
    _xvfb_only(monkeypatch, tmp_path)
    profile = _real_profile(monkeypatch, tmp_path, port=23119)
    with open(profile / "prefs.js", "a") as prefs:
        prefs.write('user_pref("extensions.zotero.httpServer.port", 23120);\n')
    assert bridge._profile_port(profile) is None
    assert bridge._start_zotero_runtime(23119)["error_code"] == "ENDPOINT_UNVERIFIED"


def _bun_only(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "_system_binary", lambda name: None)
    bun = _executable(tmp_path / "bun")
    server = tmp_path / "repo" / "lib" / "bridge-server.ts"
    server.parent.mkdir(parents=True)
    server.write_text("// server\n")
    server.chmod(0o600)
    monkeypatch.setattr(bridge, "_BUN_CANDIDATES", (bun,))
    monkeypatch.setattr(bridge, "BRIDGE_REPO", tmp_path / "repo")
    monkeypatch.setattr(bridge, "BRIDGE_SERVER_FILE", server)
    popen = Mock()
    popen.return_value.pid = 99
    monkeypatch.setattr(bridge.subprocess, "Popen", popen)
    # subprocess.Popen is global; keep the capability probe's own worker out of it.
    monkeypatch.setattr(bridge, "pdf_validator_available", lambda: True)
    return popen


def _endpoint(port, host="127.0.0.1", scheme="http"):
    return {"scheme": scheme, "host": host, "port": port, "local": host in ("127.0.0.1", "localhost", "::1")}


def test_bun_fallback_serves_the_probed_port_not_the_default(monkeypatch, tmp_path):
    """Reviewer repro: refused 127.0.0.1:7777 with BRIDGE_PORT absent launched a bun bridge on 9870."""
    monkeypatch.delenv("BRIDGE_PORT", raising=False)
    popen = _bun_only(monkeypatch, tmp_path)

    result = bridge._start_bridge_runtime(_endpoint(7777))

    assert result["started"] is True
    env = popen.call_args.kwargs["env"]
    assert (env["BRIDGE_HOST"], env["BRIDGE_PORT"]) == ("127.0.0.1", "7777")


def test_ambient_bridge_port_never_overrides_the_probed_endpoint(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_PORT", "9870")
    popen = _bun_only(monkeypatch, tmp_path)
    bridge._start_bridge_runtime(_endpoint(7777, host="::1"))
    env = popen.call_args.kwargs["env"]
    assert (env["BRIDGE_HOST"], env["BRIDGE_PORT"]) == ("::1", "7777")


@pytest.mark.parametrize(
    "endpoint", [None, _endpoint(9870, scheme="https"), _endpoint(9870, host="bridge.example.org")]
)
def test_unverifiable_bridge_endpoint_is_declined(monkeypatch, tmp_path, endpoint):
    popen = _bun_only(monkeypatch, tmp_path)
    assert bridge._start_bridge_runtime(endpoint)["error_code"] == "ENDPOINT_UNVERIFIED"
    popen.assert_not_called()


def _systemd(monkeypatch, tmp_path, shown: bytes):
    popen = _bun_only(monkeypatch, tmp_path)
    systemctl = _executable(tmp_path / "systemctl")
    monkeypatch.setattr(bridge, "_system_binary", lambda name: systemctl if name == "systemctl" else None)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[1:4])
        if argv[2] == "show":
            return subprocess.CompletedProcess(argv, 0, stdout=shown)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(bridge.subprocess, "run", run)
    return calls, popen


def test_systemd_unit_on_another_port_is_never_started(monkeypatch, tmp_path):
    calls, popen = _systemd(
        monkeypatch, tmp_path, b"LoadState=loaded\nEnvironment=PATH=/usr/bin BRIDGE_PORT=9870\nEnvironmentFiles=\n"
    )
    result = bridge._start_bridge_runtime(_endpoint(7777))
    assert (result["method"], result["error_code"]) == ("systemctl", "ENDPOINT_UNVERIFIED")
    assert ["--user", "start", "bridge-server"] not in calls
    popen.assert_not_called()


def test_systemd_unit_serving_the_probed_endpoint_is_started(monkeypatch, tmp_path):
    calls, popen = _systemd(
        monkeypatch, tmp_path, b"LoadState=loaded\nEnvironment=PATH=/usr/bin BRIDGE_PORT=9870\nEnvironmentFiles=\n"
    )
    assert bridge._start_bridge_runtime(_endpoint(9870))["method"] == "systemctl"
    assert ["--user", "start", "bridge-server"] in calls
    popen.assert_not_called()


def test_systemd_unit_without_explicit_port_is_unverified(monkeypatch, tmp_path):
    calls, popen = _systemd(monkeypatch, tmp_path, b"LoadState=loaded\nEnvironment=PATH=/usr/bin\nEnvironmentFiles=\n")
    assert bridge._start_bridge_runtime(_endpoint(9870))["error_code"] == "ENDPOINT_UNVERIFIED"
    assert ["--user", "start", "bridge-server"] not in calls
    popen.assert_not_called()


def test_systemd_unit_with_environment_file_is_unverified(monkeypatch, tmp_path):
    calls, popen = _systemd(
        monkeypatch,
        tmp_path,
        b"LoadState=loaded\nEnvironment=\nEnvironmentFiles=/home/u/.config/bridge.env (ignore_errors=no)\n",
    )
    assert bridge._start_bridge_runtime(_endpoint(9870))["error_code"] == "ENDPOINT_UNVERIFIED"
    assert ["--user", "start", "bridge-server"] not in calls
    popen.assert_not_called()


def test_absent_systemd_unit_falls_back_to_bound_bun(monkeypatch, tmp_path):
    calls, popen = _systemd(monkeypatch, tmp_path, b"LoadState=not-found\nEnvironment=\nEnvironmentFiles=\n")
    assert bridge._start_bridge_runtime(_endpoint(7777))["method"] == "bun"
    assert popen.call_args.kwargs["env"]["BRIDGE_PORT"] == "7777"


# --- PDF acquisition capability ------------------------------------------------------


def test_runtime_reports_the_pdf_validation_capability(monkeypatch):
    monkeypatch.setattr(bridge, "_wait_for_http_json", _healthy_zotero)
    result = bridge.ensure_zotero_runtime(services=["zotero"])
    assert result["capabilities"] == {"pdf_validation": True}


def test_runtime_flags_a_missing_pdf_extra(monkeypatch):
    monkeypatch.setattr(bridge, "_wait_for_http_json", _healthy_zotero)
    monkeypatch.setattr(bridge, "pdf_validator_available", lambda: False)
    result = bridge.ensure_zotero_runtime(services=["zotero"])
    assert result["capabilities"]["pdf_validation"] is False
    assert result["capabilities"]["pdf_validation_error_code"] == "PDF_VALIDATOR_UNAVAILABLE"
    assert "[pdf]" in result["capabilities"]["remedy"]


def test_ensure_runtime_recovers_the_configured_bridge_port_end_to_end(monkeypatch, tmp_path):
    """Reviewer repro through the tool: BRIDGE_SERVER_URL on :7777 refuses, BRIDGE_PORT is unset."""
    monkeypatch.setenv("BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("BRIDGE_SERVER_URL", "http://127.0.0.1:7777")
    monkeypatch.delenv("BRIDGE_PORT", raising=False)
    monkeypatch.setattr(
        bridge,
        "_wait_for_bridge_ready",
        lambda client, t: {"healthy": False, "error_code": "BRIDGE_UNREACHABLE", "bridge_status": "unreachable"},
    )
    monkeypatch.setattr(bridge, "_tcp_state", lambda host, port: "refused")
    popen = _bun_only(monkeypatch, tmp_path)

    bridge.ensure_zotero_runtime(services=["bridge"], start_if_down=True, wait_seconds=0)

    assert popen.call_args.kwargs["env"]["BRIDGE_PORT"] == "7777"
