"""merge_duplicates never trashes the keeper, authenticates its PATCH and reports partial merges."""

import asyncio
import json

import pytest
from conftest import _FakeResponse
from test_duplicates import FakeZoteroForDuplicates, _make_item

from zotero_mcp import server


class AsyncCtx:
    """Mirrors FastMCP's Context: notification methods are coroutines that must be awaited."""

    def __init__(self):
        self.delivered = []

    async def info(self, message, **kwargs):
        self.delivered.append(("info", message))

    async def warning(self, message, **kwargs):
        self.delivered.append(("warning", message))

    async def error(self, message, **kwargs):
        self.delivered.append(("error", message))


def _fake(monkeypatch, *keys):
    fake = FakeZoteroForDuplicates()
    fake._items = [_make_item(key, f"Item {key}", version=i + 1) for i, key in enumerate(keys)]
    fake._children = {key: [] for key in keys}
    monkeypatch.setattr("zotero_mcp.tools._helpers._get_write_client", lambda ctx: (fake, fake))
    return fake


def _merge(keeper, duplicates, ctx=None):
    result = server.merge_duplicates(keeper, duplicates, confirm=True, ctx=ctx or AsyncCtx())
    return asyncio.run(result) if asyncio.iscoroutine(result) else result


def _trashed(fake):
    return [call["url"].rsplit("/", 1)[-1] for call in fake.client.patch_calls]


@pytest.mark.parametrize(
    "duplicates",
    [["KEEP", "DUP1", "KEEP"], ["DUP1", "KEEP", "KEEP"], [" KEEP ", "DUP1", "DUP1 "], "KEEP, DUP1, KEEP"],
)
def test_repeated_keeper_is_never_trashed(monkeypatch, duplicates):
    fake = _fake(monkeypatch, "KEEP", "DUP1")
    result = _merge("KEEP", duplicates)
    assert _trashed(fake) == ["DUP1"]
    assert "Merge complete" in result
    assert "`KEEP`" not in result.split("Duplicates trashed:")[1]


def test_keeper_identity_is_rechecked_right_before_trash(monkeypatch):
    fake = _fake(monkeypatch, "KEEP", "DUP1")
    real_item = fake.item
    calls = {"DUP1": 0}

    def item(key):
        if key == "DUP1":
            calls["DUP1"] += 1
            if calls["DUP1"] > 1:  # at trash time the API answers with the keeper
                return real_item("KEEP")
        return real_item(key)

    fake.item = item
    result = _merge("KEEP", ["DUP1"])
    assert fake.client.patch_calls == []
    assert "Merge partially completed" in result and "refused" in result


def test_trash_patch_carries_pyzotero_auth_and_version(monkeypatch):
    fake = _fake(monkeypatch, "KEEP", "DUP1")
    _merge("KEEP", ["DUP1"])
    (call,) = fake.client.patch_calls
    assert call["headers"]["Zotero-API-Key"] == "fake-api-key"
    assert call["headers"]["If-Unmodified-Since-Version"] == "2"
    assert json.loads(call["content"]) == {"deleted": 1}


def test_failed_trash_is_reported_as_partial_and_warning_is_delivered(monkeypatch):
    fake = _fake(monkeypatch, "KEEP", "DUP1", "DUP2")
    statuses = iter([403, 204])
    real_patch = fake.client.patch

    def patch(**kwargs):
        real_patch(**kwargs)
        return _FakeResponse(next(statuses))

    fake.client.patch = patch
    ctx = AsyncCtx()
    result = _merge("KEEP", ["DUP1", "DUP2"], ctx)

    assert result.startswith("Merge partially completed")
    assert "DUP1 (HTTP 403)" in result
    assert "`DUP2`" in result
    assert ("warning", "Failed to trash DUP1: HTTP 403") in ctx.delivered


def test_keeper_warning_is_delivered_through_async_context(monkeypatch):
    _fake(monkeypatch, "KEEP", "DUP1")
    ctx = AsyncCtx()
    _merge("KEEP", ["KEEP", "DUP1"], ctx)
    assert ("warning", "Keeper key 'KEEP' was in duplicate list — removed.") in ctx.delivered


def test_notice_delivery_failure_never_replaces_the_merge_result(monkeypatch):
    fake = _fake(monkeypatch, "KEEP", "DUP1")

    class BrokenCtx(AsyncCtx):
        async def info(self, message, **kwargs):
            raise RuntimeError("client went away")

    result = _merge("KEEP", ["DUP1"], BrokenCtx())
    assert _trashed(fake) == ["DUP1"]
    assert result.startswith("Merge complete")


def _api_style(fake):
    """Like Pyzotero's Zotero.item(), resolve keys case-insensitively (keys are uppercased)."""
    real_item, real_children = fake.item, fake.children
    fake.item = lambda key: real_item(key.upper())
    fake.children = lambda key, **kw: real_children(key.upper(), **kw)
    return fake


@pytest.mark.parametrize(
    "keeper, duplicates",
    [("keep1234", ["KEEP1234"]), ("KEEP1234", ["keep1234", "DUP01234"]), (" keep1234", ["Keep1234 ", "dup01234"])],
)
def test_keeper_in_other_case_is_never_trashed(monkeypatch, keeper, duplicates):
    """Reviewer repro: keeper 'keep1234' and duplicate 'KEEP1234' are the same Zotero item."""
    fake = _api_style(_fake(monkeypatch, "KEEP1234", "DUP01234"))
    result = _merge(keeper, duplicates)
    assert "KEEP1234" not in _trashed(fake)
    assert "`KEEP1234`" not in result.split("Duplicates trashed:")[-1]


def test_lowercase_duplicate_is_trashed_under_its_canonical_key(monkeypatch):
    fake = _api_style(_fake(monkeypatch, "KEEP1234", "DUP01234"))
    result = _merge("keep1234", ["dup01234"])
    assert _trashed(fake) == ["DUP01234"]
    assert result.startswith("Merge complete")


def test_duplicate_resolving_to_the_keeper_stops_before_any_write(monkeypatch):
    fake = _fake(monkeypatch, "KEEP1234", "DUP01234")
    real_item = fake.item
    fake.item = lambda key: real_item("KEEP1234")  # the API answers every lookup with the keeper
    result = _merge("KEEP1234", ["DUP01234"])
    assert result.startswith("Error:")
    assert fake.client.patch_calls == [] and fake.update_calls == []
