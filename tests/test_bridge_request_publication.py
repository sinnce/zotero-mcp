"""Real process interruption at the create-once publication boundary."""

import json
import multiprocessing
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from zotero_mcp.acquisition.bridge_client import BridgeDownloadRequest
from zotero_mcp.acquisition.bridge_ownership import (
    BridgeOwnershipError,
    BridgeOwnershipStore,
)
from zotero_mcp.acquisition.bridge_requests import (
    acquisition_binding,
    bind_candidates,
    load_or_create_request,
    tool_job_identity,
)

JOB = "11111111-1111-4111-8111-111111111110"
FIRST = "11111111-1111-4111-8111-111111111111"
NEXT = "22222222-2222-4222-8222-222222222222"
DOI = "10.5555/fixture"
URL = "https://fixture.example/p.pdf"


def owner(root):
    return BridgeOwnershipStore(root / "producer", root / "owner", "fixture", "test-owner", policy_sha256="a" * 64)


def publish(root, kind, request_id=FIRST, doi=DOI):
    store = owner(root)
    req = BridgeDownloadRequest(doi, URL, "synthetic", request_id=request_id)
    if kind == "request":
        return load_or_create_request(store, JOB, req).request_id
    identity = tool_job_identity(store, JOB, doi, "synthetic", False, False)
    return bind_candidates(store, identity, [(req, JOB, "institutional", "")], None)["candidates"][0]["request_id"]


def crash(root, kind, cut):
    real_link, real_open, real_fdopen = os.link, os.open, os.fdopen
    target = JOB + (".json" if kind == "request" else ".acquisition.json")

    def at_link(src, dst, **kwargs):
        if dst == target and cut == "before":
            os.kill(os.getpid(), signal.SIGKILL)
        result = real_link(src, dst, **kwargs)
        if dst == target and cut == "after":
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    part = "." + target + ".part"

    def at_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if path == part and flags & os.O_CREAT and cut == "empty":
            os.kill(os.getpid(), signal.SIGKILL)
        return fd

    @contextmanager
    def at_fdopen(fd, *args, **kwargs):
        with real_fdopen(fd, *args, **kwargs) as handle:
            path = root / "owner" / "requests" / part
            if cut == "partial" and args == ("r+b",) and path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
                write = handle.write

                def interrupted(data):
                    # Persist part of the original random request identifier, then kill its process.
                    offset = data.index(FIRST.encode()) + 12
                    write(data[:offset])
                    handle.flush()
                    os.fsync(fd)
                    os.kill(os.getpid(), signal.SIGKILL)

                handle.write = interrupted
            yield handle

    with patch("os.link", side_effect=at_link), patch("os.open", side_effect=at_open), patch("os.fdopen", at_fdopen):
        publish(root, kind)


def racer(root, kind, rid, doi, barrier, results):
    barrier.wait(timeout=10)
    try:
        results.put(("ok", publish(root, kind, rid, doi)))
    except BridgeOwnershipError as exc:
        results.put(("error", exc.code))


@pytest.fixture
def root(tmp_path):
    for name in ("owner", "producer"):
        (tmp_path / name).mkdir(mode=0o700)
    with owner(tmp_path).requests_directory():
        pass
    return tmp_path


@pytest.mark.parametrize("kind", ["request", "acquisition"])
@pytest.mark.parametrize("cut", ["empty", "partial", "before", "after"])
def test_sigkill_and_replay_clean_exact_record(root, kind, cut):
    directory = root / "owner" / "requests"
    sentinel = directory / "unrelated.part"
    sentinel.write_bytes(b"other job")
    sentinel_id = sentinel.stat().st_ino
    primary = JOB + ".json"
    final = primary if kind == "request" else JOB + ".acquisition.json"
    partial = "." + final + ".part"
    process = multiprocessing.get_context("spawn").Process(target=crash, args=(root, kind, cut))
    process.start()
    process.join(15)
    assert process.exitcode == -signal.SIGKILL
    assert (directory / partial).is_file()
    assert (directory / final).exists() is (cut == "after")
    if cut == "after":
        assert os.path.samefile(directory / partial, directory / final)
    original_bytes = (directory / partial).read_bytes()
    incomplete = cut in ("empty", "partial")
    if incomplete and kind == "acquisition":
        # The ordinary MCP tool runs this read-before-propose check before invoking a resolver.
        existing = acquisition_binding(
            owner(root), JOB, tool_job_identity(owner(root), JOB, DOI, "synthetic", False, False)
        )
        assert existing is None
        assert not (directory / partial).exists()
    winning_id = NEXT if incomplete and kind == "request" else FIRST
    assert publish(root, kind, NEXT) == winning_id
    assert publish(root, kind, NEXT) == winning_id
    expected = {primary, final, sentinel.name}
    assert {entry.name for entry in directory.iterdir()} == expected
    if not incomplete:
        assert (directory / final).read_bytes() == original_bytes
    assert (directory / final).stat().st_nlink == 1
    assert sentinel.read_bytes() == b"other job" and sentinel.stat().st_ino == sentinel_id


@pytest.mark.parametrize("kind", ["request", "acquisition"])
@pytest.mark.parametrize("same_input", [False, True])
def test_two_publishers_retain_one_winner(root, kind, same_input):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    results = ctx.Queue()
    jobs = [(FIRST, DOI), (NEXT, DOI if same_input else "10.5555/other")]
    workers = [ctx.Process(target=racer, args=(root, kind, rid, doi, barrier, results)) for rid, doi in jobs]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(15)
        assert worker.exitcode == 0
    answers = [results.get(timeout=2) for _ in workers]
    directory = root / "owner" / "requests"
    saved = json.loads((directory / (JOB + ".json")).read_bytes())
    winner = ("ok", saved["request_id"])
    assert answers.count(winner) == (2 if same_input else 1)
    assert answers.count(("error", "INVALID_REQUEST")) == (0 if same_input else 1)
    assert not list(directory.glob("*.part"))


def test_unrelated_partial_at_managed_name_preserved(root):
    directory = root / "owner" / "requests"
    partial = directory / ("." + JOB + ".json.part")
    partial.write_bytes(b"unrelated, noncanonical")
    partial.chmod(0o600)
    with pytest.raises(BridgeOwnershipError) as error:
        publish(root, "request")
    assert error.value.code == "STORAGE_FAILURE"
    assert partial.read_bytes() == b"unrelated, noncanonical" and not (directory / (JOB + ".json")).exists()


def test_optional_posix_store_stays_off_ordinary_import_path():
    # A new interpreter keeps the test independent of previously loaded test modules.
    probe = """
import asyncio, sys
from unittest.mock import AsyncMock, Mock
from zotero_mcp import _app
sys.modules['fcntl'] = None
from zotero_mcp.tools import acquire_paper as tool
from zotero_mcp.acquisition.config import AcquisitionConfig
assert 'zotero_mcp.acquisition.bridge_ownership' not in sys.modules
assert 'zotero_mcp.acquisition.bridge_requests' not in sys.modules
assert 'zotero_mcp.acquisition.verified_bridge' not in sys.modules
tool.load_acquisition_config = AcquisitionConfig
from zotero_mcp.acquisition.types import AccessLocation, AccessResolution
from zotero_mcp.acquisition.bridge_client import BridgeDownloadResult, BridgeHealthResult
loc = AccessLocation('https://fixture.example/p.pdf','institutional',resolver_name='institutional')
tool.resolve_access = AsyncMock(return_value=AccessResolution('doi','10.5555/fixture',[loc],loc))
bridge = Mock(configured=True, health=AsyncMock(return_value=BridgeHealthResult(True, '', 'ready', '')),
              download=AsyncMock(return_value=BridgeDownloadResult('failed','unchecked',error_code='NO_PDF')))
tool.BridgeClient = lambda: bridge
assert asyncio.run(tool.acquire_paper('10.5555/fixture',session_name='synthetic'))['error_code'] == 'NO_PDF'
assert bridge.download.await_count == 1 and 'zotero_mcp.acquisition.bridge_ownership' not in sys.modules
tool.resolve_access = Mock(side_effect=AssertionError('unsupported durable transfer reached resolver'))
result = asyncio.run(tool.acquire_paper('10.5555/fixture', session_name='synthetic',
                       bridge_job_id='11111111-1111-4111-8111-111111111110'))
assert result['error_code'] == 'CAPABILITY_UNAVAILABLE'
"""
    subprocess.run([sys.executable, "-c", probe], timeout=15, check=True)
