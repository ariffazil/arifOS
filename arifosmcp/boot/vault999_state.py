"""
VAULT999 State Reader — Latest seal reconstruction

DITEMPA BUKAN DIBERI — Forged, Not Given.

Read-only. No mutation. Reads latest federation seal from VAULT999
and reconstructs swarm state for new agent boot.

Wire: vault999-writer HTTP health endpoint (port 5001)
      + SEALED_EVENTS.jsonl (first readable candidate wins)

The candidate list is env-first so the reader follows the deployed vault home.
Two facts are deliberately NOT papered over here (open as of 2026-12-15):
ARIFOS_VAULT_DIR currently points at a directory holding no chain, and the
newest ledger lives inside the arifOS git worktree rather than a state root —
so naming ONE canonical vault home is a sovereign decision, not a path edit.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────

# The chain lives in the deployed vault home, which is not one fixed path.
# Hardcoding a single host path made the canonical branch unreachable in
# silence: it probed only /opt/arifos/app/VAULT999/, which does not exist.
SEALED_EVENTS_CANDIDATES: list[str] = [
    str(Path(base) / "SEALED_EVENTS.jsonl")
    for base in (
        os.getenv("ARIFOS_VAULT_DIR"),
        os.getenv("ARIFOS_CANONICAL_VAULT_DIR"),
        "/opt/arifos/VAULT999",
        "/opt/arifos/app/VAULT999",
        "/root/.local/share/arifos/vault999",
        "/var/lib/arifos/vault999",
    )
    if base
]
VAULT999_HEALTH_URL = "http://localhost:5001/health"
VAULT999_TIMEOUT = 3.0  # seconds


def _resolve_sealed_events() -> tuple[Path | None, list[str]]:
    """First readable candidate wins; the whole probe set is returned for reporting."""
    probed = list(SEALED_EVENTS_CANDIDATES)
    for candidate in probed:
        path = Path(candidate)
        if path.is_file():
            return path, probed
    return None, probed


# ── Public API ────────────────────────────────────────────────────


def get_latest_seal() -> dict[str, Any]:
    """
    Read the latest seal entry from VAULT999.

    Returns a dict with:
      - latest_seal: latest entry dict or None
      - chain_height: number of entries
      - reconstructable: whether swarm state can be rebuilt
      - ledger_read: whether the sealed chain itself was read
      - probed: candidate paths checked for the chain
      - source: "sealed_events" | "health_endpoint" | "unavailable"

    A live writer endpoint proves transport, not a readable chain: the health
    fallback therefore never reports reconstructable. Degrades gracefully —
    never raises.
    """
    path, probed = _resolve_sealed_events()
    try:
        if path is not None:
            seals = _read_sealed_events(path)
            if seals:
                latest = seals[-1]
                return {
                    "latest_seal": latest,
                    "chain_height": len(seals),
                    "reconstructable": True,
                    "ledger_read": True,
                    "probed": probed,
                    "source": "sealed_events",
                    "latest_merkle_leaf": latest.get("merkle_leaf"),
                    "latest_verdict": latest.get("verdict"),
                    "latest_id": latest.get("id"),
                }
    except Exception as exc:
        logger.warning(f"SEALED_EVENTS read failed: {exc}")

    # Fallback: vault999-writer health endpoint
    try:
        import urllib.request

        with urllib.request.urlopen(VAULT999_HEALTH_URL, timeout=VAULT999_TIMEOUT) as resp:
            health = json.loads(resp.read())
            return {
                "latest_seal": None,
                "chain_height": health.get("chain_height", 0),
                "reconstructable": False,
                "ledger_read": False,
                "probed": probed,
                "source": "health_endpoint",
                "latest_hash": health.get("latest_hash"),
                "latest_action": health.get("latest_action"),
            }
    except Exception as exc:
        logger.warning(f"VAULT999 health probe failed: {exc}")

    return {
        "latest_seal": None,
        "chain_height": 0,
        "reconstructable": False,
        "ledger_read": False,
        "probed": probed,
        "source": "unavailable",
        "reason": "All sources failed",
    }


def reconstruct_latest_state() -> dict[str, Any]:
    """
    Reconstruct swarm state from the latest VAULT999 seal.

    Returns a dict with:
      - latest_seal: summary of latest sealed entry
      - last_good_state: hash of last known good state
      - handoff_pointer: last task that can be resumed
      - reconstructable: whether enough data exists
      - source: source of truth
      - degraded: True if reconstruction degraded
    """
    seal = get_latest_seal()

    if not seal.get("reconstructable"):
        return {
            "latest_seal": seal.get("latest_seal"),
            "last_good_state": None,
            "handoff_pointer": None,
            "reconstructable": False,
            "source": seal.get("source", "unavailable"),
            "degraded": True,
            "reason": "No reconstructable VAULT999 state",
        }

    # From the latest seal, extract what we can
    latest_entry = seal.get("latest_seal", {})

    return {
        "latest_seal": latest_entry,
        "last_good_state": latest_entry.get("merkle_leaf"),
        "handoff_pointer": latest_entry.get("action"),
        "reconstructable": True,
        "source": seal.get("source"),
        "chain_height": seal.get("chain_height"),
        "degraded": False,
    }


def seal_boot_receipt(manifest: dict[str, Any]) -> dict[str, Any]:
    """
    Seal a boot receipt to VAULT999.

    IMPORTANT: In early version, this returns a DRY_RUN seal.
    Real irreversible VAULT999 write must respect F01/F13 gates.

    Returns a dict with:
      - status: "DRY_RUN_SEAL" | "SEALED"
      - manifest_hash: hash of the manifest
      - irreversible_write: True only when real seal is performed
    """
    manifest_hash = manifest.get("manifest_hash", "pending")

    # DRY_RUN: no actual write yet
    return {
        "status": "DRY_RUN_SEAL",
        "seal_type": "boot_receipt",
        "manifest_hash": manifest_hash,
        "irreversible_write": False,
        "note": "Real VAULT999 seal requires F01/F13 gates via arif_seal()",
        "sealed_at": datetime.now(UTC).isoformat(),
    }


# ── Internal helpers ──────────────────────────────────────────────


def _read_sealed_events(path: Path) -> list[dict[str, Any]]:
    """Read all sealed events from a canonical JSONL file."""
    entries: list[dict[str, Any]] = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return entries
