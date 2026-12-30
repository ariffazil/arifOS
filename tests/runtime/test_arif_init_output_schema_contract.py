"""arif_init advertised outputSchema must accept what the producer returns.

P0 (2026-12-07): every MCP tool response is contractually required to carry
top-level `status, tool, result, meta, timestamp, nine_signal, reasons`
(arifosmcp/runtime/public_registry.py::_tool_output_schema). But:

  (a) the arif_init compact payload (verbosity=minimal, verbosity.py) omits
      result/meta/timestamp/nine_signal/reasons, and
  (b) the ingress UNKNOWN_PARAMETER rejection envelope omits the same keys.

So every schema-strict MCP client rejected EVERY arif_init response with
"-32602: data must have required property 'result'/'meta'/'timestamp'/'nine_signal'",
including the empty-argument call and the ingress rejection.

Judge for this work: this test. RED on the pre-fix tree, GREEN after the fix.
The fix is producer-side (one mechanism for every envelope, same as the
arif_seal envelope-compat work of 2026-11-23): fill ONLY the absent contract
keys — never alter a verdict, never rewrite a field the producer emitted.
"""

from __future__ import annotations

import json

from jsonschema import ValidationError, validate
import pytest

from arifosmcp.runtime.ingress_middleware import _unknown_parameter_rejection_result
from arifosmcp.runtime.public_registry import _tool_output_schema
from arifosmcp.runtime.verbosity import trim_for_verbosity

RSI_F8_MAX_BYTES = 2048  # arif_init minimal verbosity budget


def _arif_init_response() -> dict:
    """A realistic arif_init response envelope as the kernel produces it."""
    return {
        "status": "completed",
        "tool": "arif_init",
        "verdict": "HOLD",
        "effective_verdict": "HOLD",
        "session_id": "SEAL-contract-test",
        "session_token": "act_v1.contract.test",
        "actor": {
            "actor_id": "kimi-code/FI-008",
            "actor_verified": False,
            "authority_level": "OBSERVE_ONLY",
        },
        "actor_id": "kimi-code/FI-008",
        "actor_verified": False,
        "autonomy_band": "OBSERVE_ONLY",
        "authority": {"band": "OBSERVE_ONLY"},
        "allowed_next_verbs": ["arif_observe", "arif_route"],
        "mutation_allowed": False,
        "seal_allowed": False,
        "substrate_state": "HEALTHY",
        "federation_consensus": None,
        "drift": {
            "deployment_drift": False,
            "repo_head_in_sync": True,
            "deployed_commit": "32bea75",
        },
        "delta_S": 0.0,
        "call_hash": "0123456789abcdef",
        "trace_id": "trace-contract-test",
        "signature": "sig-contract-test",
        "next_safe_action": "arif_observe",
        "full_attestation_resource": "arifos://init/agent_init",
        "result": {"software_release": {"deployed_commit": "32bea75"}},
        "meta": {"nine_signal": {}},
        "timestamp": "2026-12-07T12:00:00+00:00",
    }


def test_compact_arif_init_response_validates_against_advertised_schema():
    compact = trim_for_verbosity(_arif_init_response(), "minimal")
    assert isinstance(compact, dict)
    validate(compact, _tool_output_schema("arif_init"))


def test_ingress_unknown_parameter_rejection_validates_against_advertised_schema():
    result = _unknown_parameter_rejection_result(
        tool_name="arif_init", unknown=["query", "mode"]
    )
    envelope = getattr(result, "structured_content", None)
    assert isinstance(envelope, dict), "ingress rejection must expose structured_content"
    validate(envelope, _tool_output_schema("arif_init"))


def test_ingress_rejection_of_any_tool_validates_against_its_schema():
    """The defect is generic: the rejection envelope must satisfy any tool schema."""
    result = _unknown_parameter_rejection_result(tool_name="arif_observe", unknown=["x"])
    envelope = getattr(result, "structured_content", None)
    validate(envelope, _tool_output_schema("arif_observe"))


def test_compact_arif_init_never_upgrades_the_signal():
    """status=OK must not become a SAFE signal the kernel never gave (F2)."""
    unmeasured = trim_for_verbosity(_arif_init_response(), "minimal")
    assert unmeasured["nine_signal"]["overall"]["en"] == "UNMEASURED"

    reading = {"overall": {"state": "SELAMAT_SEBATAS_PEMERHATIAN", "en": "SAFE_OBSERVE_ONLY"}}
    measured = trim_for_verbosity({**_arif_init_response(), "nine_signal": reading}, "minimal")
    assert measured["nine_signal"] == reading


def test_compact_arif_init_survives_a_second_trim():
    """The live path trims more than once; a later pass must not drop contract keys."""
    once = trim_for_verbosity(_arif_init_response(), "minimal")
    validate(trim_for_verbosity(once, "minimal"), _tool_output_schema("arif_init"))


def test_compact_arif_init_stays_inside_rsi_f8_budget():
    compact = trim_for_verbosity(_arif_init_response(), "minimal")
    size = len(json.dumps(compact, default=str).encode())
    assert size <= RSI_F8_MAX_BYTES, f"compact arif_init grew to {size} bytes (F8 budget {RSI_F8_MAX_BYTES})"


def test_schema_still_requires_the_envelope_anchor():
    """Guard against over-loosening the published contract: status+tool stay required."""
    with pytest.raises(ValidationError):
        validate({"tool": "arif_init"}, _tool_output_schema("arif_init"))


def test_schema_does_not_change_for_other_tools():
    """The fix is producer-side — the published schema must stay as it is."""
    other = _tool_output_schema("arif_observe")
    assert "result" in other.get("required", [])
    assert "meta" in other.get("required", [])
    assert "nine_signal" in other.get("required", [])
