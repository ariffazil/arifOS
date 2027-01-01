"""
human_context.py — DECOMMISSIONED 2027-01-02 (F1 + F6 + F13)
════════════════════════════════════════════════════════════

Status: UNREGISTERED. This module no longer registers any MCP resource.

History: it used to publish ``arifos://human/metabolized`` — a plain,
UNGATED ``@mcp.resource`` that served the sovereign's private personal
profile to ANY caller that opened the kernel, verified identity or not. Two defects, both fatal here:

  1. ACCESS — the URI carried no actor-verification gate, so an
     unauthenticated caller read internal human data. That is the exact
     failure class this branch closes for every other read surface.
  2. PUBLICATION — the profile text was embedded as a literal constant
     inside this public repository, so the person was exposed by the
     artifact itself, independent of any access gate.

The sovereign's own rule for this material is "never weaponize, never
flatten" (F6). An ungated, published copy cannot honour that. Removing it
is the only honest fix; gating a still-published copy would leave defect 2
open.

The human substrate that law.py consults for floor checks lives elsewhere
(``arifosmcp/core/human_substrate.py`` singleton, loaded from the local
``data/memory/l0`` file). That read path is unaffected and is not
public-facing. This module's removal does not touch it.

Reversal is trivial (git): restore the previous revision of this file and
the four registration edits in ``arifosmcp/resources/__init__.py``.

Governance: F1 (amanah — a self-declared open grant is not consent to
publish a named person), F6 (dignity), F9 (anti-hantu), F13 (sovereign).

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP


def register_human_context(mcp: FastMCP) -> list[str]:  # noqa: ARG001
    """No-op. The ungated sovereign-profile resource is decommissioned.

    Kept as a named function so the call site in ``resources/__init__.py``
    reads as a deliberate decommission rather than a missing symbol.
    Returns an empty list — nothing is registered.
    """
    return []


__all__: list[str] = ["register_human_context"]
