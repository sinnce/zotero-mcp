import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from conftest import make_pdf

from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient
from zotero_mcp.acquisition.bridge_client import (
    BRIDGE_RESPONSE_INVALID,
    BridgeClient,
    BridgeDownloadRequest,
)
from zotero_mcp.acquisition.bridge_ownership import (
    BridgeOwnershipError,
    BridgeOwnershipStore,
)
from zotero_mcp.acquisition.bridge_requests import load_or_create_request
from zotero_mcp.acquisition.config import AcquisitionConfig, InstitutionalConfig
from zotero_mcp.acquisition.types import AccessLocation, AccessResolution, IngestResult

JOB = "11111111-1111-4111-8111-111111111110"
REQUEST = "11111111-1111-4111-8111-111111111111"
TRANSFER = "22222222-2222-4222-8222-222222222222"
DOI = "10.5555/pkb46"
URL = "https://fixture.example/p.pdf"
PDF = make_pdf("verified bridge fixture")
BASE = "http://127.0.0.1:43210"


def acknowledgement(request=REQUEST, transfer=TRANSFER, outcome="accepted", already=False):
    return dict(
        contract_version="2.0.0",
        request_id=request,
        transfer_id=transfer,
        status="acknowledged",
        outcome=outcome,
        already_acknowledged=already,
    )


def test_ack_closed_correlated_wire(monkeypatch):
    response = acknowledgement()

    def post(url, *, json, headers, timeout):
        assert url == BASE + "/bridge/transfers/" + TRANSFER + "/ack"
        assert json == {"contract_version": "2.0.0", "request_id": REQUEST, "outcome": "accepted"}
        assert headers.get("Authorization") and timeout > 0
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx, "post", post)
    client = BridgeClient(BASE, "f" * 32)
    assert client.ack(REQUEST, TRANSFER, "accepted").already_acknowledged is False
    response["already_acknowledged"] = True
    assert client.ack(REQUEST, TRANSFER, "accepted").already_acknowledged is True
    for change in (
        {"request_id": TRANSFER},
        {"transfer_id": REQUEST},
        {"outcome": "rejected"},
        {"extra": 1},
        {"already_acknowledged": 1},
        {"status": "complete"},
        {"contract_version": "1.0.0"},
    ):
        response = acknowledgement() | change
        assert client.ack(REQUEST, TRANSFER, "accepted").error_code == BRIDGE_RESPONSE_INVALID


@pytest.mark.parametrize("outcome", ["accepted", "rejected"])
def test_ack_static_errors_and_validation(monkeypatch, outcome):
    post = Mock(
        return_value=httpx.Response(
            409,
            json={
                "contract_version": "2.0.0",
                "request_id": REQUEST,
                "status": "failed",
                "auth_state": "unchecked",
                "error_code": "ACK_CONFLICT",
                "message": "Transfer acknowledgement conflicts.",
            },
        )
    )
    monkeypatch.setattr(httpx, "post", post)
    client = BridgeClient(BASE, "f" * 32)
    assert client.ack(REQUEST, TRANSFER, outcome).error_code == "ACK_CONFLICT"
    assert client.ack(REQUEST, "../wrong", outcome).error_code == "INVALID_REQUEST"
    assert post.call_count == 1


@pytest.fixture
def store(tmp_path):
    producer, owner = tmp_path / "producer", tmp_path / "owner"
    for folder in (producer, owner, producer / "stage"):
        folder.mkdir(mode=0o700)
    for name, sql in [
        ("transfer-gate-v1.sqlite3", "CREATE TABLE gate_v1(id INTEGER PRIMARY KEY); INSERT INTO gate_v1 VALUES(1);"),
        (
            "transfers-v1.sqlite3",
            "CREATE TABLE transfers(profile_id,request_id,transfer_id,state,stage_name,sha256,size_bytes,expires_at,policy_sha256);"
            "CREATE VIEW transfer_adoption_v1 AS SELECT * FROM transfers;",
        ),
    ]:
        path = producer / name
        with sqlite3.connect(path) as db:
            db.executescript(sql)
        path.chmod(0o600)
    return BridgeOwnershipStore(producer, owner, "synthetic", "test-owner", policy_sha256="a" * 64)


def test_defaulted_and_explicit_request_fingerprints_and_conflict(store):
    args = dict(
        doi=DOI,
        candidate_url=URL,
        session_name="synthetic",
        request_id=REQUEST,
        allowed_domains=["fixture.example", "mirror.example"],
    )
    first = load_or_create_request(store, JOB, BridgeDownloadRequest(**args))
    again = load_or_create_request(
        store,
        JOB,
        BridgeDownloadRequest(**(args | {"request_id": TRANSFER}), expected_artifact="pdf", timeout_ms=60000),
    )
    assert first.request_id == again.request_id == REQUEST
    saved = json.loads((store.owner_root / "requests" / (JOB + ".json")).read_bytes())
    assert saved["request_sha256"] == "90c1a32acfaa79eb1afe0bebf770ed40b5022ec84b173ebde40592180a820e27"
    with pytest.raises(BridgeOwnershipError) as exc:
        load_or_create_request(store, JOB, BridgeDownloadRequest(**(args | {"doi": "10.5555/changed"})))
    assert exc.value.code == "INVALID_REQUEST"


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_ingest", [False, True])
@pytest.mark.parametrize("direct_paywall", [False, True])
async def test_acquire_tool_recovers_exact_owned_job_before_resolver_after_lost_ack(
    store, monkeypatch, auto_ingest, direct_paywall, request
):
    from importlib import import_module

    tool = import_module("zotero_mcp.tools.acquire_paper")

    config = AcquisitionConfig(
        institutional_access=InstitutionalConfig(
            enabled=direct_paywall, provider="libproxy", libproxy_base_url="https://fixture.example"
        )
    )
    monkeypatch.setattr(tool, "load_acquisition_config", lambda: config)
    for name, val in {
        "PRODUCER_ROOT": store.producer_root,
        "OWNER_ROOT": store.owner_root,
        "PROFILE_ID": store.profile_id,
        "OWNER_STORE_ID": store.owner_store_id,
        "POLICY_SHA256": store.policy_sha256,
    }.items():
        monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_" + name, str(val))
    location = AccessLocation(
        url=URL,
        access_method="institutional",
        resolver_name="institutional",
        requires_session=direct_paywall,
        session_kind="libproxy" if direct_paywall else None,
    )
    resolver = AsyncMock(return_value=AccessResolution("doi", DOI, [location], location, {"title": "Synthetic paper"}))
    monkeypatch.setattr(tool, "resolve_access", resolver)
    monkeypatch.setattr(tool, "ArtifactDownloader", Mock(side_effect=AssertionError("unexpected direct download")))
    ingest = Mock(return_value=IngestResult(item_key="fixture-item", attachment_status="stored"))
    monkeypatch.setattr(tool, "_run_auto_ingest", ingest)
    json_module = json
    saved = {}
    calls = []

    def post(url, *, json, **kwargs):
        if url == "/bridge/download":
            if direct_paywall and json["candidate_url"] == "https://doi.org/" + DOI:
                assert not calls
                calls.append("publisher-paywall")
                return httpx.Response(
                    403,
                    json={
                        "contract_version": "2.0.0",
                        "request_id": json["request_id"],
                        "status": "failed",
                        "auth_state": "unchecked",
                        "error_code": "ACCESS_DENIED",
                        "message": "Destination denied access.",
                    },
                )
            assert calls == (["publisher-paywall"] if direct_paywall else [])
            calls.append("download")
            req = json["request_id"]
            job = store.owner_root / "requests" / (JOB + ".json")
            assert json_module.loads(job.read_bytes())["request_id"] == req
            expires = (
                (datetime.now(timezone.utc) + timedelta(minutes=15))
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
            file = store.producer_root / "stage" / (TRANSFER + ".pdf")
            file.write_bytes(PDF)
            file.chmod(0o600)
            digest = hashlib.sha256(PDF).hexdigest()
            with sqlite3.connect(store.producer_root / "transfers-v1.sqlite3") as db:
                db.execute(
                    "INSERT INTO transfers VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        store.profile_id,
                        req,
                        TRANSFER,
                        "staged",
                        file.name,
                        digest,
                        len(PDF),
                        expires,
                        store.policy_sha256,
                    ),
                )
            saved.update(request=req, stage=file)
            return httpx.Response(
                200,
                json={
                    "contract_version": "2.0.0",
                    "status": "complete",
                    "auth_state": "ready",
                    "request_id": req,
                    "transfer_id": TRANSFER,
                    "file_path": str(file),
                    "sha256": digest,
                    "size_bytes": len(PDF),
                    "content_type": "application/pdf",
                    "final_url": URL,
                    "expires_at": expires,
                    "ack_required": True,
                    "error_code": None,
                },
            )
        assert url == "/bridge/transfers/" + TRANSFER + "/ack" and json["request_id"] == saved["request"]
        receipt = store.owner_root / "receipts" / (TRANSFER + ".json")
        owned = store.owner_root / "objects" / (TRANSFER + ".pdf")
        assert receipt.exists() and owned.read_bytes() == PDF
        calls.append("ack")
        if calls.count("ack") == 1:
            with sqlite3.connect(store.producer_root / "transfers-v1.sqlite3") as db:
                db.execute("UPDATE transfers SET state='accepted' WHERE transfer_id=?", (TRANSFER,))
            raise httpx.RemoteProtocolError("fixture disconnected")
        return httpx.Response(200, json=acknowledgement(saved["request"], already=True))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            assert length <= 4096 and self.headers.get("Authorization")
            try:
                response = post(self.path, json=json.loads(self.rfile.read(length)))
            except httpx.RemoteProtocolError:
                self.close_connection = True
                return  # The accepted response never reaches the ordinary HTTP client.
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def close():
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    request.addfinalizer(close)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    fixture_base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(tool, "BridgeClient", lambda: AsyncBridgeClient(fixture_base, auth_token="f" * 32))

    async def run(identifier=DOI, session="synthetic", ingest_opt=auto_ingest):
        return await tool.acquire_paper(identifier, session_name=session, auto_ingest=ingest_opt, bridge_job_id=JOB)

    assert (await run())["error_code"] == "BRIDGE_UNREACHABLE"
    ingest.assert_not_called()
    saved["stage"].unlink()
    resolver.side_effect = AssertionError("resolver called on replay")
    for kwargs in ({"identifier": "10.5555/different"}, {"session": "different"}, {"ingest_opt": not auto_ingest}):
        assert (await run(**kwargs))["error_code"] == "INVALID_REQUEST"
    first_calls = (["publisher-paywall"] if direct_paywall else []) + ["download", "ack"]
    assert calls == first_calls
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_POLICY_SHA256", "b" * 64)
    assert (await run())["error_code"] == "INVALID_REQUEST"
    monkeypatch.setenv("ZOTERO_BRIDGE_TRANSFER_POLICY_SHA256", store.policy_sha256)
    with sqlite3.connect(store.producer_root / "transfers-v1.sqlite3") as db:
        db.execute("UPDATE transfers SET policy_sha256=?", ("c" * 64,))
    assert (await run())["error_code"] == "INVALID_REQUEST"
    assert calls == first_calls
    with sqlite3.connect(store.producer_root / "transfers-v1.sqlite3") as db:
        db.execute("UPDATE transfers SET policy_sha256=?", (store.policy_sha256,))
    recovered = await run()
    assert recovered["status"] == "complete" and Path(recovered["file_path"]).read_bytes() == PDF
    assert resolver.await_count == 1 and calls == first_calls + ["ack"]
    if auto_ingest:
        assert recovered["zotero_item_key"] == "fixture-item"
        assert ingest.call_args.args[1].metadata == {"title": "Synthetic paper"}
    else:
        ingest.assert_not_called()
