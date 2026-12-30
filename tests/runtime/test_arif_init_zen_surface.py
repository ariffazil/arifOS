"""ZEN 2026-12-30 — arif_init surface truth (validate, handle, envelope, pointer).

Guards the audited defects:
  F1  validate/preflight/triage/canary replies were framed as a canary line in the
      default (compact) envelope and their semantic result was dropped;
  F1b resume on an unknown session said "Proceed";
  F-SEP an invalid mode said "Proceed";
  4b  validate must return {valid, claims, error, authority, expires_at} with no mint;
  4a  mode collapse: 5 canonical verbs, legacy names resolve as aliases;
  4d  pointer -> arifos://quickstart; session id doc = SEAL-<hex16>.
"""

from __future__ import annotations

import base64
import json

from arifosmcp.constitutional_map import CANONICAL_TOOLS
from arifosmcp.runtime.public_registry import _COMMON_PARAM_DOCS
from arifosmcp.runtime.tools import canonicalize_init_mode, ensure_standard_mcp_output
from arifosmcp.runtime.verbosity import trim_for_verbosity


def _tok(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"act_v2.{body}.sig"


def _validate_payload(valid: bool, sid: str = "SEAL-abc123", err=None) -> dict:
    claims = {"sid": sid, "actor": "333-AGI", "auth": "OBSERVE_ONLY", "exp": 1798597406}
    return {
        "status": "OK" if valid else "HOLD",
        "valid": valid,
        "claims": claims if valid else None,
        "error": err,
        "session_id": sid,
        "session_valid": valid,
        "validation_path": "verify_act",
        "authority": "OBSERVE_ONLY",
        "expires_at": "2026-12-30T03:30:00Z",
    }


def test_canonical_mode_aliases():
    assert canonicalize_init_mode("light")[0] == "init"
    assert canonicalize_init_mode("full")[0] == "init"
    assert canonicalize_init_mode("preflight")[0] == "validate"
    assert canonicalize_init_mode("triage")[0] == "validate"
    assert canonicalize_init_mode("canary")[0] == "validate"
    assert canonicalize_init_mode("status")[0] == "validate"
    assert canonicalize_init_mode("handover")[0] == "resume"
    assert canonicalize_init_mode("epoch_open")[0] == "epoch_open"
    assert canonicalize_init_mode("epoch_seal")[0] == "epoch_seal"
    assert canonicalize_init_mode("epoch", "open")[0] == "epoch_open"
    assert canonicalize_init_mode("epoch", "seal")[0] == "epoch_seal"
    for bad in (("epoch", None), ("opt_out", None), ("opt_out_profiling", None)):
        try:
            canonicalize_init_mode(*bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad}")


def test_constitutional_map_advertises_five_canonical_modes():
    assert CANONICAL_TOOLS["arif_init"]["modes"] == [
        "init",
        "resume",
        "validate",
        "epoch",
        "challenge",
    ]


def test_validate_success_is_not_framed_as_canary():
    out = ensure_standard_mcp_output("arif_init", _validate_payload(True))
    facts = " ".join(str(f) for f in (out.get("facts") or []))
    assert "canary" not in facts.lower()
    assert "Validation PASSED" in facts
    nsa = str(out.get("next_safe_action") or "")
    assert "Validated" in nsa


def test_validate_failure_frames_refusal():
    out = ensure_standard_mcp_output(
        "arif_init", _validate_payload(False, sid="SEAL-000", err="session_id not found or expired")
    )
    facts = " ".join(str(f) for f in (out.get("facts") or []))
    assert "Validation FAILED" in facts
    nsa = str(out.get("next_safe_action") or "")
    assert "Do not proceed" in nsa


def test_compact_validate_preserves_result_and_expires_at():
    token = _tok({"sid": "SEAL-abc123", "exp": 1798597406})
    resp = {
        "status": "OK",
        "tool": "arif_init",
        "verdict": "NOT_EVALUATED",
        "actor_id": "333-AGI",
        "actor_verified": False,
        "authority": "OBSERVE_ONLY",
        "session_id": "SEAL-abc123",
        "session_token": token,
        "next_safe_action": "Validated. Proceed to arif_observe or arif_think with this session.",
        "result": _validate_payload(True),
        "meta": {},
        "timestamp": "2026-12-30T00:00:00Z",
        "reasons": [],
    }
    out = trim_for_verbosity(resp, "minimal")
    assert out["result"]["valid"] is True
    assert out["result"]["claims"]["sid"] == "SEAL-abc123"
    assert out["expires_at"] and out["expires_at"].startswith("2026-12-")
    assert out["full_attestation_resource"] == "arifos://quickstart"


def test_compact_hold_is_not_laundered_to_ok():
    resp = {
        "status": "HOLD",
        "tool": "arif_init",
        "verdict": "NOT_EVALUATED",
        "effective_verdict": "NOT_EVALUATED",
        "actor_id": "333-AGI",
        "actor_verified": False,
        "authority": "OBSERVE_ONLY",
        "session_id": "SEAL-0000000000000000",
        "next_safe_action": "Do not proceed on this handle.",
        "result": {},
        "meta": {},
        "timestamp": "2026-12-30T00:00:00Z",
        "reasons": ["session_id not found"],
    }
    out = trim_for_verbosity(resp, "minimal")
    assert out["status"] == "HOLD"
    assert out["verdict"] == "HOLD"


def test_compact_unknown_mode_hold_not_ok():
    resp = {
        "status": "HOLD",
        "tool": "arif_init",
        "verdict": "HOLD",
        "actor_id": "333-AGI",
        "actor_verified": False,
        "authority": "OBSERVE_ONLY",
        "session_id": None,
        "next_safe_action": "Do not proceed.",
        "result": {},
        "meta": {},
        "timestamp": "2026-12-30T00:00:00Z",
        "reasons": ["Unknown mode: NOT_A_MODE"],
    }
    out = trim_for_verbosity(resp, "minimal")
    assert out["status"] == "HOLD"


def test_blocked_result_execution_state_reads_as_hold():
    resp = {
        "status": "completed",
        "tool": "arif_init",
        "verdict": "NOT_EVALUATED",
        "effective_verdict": "NOT_EVALUATED",
        "actor_id": "333-AGI",
        "actor_verified": False,
        "authority": "OBSERVE_ONLY",
        "session_id": "SEAL-0000000000000000",
        "next_safe_action": "Do not proceed on this handle.",
        "result": {
            "execution_state": "BLOCKED",
            "can_claim_success": False,
            "can_mutate": False,
            "reasons": ["session_id not found"],
        },
        "meta": {},
        "timestamp": "2026-12-30T00:00:00Z",
        "reasons": ["session_id not found"],
    }
    out = trim_for_verbosity(resp, "minimal")
    assert out["verdict"] == "HOLD"
    full = trim_for_verbosity(resp, "full")
    assert full["verdict"] == "HOLD"


def test_echo_canonical_never_adopts_stored_token():
    from arifosmcp.runtime.act_token import echo_canonical_session
    from arifosmcp.runtime.tools import _SESSIONS

    sid = "SEAL-echo-unit-test"
    _SESSIONS[sid] = {
        "session_id": sid,
        "actor_id": "owner-A",
        "session_token": "act_v2.stored.token",
        "authority": "OBSERVE_ONLY",
    }
    try:
        resp = {"status": "HOLD", "tool": "arif_init", "result": {}}
        out = echo_canonical_session(resp, session_id=sid, actor_id="attacker-B")
        assert not out.get("session_token")
        assert not (out.get("result") or {}).get("session_token")
    finally:
        _SESSIONS.pop(sid, None)


def test_resume_strips_session_token_and_blocks_other_actor():
    from arifosmcp.runtime.tools import _SESSIONS, _arif_session_init

    sid = "SEAL-resume-unit-test"
    _SESSIONS[sid] = {
        "session_id": sid,
        "actor_id": "owner-A",
        "session_token": "act_v2.stored.token",
        "authority": "OBSERVE_ONLY",
    }
    try:
        other = _arif_session_init(mode="resume", actor_id="attacker-B", session_id=sid)
        assert other.get("status") == "HOLD"
        own = _arif_session_init(mode="resume", actor_id="owner-A", session_id=sid)
        sess = (own.get("result") or {}).get("session") or {}
        assert "session_token" not in sess
        assert "session_token" not in own
    finally:
        _SESSIONS.pop(sid, None)


def test_validate_bare_sid_other_actor_fails_and_exposes_no_claims():
    from arifosmcp.runtime.tools import _SESSIONS, _arif_session_init

    sid = "SEAL-validate-unit-test"
    _SESSIONS[sid] = {
        "session_id": sid,
        "actor_id": "owner-A",
        "session_token": "act_v2.stored.token",
        "authority": "OBSERVE_ONLY",
    }
    try:
        other = _arif_session_init(mode="validate", actor_id="attacker-B", session_id=sid)
        assert other.get("valid") is False
        assert other.get("claims") is None
        own = _arif_session_init(mode="validate", actor_id="owner-A", session_id=sid)
        assert own.get("valid") is True
        assert own.get("claims") is None
    finally:
        _SESSIONS.pop(sid, None)


def test_session_id_doc_uses_seal_format():
    assert "SEAL-<hex16>" in _COMMON_PARAM_DOCS["session_id"]
    assert "sess-…" not in _COMMON_PARAM_DOCS["session_id"]
