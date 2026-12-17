"""Opt-in local transfer coordination at the Python bridge boundary."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from .async_bridge_client import AsyncBridgeClient
from .bridge_client import (
    BRIDGE_RESPONSE_INVALID,
    BridgeDownloadRequest,
    BridgeDownloadResult,
)
from .bridge_ownership import BridgeOwnershipError, BridgeOwnershipStore, OwnedReceipt
from .bridge_requests import acquisition_binding, load_or_create_request

# SSH transfer mode serves only the enrolled verified-institutional path.
SSH_ROUTE_INSTITUTIONAL_ONLY = "SSH_ROUTE_INSTITUTIONAL_ONLY"


def transfer_mode() -> str:
    """``local`` (same-host producer, HTTP bridge) or ``ssh`` (Mac producer over SSH)."""
    mode = os.environ.get("ZOTERO_BRIDGE_TRANSFER_MODE", "local") or "local"
    if mode not in ("local", "ssh"):
        raise BridgeOwnershipError("INVALID_REQUEST")
    return mode


class VerifiedBridgeAcquisition:
    def __init__(self, bridge: AsyncBridgeClient, store: BridgeOwnershipStore):
        self.bridge = bridge
        self.store = store

    @classmethod
    def from_environment(cls, bridge: AsyncBridgeClient, *, allow_ssh: bool = False) -> VerifiedBridgeAcquisition:
        # Invoked only for an explicitly requested durable bridge job.
        mode = transfer_mode()
        if mode == "ssh":
            # Only the enrolled verified-institutional path opts in: the generic
            # durable path has no operator host gate, DOI preflight or identity check.
            if not allow_ssh:
                raise BridgeOwnershipError(SSH_ROUTE_INSTITUTIONAL_ONLY)
            # The producer runs on another host: no local producer root, and the
            # bridge is the SSH transport, never the local HTTP client.
            from .remote_ownership import RemoteOwnershipStore
            from .ssh_bridge_client import SshBridge, SshTransport

            keys = ("OWNER_ROOT", "PROFILE_ID", "OWNER_STORE_ID", "POLICY_SHA256")
            values = [os.environ.get("ZOTERO_BRIDGE_TRANSFER_" + key, "") for key in keys]
            if not all(values) or not re.fullmatch(r"[0-9a-f]{64}", values[3]):
                raise BridgeOwnershipError("INVALID_REQUEST")
            transport = SshTransport.from_environment()
            store = RemoteOwnershipStore(
                Path(values[0]),
                values[1],
                values[2],
                policy_sha256=values[3],
                fetch=transport.fetch,
                fetch_deadline=transport.config.fetch_deadline + 5,
            )
            return cls(SshBridge(transport, store), store)  # type: ignore[arg-type]
        keys = ("PRODUCER_ROOT", "OWNER_ROOT", "PROFILE_ID", "OWNER_STORE_ID", "POLICY_SHA256")
        values = [os.environ.get("ZOTERO_BRIDGE_TRANSFER_" + key, "") for key in keys]
        if not all(values) or not re.fullmatch(r"[0-9a-f]{64}", values[4]):
            raise BridgeOwnershipError("INVALID_REQUEST")
        store = BridgeOwnershipStore(Path(values[0]), Path(values[1]), values[2], values[3], policy_sha256=values[4])
        return cls(bridge, store)

    async def resume_tool(
        self, identity: dict, auto_ingest: bool
    ) -> tuple[BridgeDownloadResult, str, dict | None, dict | None] | None:
        job = await asyncio.to_thread(acquisition_binding, self.store, identity["job_id"], identity)
        if job is None:
            return None
        if (job["ingest"] is not None) != auto_ingest:
            raise BridgeOwnershipError("STORAGE_FAILURE")
        owned = []
        for candidate in job["candidates"]:
            receipt = await asyncio.to_thread(self.store.resume_if_admitted, candidate["request_id"])
            if receipt is not None:
                owned.append((candidate["role"], receipt))
        if not owned:
            return None
        if len(owned) != 1:
            raise BridgeOwnershipError("STORAGE_FAILURE")
        role, receipt = owned[0]
        return await self._acknowledge(receipt), role, job["ingest"], job.get("selected")

    async def acquire(self, job_id: str, request: BridgeDownloadRequest) -> BridgeDownloadResult:
        try:
            pinned = await asyncio.to_thread(load_or_create_request, self.store, job_id, request)
            assert pinned is not None
            receipt = await asyncio.to_thread(self.store.resume_if_admitted, pinned.request_id)
            if receipt is None:
                result = await self.bridge.download(pinned)
                if result.status != "complete":
                    return result
                receipt = await asyncio.to_thread(self.store.adopt, result)
            return await self._acknowledge(receipt)
        except BridgeOwnershipError as exc:
            return BridgeDownloadResult("failed", "unchecked", error_code=exc.code)

    async def _acknowledge(self, receipt: OwnedReceipt) -> BridgeDownloadResult:
        ack = await self.bridge.ack(receipt.request_id, receipt.transfer_id, "accepted")
        if ack.status != "acknowledged":
            return BridgeDownloadResult("failed", "unchecked", error_code=ack.error_code or BRIDGE_RESPONSE_INVALID)
        return BridgeDownloadResult(
            "complete",
            "ready",
            file_path=str(receipt.object_path),
            request_id=receipt.request_id,
            transfer_id=receipt.transfer_id,
            sha256=receipt.sha256,
            size_bytes=receipt.size_bytes,
            content_type="application/pdf",
        )
