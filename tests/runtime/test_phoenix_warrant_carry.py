"""W3-warrant carry: the veto, the explicit seal request and the positional debt
must survive the whole path (birth -> write -> read -> evaluate).

FI-008, 2026-12-14. These tests fail on the pre-patch tree and pass after it.

Background (all source-verified before the patch):
  * ``phoenix_entry`` produced ``explicit_veto`` / ``explicit_seal_request`` /
    ``position_debt`` but the v5 write path persisted only six ``phoenix_*``
    fields, and the janitor adapter mapped none of the three -- while
    ``evaluate_promotion`` read all three.
  * ``should_seal`` treats ``explicit_seal_requested is False`` as a veto, and
    ``evaluate_promotion`` never threaded the flag, so the SEAL branch was
    unreachable through its only consumer: the janitor could only COOL then
    VOID. Carrying the flag changes no behaviour today (no record carries it)
    but makes the maturation path reachable.

Behaviour today is unchanged: a record without an explicit seal request still
resolves to VOID after its cooldown. The existing semantics tests in
``test_phoenix_janitor.py`` must therefore keep passing.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from arifosmcp.runtime.phoenix_72 import (
    STATE_COOLING,
    STATE_SEALED,
    STATE_VOID,
    evaluate_promotion,
)
from arifosmcp.runtime.phoenix_janitor import payload_to_entry

CREATED = datetime(2026, 12, 14, 4, 0, tzinfo=UTC)
EXPIRY = CREATED + timedelta(hours=72)
AFTER = EXPIRY + timedelta(seconds=1)

WARRANT_FIELDS = ("explicit_veto", "explicit_seal_request", "position_debt")


def _payload(**overrides):
    payload = {
        "phoenix_id": "33333333-3333-3333-3333-333333333333",
        "phoenix_state": "candidate",
        "phoenix_cooldown_expiry": EXPIRY.isoformat(),
        "phoenix_psi_utility": 2,
        "phoenix_tri_witness": {"human": True, "ai": True, "earth": True},
        "phoenix_anti_hantu_flag": False,
        "phoenix_explicit_veto": False,
        "phoenix_explicit_seal_request": False,
        "phoenix_position_debt": 0,
        "metadata": {"timestamp": CREATED.isoformat()},
    }
    payload.update(overrides)
    return payload


# ── T1 · field parity: every field the evaluator reads must be mapped ────────
def test_adapter_maps_every_warrant_field_the_evaluator_reads():
    src = Path(__file__).resolve().parents[2] / "arifosmcp/runtime/phoenix_72.py"
    text = src.read_text()
    body = text.split("def evaluate_promotion(")[1]
    read = set(re.findall(r'entry\.get\(\s*"([a-z_]+)"', body))
    mapped = set(payload_to_entry(_payload()).keys())
    missing = {f for f in read if f in set(WARRANT_FIELDS) | {"tri_witness", "psi_utility"}} - mapped
    assert not missing, f"adapter drops fields the evaluator reads: {sorted(missing)}"


# ── T2 · a veto survives the round trip ─────────────────────────────────────
def test_explicit_veto_reaches_the_evaluator_and_voids():
    entry = payload_to_entry(_payload(phoenix_explicit_veto=True))
    assert entry["explicit_veto"] is True, "veto dropped by the adapter"
    state, reason = evaluate_promotion(entry, now=AFTER)
    assert state == STATE_VOID
    assert "veto" in reason.lower()


# ── T3 · an explicit seal request makes SEAL reachable ──────────────────────
def test_explicit_seal_request_reaches_should_seal():
    entry = payload_to_entry(_payload(phoenix_explicit_seal_request=True))
    assert entry["explicit_seal_request"] is True, "seal request dropped by the adapter"
    state, _ = evaluate_promotion(entry, now=AFTER)
    assert state == STATE_SEALED, "SEAL branch still unreachable with an explicit request"


# ── T4 · positional debt survives and degrades the witness set ──────────────
def test_position_debt_reaches_the_evaluator_and_denies_seal():
    entry = payload_to_entry(
        _payload(phoenix_explicit_seal_request=True, phoenix_position_debt=1)
    )
    assert entry["position_debt"] == 1, "positional debt dropped by the adapter"
    state, reason = evaluate_promotion(entry, now=AFTER)
    assert state != STATE_SEALED, "self-witnessed candidate sealed despite positional debt"
    assert state in (STATE_VOID, STATE_COOLING)


# ── T5 · behaviour today is unchanged: no request, no seal ─────────────────
def test_without_an_explicit_request_a_due_record_still_voids():
    entry = payload_to_entry(_payload())
    state, _ = evaluate_promotion(entry, now=AFTER)
    assert state == STATE_VOID


# ── T6 · a record before its cooldown stays in COOLING ─────────────────────
def test_before_cooldown_stays_cooling_regardless_of_warrant():
    entry = payload_to_entry(_payload(phoenix_explicit_seal_request=True))
    state, _ = evaluate_promotion(entry, now=EXPIRY - timedelta(hours=1))
    assert state == STATE_COOLING
