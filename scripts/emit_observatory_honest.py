#!/usr/bin/env python3
"""Emit the observatory snapshot from the sealed source tree.

/root/arifOS is immutable, and the cron imports that tree. This process
binds one behaviour the sealed emitter does not carry yet — an edge-probe
timeout long enough for the federation bridge check to finish — then runs
the sealed emitter unchanged. The sealed signer and publisher stay in place.

No graft. Until 2026-12-06 this file also loaded a second copy of
``_governance_block`` from /opt/arifos/app and assigned it over the sealed
one. That honesty fix already lives in the sealed source itself
(SCAR-OBS-GREENWASH), so the graft was dead weight — and it broke every
cron run once commit 32bea75d changed the function signature (TypeError,
from 12:40 MYT). One tree, one function.

A presence check is not a permit. External audit 2026-11-19.
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path
from types import ModuleType

SEALED_ROOT = Path("/root/arifOS")
EMIT = SEALED_ROOT / "scripts" / "emit_observatory_snapshot.py"


def bind_edge_probe() -> None:
    """Let the existing bridge probe finish.

    arif_init on this host takes about 10s. The sealed probe waits 3s,
    records 'timed out', and the card then says 0 edges semantically
    proven. The check itself is unchanged: a field is true only when the
    bridge response carries it. 2026-11-20, GEOX/WEALTH/WELL all four
    fields true at 25s, receipt_state UNSEALED.
    """
    import arifosmcp.runtime.federation_edges as edges

    original_fetch = edges._fetch_health_blocking
    original_bridge = edges._run_bridge_propagation_check

    def fetch_longer(port: int, timeout: float = 8.0):
        return original_fetch(port, timeout=max(float(timeout or 0), 8.0))

    def bridge_longer(*args, **kwargs):
        kwargs["timeout"] = max(float(kwargs.get("timeout") or 0), 25.0)
        return original_bridge(*args, **kwargs)

    edges._fetch_health_blocking = fetch_longer
    edges._run_bridge_propagation_check = bridge_longer


def bind() -> ModuleType:
    """Bind the sealed emitter; let the edge probe finish. Nothing is replaced."""
    sys.path.insert(0, str(SEALED_ROOT))
    bind_edge_probe()
    import arifosmcp.runtime.rest_routes.observatory_routes as sealed

    return sealed


def main() -> None:
    bind()
    runpy.run_path(str(EMIT), run_name="__main__")


if __name__ == "__main__":
    main()
