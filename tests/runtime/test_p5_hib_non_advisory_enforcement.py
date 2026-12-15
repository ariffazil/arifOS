"""Hermetic tests for non-advisory HIB precheck enforcement & Phoenix cooling transition."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from arifosmcp.runtime.phoenix_janitor import evaluate_cooling
from arifosmcp.tools import hib_gate, judge


def test_should_enforce_hib_hold_predicates():
    assert judge._should_enforce_hib_hold(None) == (False, "no_precedent")
    assert judge._should_enforce_hib_hold(
        {"block_precedent": False, "hold_for_888": False, "matched_rules": []}
    ) == (False, "no_warrant")
    # block_precedent=True without matched_rules and without hold_for_888 does not blind-block
    assert judge._should_enforce_hib_hold(
        {"block_precedent": True, "hold_for_888": False, "matched_rules": []}
    ) == (False, "no_warrant")
    # hold_for_888=True enforces HOLD
    enforced, reason = judge._should_enforce_hib_hold(
        {
            "block_precedent": True,
            "hold_for_888": True,
            "reason": "ambiguous_context",
            "matched_rules": [{"id": "scar-1", "verdict": "HOLD"}],
        }
    )
    assert enforced is True
    assert reason == "ambiguous_context"
    # block_precedent=True with matched_rules enforces HOLD
    enforced2, reason2 = judge._should_enforce_hib_hold(
        {
            "block_precedent": True,
            "hold_for_888": False,
            "reason": "precedent_matched",
            "matched_rules": [{"id": "scar-2", "verdict": "HOLD"}],
        }
    )
    assert enforced2 is True
    assert reason2 == "precedent_matched"


def test_arif_judge_hib_precheck_mutates_seal_to_hold(monkeypatch):
    """Prove end-to-end arif_judge mutates a permissive SEAL/ALLOW to HOLD when HIB holds."""
    # Isolate session/vault side-effects cleanly while exercising arif_judge's _echo_standing
    from arifosmcp.runtime import scar_decision_receipt, session_auth
    from arifosmcp.tools import memory as mem_mod

    monkeypatch.setattr(
        session_auth,
        "validate_session",
        lambda sid, aid, session_token=None: {
            "valid": True,
            "actor_id": aid or "333-agi",
            "actor_verified": True,
            "authority_level": "LIMITED_MUTATE",
        },
    )
    monkeypatch.setattr(
        scar_decision_receipt,
        "record_scar_consultation",
        lambda **kwargs: {"receipt_id": "sr-test", "decision_effect": "VERDICT_CHANGED", "seq": 1},
    )
    # Neutralize optional collapse trigger telemetry so test is deterministic
    monkeypatch.setattr(judge, "_LAST_BRIDGE_ADVISORY", None)

    async def _run(hib_payload: dict):
        monkeypatch.setattr(hib_gate, "hib_precheck", lambda *a, **kw: hib_payload)
        return await judge.arif_judge(
            mode="judge",
            candidate="deploy release without verification",
            actor_id="333-agi",
            session_id="SEAL-test-hib",
            evidence={"source": "unit-test", "probe": "verified"},
            claim_class="MEASURED",
            claim_text="Measured test fixture",
            actor_B=0.95,
            actor_Phi={"phi": 0.9, "c_dark": 0.1, "omega_0": 0.04, "gradient": 0.1},
            entropy_pathway="open",
            entropy_receipt={"receipt_hash": "abc", "dials": {}, "phase": "SEAL", "enforce": False},
        )

    # Patch compose_effective_verdict returning SimpleNamespace (with .status attr)
    from arifosmcp.runtime import verdict as verdict_mod

    def _fake_compose(**kwargs):
        iv = str(getattr(kwargs.get("inner_verdict"), "value", kwargs.get("inner_verdict")) or "HOLD")
        return SimpleNamespace(
            inner_verdict=iv,
            effective_verdict=iv,
            status="completed" if iv == "SEAL" else "held",
            reason_code="SAFE_OBSERVATION" if iv == "SEAL" else "HIB_PRECEDENT_HOLD",
            next_action="proceed" if iv == "SEAL" else "escalate_to_888",
        )

    def _fake_to_env(c):
        return {
            "inner_verdict": c.inner_verdict,
            "effective_verdict": c.effective_verdict,
            "status": c.status,
            "reason_code": c.reason_code,
            "next_action": c.next_action,
        }

    monkeypatch.setattr(verdict_mod, "compose_effective_verdict", _fake_compose)
    monkeypatch.setattr(verdict_mod, "verdict_to_envelope", _fake_to_env)
    # Prevent external Qdrant / memory calls during judge execution
    monkeypatch.setattr(mem_mod, "arif_memory", lambda *a, **kw: None, raising=False)

    # 1. Negative control: no precedent -> precedent is None / advisory_only not triggered
    res_clean = asyncio.run(
        _run({"block_precedent": False, "hold_for_888": False, "reason": "no_precedent", "tau_max": 0.1, "matched_rules": []})
    )
    clean_meta = res_clean.get("meta") if isinstance(res_clean, dict) else getattr(res_clean, "meta", None)
    assert (clean_meta or {}).get("precedent") is None
    clean_raw_v = res_clean.get("verdict") if isinstance(res_clean, dict) else getattr(res_clean, "verdict", None)
    clean_v = str(getattr(clean_raw_v, "value", clean_raw_v) or "")
    assert clean_v != "VOID"

    # 2. Positive HIB hold: force SEAL in classifier override and prove HIB forces HOLD + advisory_only=False
    from arifosmcp.runtime.__advisory__ import arif_action_classifier as _aac
    monkeypatch.setattr(
        _aac,
        "classify",
        lambda *a, **kw: SimpleNamespace(gate=_aac.Gate.ALLOW, may_execute=True, reasons=["test-allow"]),
        raising=False,
    )
    hib_hold = {
        "block_precedent": True,
        "hold_for_888": True,
        "reason": "ambiguous_context",
        "tau_max": 0.94,
        "matched_rules": [{"id": "scar-888", "verdict": "HOLD", "summary": "past unverified deploy"}],
    }
    res_held = asyncio.run(_run(hib_hold))
    held_raw_v = res_held.get("verdict") if isinstance(res_held, dict) else getattr(res_held, "verdict", None)
    held_verdict = str(getattr(held_raw_v, "value", held_raw_v) or "")
    held_eff = res_held.get("effective_verdict") if isinstance(res_held, dict) else getattr(res_held, "effective_verdict", None)
    held_meta = res_held.get("meta") if isinstance(res_held, dict) else getattr(res_held, "meta", None)
    held_reasons = res_held.get("reasons") if isinstance(res_held, dict) else getattr(res_held, "reasons", None)
    assert held_verdict == "HOLD", f"verdict={held_verdict} res_held={res_held}"
    assert held_eff == "HOLD"
    prec = (held_meta or {}).get("precedent") or {}
    assert prec.get("advisory_only") is False, f"res_held={res_held}"
    assert prec.get("enforced") is True
    assert prec.get("hold_for_888") is True
    assert any("HIB_PRECEDENT_HOLD" in r for r in (held_reasons or []))


def test_phoenix_janitor_evaluate_cooling_retires_warranted_void():
    created = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    expiry = created + timedelta(hours=72)

    class _FakeQdrant:
        def __init__(self, points):
            self.points = points
            self.writes = []

        def scroll(self, **kwargs):
            return self.points, None

        def set_payload(self, *, collection_name, payload, points):
            self.writes.append({"collection": collection_name, "payload": payload, "points": points})
            return True

    vetoed_pt = SimpleNamespace(
        id="pt-vetoed-1",
        payload={
            "content": "expired vetoed candidate",
            "phoenix_id": "phx-vetoed-1",
            "phoenix_state": "cooling",
            "phoenix_cooldown_expiry": expiry.isoformat(),
            "phoenix_psi_utility": 0,
            "phoenix_tri_witness": {"human": False, "ai": False, "earth": False},
            "phoenix_anti_hantu_flag": False,
            "phoenix_explicit_veto": True,
            "phoenix_position_debt": 0,
            "metadata": {"memory_id": "mem-vetoed-1", "timestamp": created.timestamp()},
        },
    )
    client = _FakeQdrant([vetoed_pt])

    # Blind apply without point_ids must mutate zero records
    blind = asyncio.run(evaluate_cooling(dry_run=False, client=client, now=expiry + timedelta(hours=1), point_ids=None))
    assert blind["ok"] is False
    assert blind["transitions_applied"] == 0
    assert client.writes == []

    # Explicit point_ids transitions vetoed cooling record to void
    applied = asyncio.run(
        evaluate_cooling(dry_run=False, client=client, now=expiry + timedelta(hours=1), point_ids=["pt-vetoed-1"])
    )
    assert applied["ok"] is True
    assert applied["transitions_applied"] == 1
    assert applied["plan"][0]["new_state"] == "void"
    assert len(client.writes) == 1
    assert client.writes[0]["payload"]["phoenix_state"] == "void"
