"""F1/F2 route-provenance gate — kernel enforcement of the L3 route receipt.

Rule (F13 order 2026-12-11, "tutup lubang kernel tu"):
    substitution == true  AND  authorization != VERIFIED  ⇒  HOLD

The gate reads the DECLARED receipt only. It cannot make the receipt true; that
stays a provenance question for the witness (FRAME) and the signer.
"""

from __future__ import annotations

from arifosmcp.tools.judge import _route_receipt_gate

HOLD_TOKEN = "ROUTE_SUBSTITUTION_UNAUTHORIZED"


def _full(sub_state: str, auth_state: str) -> dict:
    """Shape emitted by /root/scripts/fed-route-receipt.py."""
    return {
        "schema": "arifos.fed_route_receipt.v1",
        "authorization": {"state": auth_state, "ref": "TEST-ROUTE"},
        "route": {
            "attempts": [{"served_model": "deepseek/deepseek-v4.1-flash-1017"}],
            "substitution": {"state": sub_state, "observed": sub_state == "true"},
        },
    }


def test_substituted_unverified_holds():
    reason = _route_receipt_gate({"fed_route_receipt": _full("true", "NOT_DECLARED")})
    assert reason and HOLD_TOKEN in reason
    assert "deepseek/deepseek-v4.1-flash-1017" in reason


def test_substituted_declared_unverified_holds():
    reason = _route_receipt_gate({"fed_route_receipt": _full("true", "DECLARED_UNVERIFIED")})
    assert reason and HOLD_TOKEN in reason


def test_substituted_but_verified_passes():
    assert _route_receipt_gate({"fed_route_receipt": _full("true", "VERIFIED")}) is None


def test_no_substitution_passes():
    assert _route_receipt_gate({"fed_route_receipt": _full("false", "NOT_DECLARED")}) is None


def test_unknown_substitution_does_not_fabricate_a_hold():
    """unknown ≠ true: the gate must not convert an unmeasured claim into a HOLD."""
    assert _route_receipt_gate({"fed_route_receipt": _full("unknown", "NOT_DECLARED")}) is None


def test_compact_ref_written_by_aaa_seal_holds():
    """/root/scripts/aaa-seal stores a compact ref, not the full receipt."""
    compact = {
        "path": "/tmp/fedrcpt.json",
        "sha256": "sha256:deadbeef",
        "served_model": "mimo-v2.6-flash",
        "substitution_state": "true",
        "authorization_state": "NOT_DECLARED",
    }
    reason = _route_receipt_gate({"fed_route_receipt": compact})
    assert reason and HOLD_TOKEN in reason


def test_no_receipt_passes():
    assert _route_receipt_gate({"observation": "something"}) is None
    assert _route_receipt_gate("evidence as a string") is None
    assert _route_receipt_gate(None) is None
