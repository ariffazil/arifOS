"""Failing-first contract test for arif_init single-truth envelope (Defect #5)."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from arifosmcp.runtime.verbosity import trim_for_verbosity


def _sample_init_payload() -> dict:
    return {
        "status": "HOLD",
        "tool": "arif_init",
        "verdict": "OBSERVE_ONLY",
        "effective_verdict": "HOLD",
        "canonical_verdict": "DENY",
        "final_verdict": "HOLD",
        "actor_id": "anonymous",
        "actor_verified": False,
        "authority": "OBSERVE_ONLY",
        "authority_scope": "OBSERVE_ONLY",
        "authority_claim": "EXECUTIVE",
        "autonomy_band": "OBSERVE_ONLY",
        "session_id": "sess_test_123",
        "expires_at": "2026-12-28T13:30:00Z",
        "session_expires_at": "2026-12-28T13:30:00Z",
        "call_hash": "abc123",
        "trace_id": "trc-test-1",
        "meta": {"actor_id": "openclaw-anon", "session_id": "sess_test_123"},
        "verdicts": {
            "substrate": {"state": "DEGRADED"},
            "session": {"state": "OBSERVE_ONLY"},
            "action": {"state": "NOT_EVALUATED"},
        },
        "nine_signal": {"overall": {"state": "RETAK"}},
        "affordance_contract": {"allowed": ["observe"]},
        "metacognition": {"note": "internal"},
        "constitutional_check": {"floor_passed": True},
        "philosophical_anchor": {"text": "internal"},
        "live_kernel_envelope": {"raw": True},
    }


def test_arif_init_minimal_single_truth_fields():
    # Normal non-refusal init reconciles to NOT_EVALUATED.
    p = _sample_init_payload()
    p["status"] = "completed"
    out = trim_for_verbosity(p, "minimal")
    # Single actor_id, never openclaw-anon split
    assert out["actor_id"] == "anonymous"
    if isinstance(out.get("meta"), dict) and "actor_id" in out["meta"]:
        assert out["meta"]["actor_id"] == "anonymous"
    # Single authority
    assert out["authority"] == "OBSERVE_ONLY"
    assert "authority_claim" not in out
    assert "authority_scope" not in out
    # Single verdict = NOT_EVALUATED (no action evaluated at init)
    assert out["verdict"] == "NOT_EVALUATED"
    for dup in ("effective_verdict", "canonical_verdict", "final_verdict"):
        assert dup not in out, f"Duplicate/conflicting verdict key leaked: {dup}"
    # Single expiry
    assert out.get("expires_at") == "2026-12-28T13:30:00Z"
    assert "session_expires_at" not in out
    # Internal plumbing hidden unless verbosity=full
    for internal in (
        "verdicts",
        "live_kernel_envelope",
        "affordance_contract",
        "metacognition",
        "constitutional_check",
        "philosophical_anchor",
    ):
        assert internal not in out, f"Internal field leaked at default verbosity: {internal}"

    # ZEN 2026-12-30: a HOLD refusal is a decision and must NOT be laundered to NOT_EVALUATED.
    out_hold = trim_for_verbosity(_sample_init_payload(), "minimal")
    assert out_hold["verdict"] == "HOLD"


def test_arif_init_full_preserves_internals_but_reconciles_identity():
    p = _sample_init_payload()
    p["status"] = "completed"
    out = trim_for_verbosity(p, "full")
    assert "verdicts" in out
    assert "live_kernel_envelope" in out
    assert out["actor_id"] == "anonymous"
    assert out["meta"]["actor_id"] == "anonymous"
    assert out["verdicts"]["action"]["state"] == "NOT_EVALUATED"
    assert out["verdict"] == "NOT_EVALUATED"


def test_arif_init_full_reconciles_degraded_and_preserves_real_hold():
    p = _sample_init_payload()
    p["status"] = "completed"
    p["verdict"] = "DEGRADED"
    p["effective_verdict"] = "HOLD"
    out = trim_for_verbosity(p, "full")
    assert out["verdict"] == "NOT_EVALUATED"
    assert out["effective_verdict"] == "NOT_EVALUATED"

    # ZEN 2026-12-30: status=HOLD preserves DEGRADED/HOLD refusal instead of laundering to NOT_EVALUATED.
    p_refusal = _sample_init_payload()
    p_refusal["verdict"] = "DEGRADED"
    p_refusal["effective_verdict"] = "HOLD"
    out_refusal = trim_for_verbosity(p_refusal, "full")
    assert out_refusal["verdict"] == "DEGRADED"
    assert out_refusal["effective_verdict"] == "HOLD"

    # Genuine HOLD on an evaluated action must NOT be softened to NOT_EVALUATED
    p_hold = _sample_init_payload()
    p_hold["verdict"] = "HOLD"
    p_hold["effective_verdict"] = "HOLD"
    p_hold["verdicts"]["action"] = {"state": "HOLD"}
    out_hold = trim_for_verbosity(p_hold, "full")
    assert out_hold["verdict"] == "HOLD"
    assert out_hold["effective_verdict"] == "HOLD"


def test_arif_init_challenge_carries_nonce_through_compact():
    """NONCE-ROOTCAUSE-20261231: a successful challenge must carry nonce,
    expires_in_seconds and signature_payload through the arif_init.compact
    envelope. Falsifier for the compact-contract drop: without the fix, this
    test fails because the three fields are stripped at default verbosity."""
    payload = _sample_init_payload()
    payload["status"] = "completed"
    payload["verdict"] = "NOT_EVALUATED"
    payload["result"] = {
        "status": "completed",
        "tool": "arif_init",
        "verdict": "NOT_EVALUATED",
        "session_id": "sess_test_123",
        "actor_id": "333-AGI",
        "nonce": "UKOlO4_test_nonce",
        "expires_in_seconds": 120,
        "signature_payload": "333-AGI:UKOlO4_test_nonce",
    }
    out = trim_for_verbosity(payload, "minimal")
    res = out.get("result") or {}
    assert res.get("nonce") == "UKOlO4_test_nonce"
    assert res.get("expires_in_seconds") == 120
    assert res.get("signature_payload") == "333-AGI:UKOlO4_test_nonce"


def test_arif_init_non_challenge_compact_unchanged():
    """No challenge fields emitted -> compact envelope must stay byte-identical
    (no 'result' key injected by the challenge-carry branch)."""
    payload = _sample_init_payload()  # HOLD init, no result.nonce
    out = trim_for_verbosity(payload, "minimal")
    assert out.get("tool") == "arif_init"
    assert "nonce" not in out and "signature_payload" not in out
