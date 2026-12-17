from unittest.mock import Mock

from zotero_mcp.tools import bridge


def test_ensure_zotero_runtime_reports_healthy_services(monkeypatch):
    def fake_wait(url, timeout_seconds):
        return {"healthy": True, "status_code": 200, "error": None}

    monkeypatch.setattr(bridge, "_wait_for_http_json", fake_wait)
    monkeypatch.setattr(
        bridge,
        "_wait_for_bridge_ready",
        lambda client, timeout_seconds: {"healthy": True, "status_code": None, "error": None, "error_code": None},
    )
    start_zotero = Mock()
    start_bridge = Mock()
    monkeypatch.setattr(bridge, "_start_zotero_runtime", start_zotero)
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start_bridge)

    result = bridge.ensure_zotero_runtime(wait_seconds=1)

    assert result["status"] == "ok"
    assert result["zotero"]["start"]["started"] is False
    assert result["bridge"]["start"]["started"] is False
    start_zotero.assert_not_called()
    start_bridge.assert_not_called()


def test_ensure_zotero_runtime_starts_zotero_when_api_is_down(monkeypatch):
    health_results = iter(
        [
            {"healthy": False, "status_code": None, "error": "refused"},
            {"healthy": True, "status_code": 200, "error": None},
        ]
    )

    monkeypatch.setattr(bridge, "_wait_for_http_json", lambda url, timeout_seconds: next(health_results))
    monkeypatch.setattr(
        bridge,
        "_start_zotero_runtime",
        lambda: {"method": "zotero-services-tmux", "started": True, "pid": None, "error": None},
    )

    result = bridge.ensure_zotero_runtime(services=["zotero"], wait_seconds=1)

    assert result["status"] == "ok"
    assert result["zotero"]["before"]["healthy"] is False
    assert result["zotero"]["start"]["method"] == "zotero-services-tmux"
    assert result["zotero"]["after"]["healthy"] is True


def test_ensure_zotero_runtime_starts_bridge_when_health_is_down(monkeypatch):
    health_results = iter(
        [
            {"healthy": False, "status_code": None, "error": "refused", "error_code": "BRIDGE_UNREACHABLE"},
            {"healthy": True, "status_code": None, "error": None, "error_code": None},
        ]
    )

    monkeypatch.setattr(bridge, "_wait_for_bridge_ready", lambda client, timeout_seconds: next(health_results))
    monkeypatch.setattr(
        bridge,
        "_start_bridge_runtime",
        lambda: {"method": "systemctl", "started": True, "pid": None, "error": None},
    )

    result = bridge.ensure_zotero_runtime(services=["bridge"], wait_seconds=1)

    assert result["status"] == "ok"
    assert result["bridge"]["before"]["healthy"] is False
    assert result["bridge"]["start"]["method"] == "systemctl"
    assert result["bridge"]["after"]["healthy"] is True


def test_ensure_zotero_runtime_rejects_unknown_service():
    result = bridge.ensure_zotero_runtime(services=["zotero", "unknown"])

    assert result["status"] == "error"
    assert "unknown" in result["error"]


def test_check_bridge_health_reports_unconfigured_bridge_without_request(monkeypatch):
    # conftest clears every bridge env var, so the client has no token or URL.
    get = Mock()
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)

    result = bridge.check_bridge_health()

    assert result["status"] == "unavailable"
    assert result["available"] is False
    assert result["bridge_status"] == "not_configured"
    get.assert_not_called()


def test_ensure_zotero_runtime_fallback_needs_explicit_real_profile(monkeypatch):
    monkeypatch.setattr(bridge, "ZOTERO_SERVICES_HELPER", bridge.Path("/nonexistent/zotero-services-tmux"))
    monkeypatch.setattr(bridge, "ZOTERO_REAL_PROFILE", None)
    monkeypatch.setattr(bridge.shutil, "which", lambda name: "/usr/bin/" + name)
    popen = Mock()
    monkeypatch.setattr(bridge.subprocess, "Popen", popen)

    result = bridge._start_zotero_runtime()

    assert result["method"] == "xvfb-run"
    assert result["started"] is False
    popen.assert_not_called()


def test_ensure_zotero_runtime_probes_bridge_readiness_with_the_caller_token(monkeypatch):
    monkeypatch.setenv("BRIDGE_TOKEN", "t" * 40)
    response = Mock(status_code=200, headers={"content-type": "application/json"})
    response.json.return_value = {
        "contract_version": "2.0.0",
        "service": "pkb-browser-bridge",
        "status": "ready",
        "capabilities": {},
        "sessions": {"configured": 0, "ready": 0},
    }
    get = Mock(return_value=response)
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)
    start_bridge = Mock()
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start_bridge)

    bridge.ensure_zotero_runtime(services=["bridge"], wait_seconds=0)

    url = get.call_args[0][0]
    assert url.endswith("/bridge/health/ready")
    assert get.call_args[1]["headers"]["Authorization"] == "Bearer " + "t" * 40


def test_ensure_zotero_runtime_does_not_restart_a_misconfigured_bridge(monkeypatch):
    # No token or URL is configured (conftest clears them): restarting cannot help.
    get = Mock()
    monkeypatch.setattr("zotero_mcp.acquisition.bridge_client.httpx.get", get)
    start_bridge = Mock()
    monkeypatch.setattr(bridge, "_start_bridge_runtime", start_bridge)

    result = bridge.ensure_zotero_runtime(services=["bridge"], wait_seconds=0)

    assert result["status"] == "degraded"
    assert result["bridge"]["before"]["error_code"] == "BRIDGE_NOT_CONFIGURED"
    start_bridge.assert_not_called()
    get.assert_not_called()
