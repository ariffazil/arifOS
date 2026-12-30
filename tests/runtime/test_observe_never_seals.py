"""Negative tests: OBSERVE-class tools never emit SEAL (2026-12-31).

Regression: telemetry ledger showed arif_observe verdict=SEAL for verified
actors 333-AGI and opencode (2026-12-30T18:46Z..19:20Z).
"""

from arifosmcp.runtime.tools import (
    _derive_affordance_verdict,
    _get_affordance_contract,
)


def test_observe_seal_narrowed_for_verified_actor():
    aff = _get_affordance_contract("arif_observe")
    assert _derive_affordance_verdict("arif_observe", "SEAL", aff) == "OBSERVE_ONLY"


def test_observe_synthetic_contract_seal_narrowed():
    aff = {"action_class": "OBSERVE", "output_is_approval": False}
    assert _derive_affordance_verdict("x", "SEAL", aff) == "OBSERVE_ONLY"


def test_observe_failclosed_verdicts_untouched():
    aff = _get_affordance_contract("arif_observe")
    for v in ("VOID", "SABAR", "OBSERVE_ONLY", "DEGRADED"):
        assert _derive_affordance_verdict("arif_observe", v, aff) == v


def test_approval_surface_may_still_seal():
    aff = {"action_class": "OBSERVE", "output_is_approval": True}
    assert _derive_affordance_verdict("x", "SEAL", aff) == "SEAL"


def test_seal_class_tool_not_narrowed():
    aff = _get_affordance_contract("arif_seal")
    assert _derive_affordance_verdict("arif_seal", "SEAL", aff) == "SEAL"
