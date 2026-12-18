"""Child process for the offline SSH E2E: one verified institutional acquisition.

Usage: run_flow.py <json-args>. Prints one JSON result line. ``E2E_KILL`` names a
client-side kill point at which this process SIGKILLs itself once (marker file
``E2E_KILL_MARKER``), like a crashed MCP server: no ``finally`` runs.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_zotero import FakeZotero  # noqa: E402

from zotero_mcp.acquisition import ssh_bridge_client, verified_institutional  # noqa: E402
from zotero_mcp.acquisition.async_bridge_client import AsyncBridgeClient  # noqa: E402
from zotero_mcp.acquisition.config import AcquisitionConfig, InstitutionalConfig  # noqa: E402


def _die_once(point):
    marker = Path(os.environ["E2E_KILL_MARKER"])
    if os.environ.get("E2E_KILL") == point and not marker.exists():
        marker.write_text(point)
        os.kill(os.getpid(), signal.SIGKILL)


def _install_kill_points():
    original_fetch = ssh_bridge_client.SshTransport.fetch
    original_ack = ssh_bridge_client.SshTransport.ack

    def fetch(self, row, write, deadline_s=None):
        def partial_write(chunk):
            write(chunk)
            _die_once("mid_fetch")  # R2: killed after the first block reached partial/

        return original_fetch(self, row, partial_write, deadline_s)

    def ack(self, *args):
        _die_once("before_ack")  # R4: verdict recorded, ACK never sent
        return original_ack(self, *args)

    ssh_bridge_client.SshTransport.fetch = fetch
    ssh_bridge_client.SshTransport.ack = ack

    # "link:<when>:<record>": SIGKILL on one side of the os.link that publishes
    # an owner record; link:after:receipt is R3 (receipt published, nothing after).
    kill = os.environ.get("E2E_KILL", "")
    if kill.startswith("link:"):
        _, when, record = kill.split(":")
        real_link = os.link

        def link(src, dst, **kwargs):
            hit = isinstance(src, str) and src.endswith(f".{record}.part")
            if hit and when == "before":
                _die_once(kill)
            real_link(src, dst, **kwargs)
            if hit and when == "after":
                _die_once(kill)

        os.link = link
    offset = float(os.environ.get("E2E_CLOCK_OFFSET_S", "0"))
    if offset:
        real = verified_institutional._utcnow
        verified_institutional._utcnow = lambda: real() + timedelta(seconds=offset)


def main():
    args = json.loads(sys.argv[1])
    _install_kill_points()
    zot = FakeZotero(
        Path(os.environ["FAKE_ZOTERO_STATE"]),
        kill=os.environ.get("E2E_KILL", "").removeprefix("zotero:") or None,
        kill_marker=Path(os.environ["E2E_KILL_MARKER"]),
    )
    config = AcquisitionConfig(auto_ingest=True, institutional_access=InstitutionalConfig(enabled=True))
    result = asyncio.run(
        verified_institutional.acquire_verified_institutional(
            args["doi"],
            args["session"],
            args["job_id"],
            args.get("ingest", True),
            config,
            AsyncBridgeClient(),
            zotero=lambda: (zot, zot),
        )
    )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
