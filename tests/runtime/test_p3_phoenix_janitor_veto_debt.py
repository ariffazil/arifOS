"""
P3 PHOENIX72 Janitor Adapter Tests — explicit_veto & position_debt preservation.

Proves payload_to_entry() preserves both fields so phoenix_72.evaluate_promotion()
and should_seal() enforce constitutional veto & positional witness degradation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from arifosmcp.runtime.phoenix_72 import STATE_COOLING, STATE_VOID, should_seal
from arifosmcp.runtime.phoenix_janitor import payload_to_entry, plan_transitions

CREATED = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
EXPIRY = CREATED + timedelta(hours=72)


def _point(
    *,
    explicit_veto=None,
    position_debt=None,
    in_metadata: bool = False,
    state: str = "candidate",
    psi: int = 2,
    witness: dict | None = None,
):
    payload: dict = {
        "content": "p3 adapter falsification canary",
        "phoenix_id": "phx-p3-1",
        "phoenix_state": state,
        "phoenix_cooldown_expiry": EXPIRY.isoformat(),
        "phoenix_psi_utility": psi,
        "phoenix_tri_witness": witness or {"human": 0.9, "ai": 0.9, "earth": 0.9},
        "phoenix_anti_hantu_flag": False,
        "metadata": {
            "memory_id": "mem-p3-1",
            "timestamp": CREATED.timestamp(),
        },
    }
    if explicit_veto is not None:
        if in_metadata:
            payload["metadata"]["explicit_veto"] = explicit_veto
        else:
            payload["phoenix_explicit_veto"] = explicit_veto
    if position_debt is not None:
        if in_metadata:
            payload["metadata"]["position_debt"] = position_debt
        else:
            payload["phoenix_position_debt"] = position_debt
    return SimpleNamespace(id="pt-p3-1", payload=payload)


def test_explicit_veto_top_level_voids_immediately_before_cooldown():
    pt = _point(explicit_veto=True, in_metadata=False)
    entry = payload_to_entry(pt.payload)
    assert entry is not None
    assert entry["explicit_veto"] is True

    # Before cooldown expires, veto must still force immediate VOID (not COOLING)
    plan = plan_transitions([pt], now=EXPIRY - timedelta(hours=24))
    assert len(plan) == 1
    assert plan[0]["new_state"] == STATE_VOID
    assert "explicit_veto=True" in plan[0]["reason"]


def test_explicit_veto_in_metadata_voids_immediately():
    pt = _point(explicit_veto=True, in_metadata=True)
    entry = payload_to_entry(pt.payload)
    assert entry is not None
    assert entry["explicit_veto"] is True

    plan = plan_transitions([pt], now=EXPIRY - timedelta(hours=12))
    assert plan[0]["new_state"] == STATE_VOID


def test_position_debt_preserved_and_degrades_should_seal():
    pt = _point(position_debt=3, witness={"human": 0.9, "ai": 0.9, "earth": 0.9})
    entry = payload_to_entry(pt.payload)
    assert entry is not None
    assert entry["position_debt"] == 3

    # With position_debt=3, W3=0.90 is degraded by 0.45 -> 0.45 < 0.50 -> REFUSED
    sealable, reason = should_seal(
        created_at=entry["created_at"],
        cooldown_expiry=entry["cooldown_expiry"],
        psi_utility=entry["psi_utility"],
        tri_witness=entry["tri_witness"],
        anti_hantu_flag=entry["anti_hantu_flag"],
        explicit_seal_requested=True,
        position_debt=entry["position_debt"],
        now=EXPIRY + timedelta(seconds=1),
    )
    assert sealable is False
    assert "DEGRADED_DIVERGENT" in reason


def test_positive_control_zero_debt_and_no_veto():
    pt = _point(explicit_veto=False, position_debt=0, witness={"human": 0.9, "ai": 0.9, "earth": 0.9})
    entry = payload_to_entry(pt.payload)
    assert entry is not None
    assert entry["explicit_veto"] is False
    assert entry["position_debt"] == 0

    # Before cooldown without veto stays COOLING
    plan = plan_transitions([pt], now=EXPIRY - timedelta(hours=1))
    assert plan[0]["new_state"] == STATE_COOLING

    # With explicit_seal_requested=True and position_debt=0, should_seal approves
    sealable, reason = should_seal(
        created_at=entry["created_at"],
        cooldown_expiry=entry["cooldown_expiry"],
        psi_utility=entry["psi_utility"],
        tri_witness=entry["tri_witness"],
        anti_hantu_flag=entry["anti_hantu_flag"],
        explicit_seal_requested=True,
        position_debt=entry["position_debt"],
        now=EXPIRY + timedelta(seconds=1),
    )
    assert sealable is True
    assert "CONSENSUS" in reason
