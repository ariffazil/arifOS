"""P0-C: the VAULT999 boot reader must not mistake a health ping for ledger proof.

Measured defect (2026-12-15, KVM8):
  arifosmcp/boot/vault999_state.py:25 probes
  /opt/arifos/app/VAULT999/SEALED_EVENTS.jsonl — ABSENT on this host.
  The canonical bytes live one level up:
  /opt/arifos/VAULT999/SEALED_EVENTS.jsonl (1,353 rows).
  So .exists() is always false, the canonical branch never runs, and the reader
  silently falls back to http://localhost:5001/health. In that fallback it sets
  reconstructable=True while returning latest_seal=None — a caller then reports
  degraded=False with every field None.

Each test below names the behaviour that must change. The last one proves this
suite is red-capable: a mutation must fail it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arifosmcp.boot import vault999_state as vs

CANONICAL_ON_HOST = "/opt/arifos/VAULT999/SEALED_EVENTS.jsonl"


def _block_network(monkeypatch):
    """Make the health fallback fail, so only ledger semantics are under test."""

    def _deny(*_a, **_k):
        raise OSError("network blocked by test")

    monkeypatch.setattr("urllib.request.urlopen", _deny)


def test_canonical_host_location_is_probed(monkeypatch):
    """The path that actually holds 1,353 seal rows must be in the probe set."""
    _block_network(monkeypatch)
    probed = set(getattr(vs, "SEALED_EVENTS_CANDIDATES", []))
    assert CANONICAL_ON_HOST in probed, (
        "reader never probes the canonical vault home; it probes an absent "
        f"path only: {sorted(probed)}"
    )


def test_absence_is_reported_not_silent(monkeypatch):
    """When no candidate exists, the result must say which paths it checked."""
    monkeypatch.setattr(vs, "SEALED_EVENTS_CANDIDATES", ["/nonexistent/a.jsonl"])
    _block_network(monkeypatch)

    out = vs.get_latest_seal()

    assert out["source"] == "unavailable"
    assert out["ledger_read"] is False
    assert "/nonexistent/a.jsonl" in out["probed"]


def test_health_200_is_not_ledger_proof(monkeypatch):
    """A live writer endpoint is transport liveness, not a readable chain."""

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return json.dumps({"chain_height": 5, "latest_hash": "x"}).encode()

    monkeypatch.setattr(vs, "SEALED_EVENTS_CANDIDATES", ["/nonexistent/a.jsonl"])
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())

    out = vs.get_latest_seal()

    assert out["source"] == "health_endpoint"
    assert out["ledger_read"] is False
    assert out["chain_height"] == 5
    assert out["reconstructable"] is False, (
        "health endpoint reported reconstructable without any seal content"
    )


def test_reconstruct_never_claims_undegraded_without_a_seal(monkeypatch):
    """The downstream contract: no seal payload => degraded must be True."""

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return json.dumps({"chain_height": 5}).encode()

    monkeypatch.setattr(vs, "SEALED_EVENTS_CANDIDATES", ["/nonexistent/a.jsonl"])
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())

    out = vs.reconstruct_latest_state()

    assert out["latest_seal"] is None
    assert out["degraded"] is True
    assert out["reconstructable"] is False


def test_a_readable_ledger_still_wins_over_health(monkeypatch, tmp_path: Path):
    """Positive control: the fix must not simply disable the ledger branch."""
    chain = tmp_path / "SEALED_EVENTS.jsonl"
    chain.write_text(
        json.dumps({"id": 1, "verdict": "SEAL", "merkle_leaf": "leaf-a", "action": "ship"}) + "\n"
    )
    monkeypatch.setattr(vs, "SEALED_EVENTS_CANDIDATES", [str(chain)])
    _block_network(monkeypatch)

    out = vs.get_latest_seal()

    assert out["source"] == "sealed_events"
    assert out["ledger_read"] is True
    assert out["chain_height"] == 1
    assert out["reconstructable"] is True
    assert out["latest_verdict"] == "SEAL"


def test_gate_can_go_red(monkeypatch, tmp_path: Path):
    """Mutation guard: an empty ledger must not report a chain of one."""
    chain = tmp_path / "SEALED_EVENTS.jsonl"
    chain.write_text("\n\n")
    monkeypatch.setattr(vs, "SEALED_EVENTS_CANDIDATES", [str(chain)])
    _block_network(monkeypatch)

    out = vs.get_latest_seal()

    assert out["ledger_read"] is False
    assert out["chain_height"] == 0
