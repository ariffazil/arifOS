"""arif_init mode=challenge must hand the nonce to the caller.

Scar 2026-12-31 (KVM8): the default compact contract in verbosity.py kept
`result` only for validate and HOLD/ERROR/VOID replies. A successful challenge
was issued server-side but the caller received no nonce, so the Ed25519 bind
could never complete, while meta.next_safe_action still said
"Sign signature_payload".
"""

from __future__ import annotations

from arifosmcp.runtime.verbosity import trim_for_verbosity


def _challenge_response(status: str = "OK") -> dict:
    return {
        "status": status,
        "tool": "arif_init",
        "verdict": "NOT_EVALUATED",
        "actor_id": "333-AGI",
        "actor_verified": False,
        "session_id": None,
        "mode": "challenge",
        "result": {
            "nonce": "test-nonce-abc",
            "expires_in_seconds": 120,
            "signature_payload": "333-AGI:test-nonce-abc",
            "actor_id": "333-AGI",
        },
        "meta": {
            "single_use": True,
            "next_safe_action": "Sign signature_payload and call mode=init once before expiry.",
        },
    }


def test_default_reply_carries_the_nonce() -> None:
    for verbosity in (None, "minimal", "standard"):
        out = trim_for_verbosity(_challenge_response(), verbosity)
        result = out.get("result") or {}
        assert result.get("nonce") == "test-nonce-abc", verbosity
        assert result.get("signature_payload") == "333-AGI:test-nonce-abc", verbosity
        assert result.get("expires_in_seconds") == 120, verbosity


def test_nonce_reply_carries_nothing_extra() -> None:
    out = trim_for_verbosity(_challenge_response(), None)
    assert set(out["result"]) <= {"nonce", "expires_in_seconds", "signature_payload"}


def test_blocked_challenge_never_leaks_a_nonce() -> None:
    for status in ("HOLD", "ERROR", "VOID"):
        out = trim_for_verbosity(_challenge_response(status), None)
        assert "nonce" not in (out.get("result") or {}), status
        assert out["verdict"] == "HOLD", status


def test_non_challenge_mode_is_not_rewritten_by_the_nonce_branch() -> None:
    """Only mode=challenge may hand out a nonce. An init/resume reply that
    happens to echo nonce + signature_payload must not be reduced to them."""
    for mode in ("init", "resume", "validate", "epoch", None):
        response = _challenge_response()
        if mode is None:
            response.pop("mode")
        else:
            response["mode"] = mode
        out = trim_for_verbosity(response, None)
        result = out.get("result") or {}
        assert "nonce" not in result, mode
        assert "signature_payload" not in result, mode


def test_live_challenge_path_end_to_end() -> None:
    """Real _arif_session_init → compact contract, for a registered actor if one resolves."""
    import pytest

    from arifosmcp.runtime.crypto_auth import is_registered_actor
    from arifosmcp.runtime.tools import _arif_session_init

    actor = "arif"  # always challengeable (sovereign map)
    raw = _arif_session_init(mode="challenge", actor_id=actor)
    if hasattr(raw, "__await__"):
        pytest.skip("async init path")
    raw = raw.model_dump() if hasattr(raw, "model_dump") else raw
    if not (isinstance(raw.get("result"), dict) and raw["result"].get("nonce")):
        pytest.skip(f"challenge not issued in this env (registered={is_registered_actor(actor)})")
    out = trim_for_verbosity(raw, None)
    assert (out.get("result") or {}).get("nonce") == raw["result"]["nonce"]
