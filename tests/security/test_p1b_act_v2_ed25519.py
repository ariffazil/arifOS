"""Hermetic tests for P1-B Asymmetric ACT v2 (Ed25519) in arifOS.

Zero production files or secrets are touched; ephemeral Ed25519 keypairs are
generated in-memory / tmp_path per test.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from arifosmcp.runtime import act_token
from arifosmcp.runtime.tools import _mask_sct_egress, _mask_sct_in_string


def _gen_ed25519_pair() -> tuple[str, str]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_p1b_mint_and_verify_ed25519_without_session_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    priv_pem, pub_pem = _gen_ed25519_pair()
    monkeypatch.delenv("ARIFOS_SESSION_SECRET", raising=False)
    monkeypatch.delenv("ARIFOS_SESSION_SECRET_FILE", raising=False)
    monkeypatch.setenv("ARIFOS_ACT_MINT_VERSION", "v2")
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "ed25519_only")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_KID", "test-kid-v2")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", pub_pem)

    token, claims = act_token.mint_act(
        sid="SEAL-p1b-0001",
        actor="333-agi",
        auth="LIMITED_MUTATE",
        av=True,
    )
    assert token.startswith("act_v2.")
    assert claims["act_v"] == 2
    assert claims["alg"] == "Ed25519"
    assert claims["kid"] == "test-kid-v2"
    assert isinstance(claims.get("jti"), str) and len(claims["jti"]) >= 16

    # Consumer verification uses public key only (strip private key from env)
    monkeypatch.delenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_FILE", "/nonexistent/issuer.pem")
    verified = act_token.verify_act(token, expected_actor="333-agi")
    assert verified is not None
    assert verified["sid"] == "SEAL-p1b-0001"
    assert verified["act_v"] == 2
    assert verified["alg"] == "Ed25519"

    standing = act_token.resolve_standing(
        session_token=token,
        session_id="SEAL-p1b-0001",
        actor_id="333-agi",
        allow_store=False,
    )
    assert standing.valid is True
    assert standing.source == "act"
    assert standing.authority == "LIMITED_MUTATE"


def test_p1b_tampered_payload_signature_and_wrong_key_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv_pem, pub_pem = _gen_ed25519_pair()
    _, wrong_pub_pem = _gen_ed25519_pair()
    monkeypatch.delenv("ARIFOS_SESSION_SECRET", raising=False)
    monkeypatch.setenv("ARIFOS_ACT_MINT_VERSION", "v2")
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "ed25519_only")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", pub_pem)

    token, _ = act_token.mint_act(sid="SEAL-p1b-0002", actor="333-agi", auth="LIMITED_MUTATE", av=True)
    prefix, payload_b64, sig_b64 = token.split(".")

    # Tamper payload (escalate auth to SOVEREIGN)
    claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    claims["auth"] = "SOVEREIGN"
    tampered_payload_b64 = _b64url_encode(
        json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    fc: list[str] = []
    assert act_token.verify_act(f"{prefix}.{tampered_payload_b64}.{sig_b64}", failure_code=fc) is None
    assert "L11_TOKEN_INVALID" in fc

    # Tamper signature bytes
    sig_raw = bytearray(_b64url_decode(sig_b64))
    sig_raw[0] ^= 0xFF
    bad_sig_b64 = _b64url_encode(bytes(sig_raw))
    fc = []
    assert act_token.verify_act(f"{prefix}.{payload_b64}.{bad_sig_b64}", failure_code=fc) is None
    assert "L11_TOKEN_INVALID" in fc

    # Truncated signature
    fc = []
    assert act_token.verify_act(f"{prefix}.{payload_b64}.{sig_b64[:20]}", failure_code=fc) is None
    assert "L11_TOKEN_INVALID" in fc

    # Wrong public key
    monkeypatch.delenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", wrong_pub_pem)
    fc = []
    assert act_token.verify_act(token, failure_code=fc) is None
    assert "L11_TOKEN_INVALID" in fc

    # Unknown kid in keyring
    monkeypatch.setenv("ARIFOS_ACT_ED25519_KEYRING_JSON", json.dumps({"other-kid": pub_pem}))
    fc = []
    assert act_token.verify_act(token, failure_code=fc) is None
    assert "L11_TOKEN_INVALID" in fc


def test_p1b_alg_confusion_and_hmac_with_pubkey_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv_pem, pub_pem = _gen_ed25519_pair()
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "dual")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", pub_pem)
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", "real-hmac-secret-for-dual-test")

    priv = serialization.load_pem_private_key(priv_pem.encode("utf-8"), password=None)
    assert isinstance(priv, Ed25519PrivateKey)

    # Forge act_v2 token claiming alg=HS256 signed by pub_pem bytes
    forged_claims = {
        "act_v": 2,
        "alg": "HS256",
        "kid": act_token.DEFAULT_ED25519_KID,
        "sid": "SEAL-alg-conf",
        "actor": "arif",
        "auth": "SOVEREIGN",
        "av": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
    }
    p_b64 = _b64url_encode(json.dumps(forged_claims, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    hs_sig = hmac.new(pub_pem.encode("utf-8"), f"act_v2.{p_b64}".encode("ascii"), hashlib.sha256).digest()
    # Pad to 64 bytes so length check passes too
    fake_64 = _b64url_encode(hs_sig + b"\x00" * 32)
    assert act_token.verify_act(f"act_v2.{p_b64}.{fake_64}") is None

    # Valid Ed25519 signature over act_v: 1 inside act_v2 prefix must also fail
    v1_claims = dict(forged_claims, act_v=1, alg="Ed25519")
    p_b64_v1 = _b64url_encode(json.dumps(v1_claims, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    ed_sig = _b64url_encode(priv.sign(f"act_v2.{p_b64_v1}".encode("ascii")))
    assert act_token.verify_act(f"act_v2.{p_b64_v1}.{ed_sig}") is None


def test_p1b_expired_and_nbf_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    priv_pem, pub_pem = _gen_ed25519_pair()
    monkeypatch.setenv("ARIFOS_ACT_MINT_VERSION", "v2")
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "ed25519_only")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", pub_pem)

    token, claims = act_token.mint_act(
        sid="SEAL-exp-test",
        actor="333-agi",
        auth="LIMITED_MUTATE",
        av=True,
        ttl=60,
    )
    fc: list[str] = []
    assert act_token.verify_act(token, now=float(claims["exp"]) + 10, failure_code=fc) is None
    assert "L11_TOKEN_EXPIRED" in fc
    assert act_token.verify_act(token, now=float(claims["nbf"]) - 10) is None


def test_p1b_dual_verify_window_and_cutover_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    priv_pem, pub_pem = _gen_ed25519_pair()
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", "legacy-hmac-secret-test-123456")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", pub_pem)

    v1_token, _ = act_token.mint_act(
        sid="SEAL-dual-v1",
        actor="333-agi",
        auth="LIMITED_MUTATE",
        av=True,
        version=1,
    )
    v2_token, _ = act_token.mint_act(
        sid="SEAL-dual-v2",
        actor="333-agi",
        auth="LIMITED_MUTATE",
        av=True,
        version=2,
    )
    assert v1_token.startswith("act_v1.")
    assert v2_token.startswith("act_v2.")

    # Dual window accepts both
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "dual")
    assert act_token.verify_act(v1_token) is not None
    assert act_token.verify_act(v2_token) is not None

    # Cutover rejects legacy HMAC v1 while accepting v2
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "ed25519_only")
    fc: list[str] = []
    assert act_token.verify_act(v1_token, failure_code=fc) is None
    assert "L11_LEGACY_HMAC_RETIRED" in fc
    standing = act_token.resolve_standing(
        session_token=v1_token,
        session_id="SEAL-dual-v1",
        actor_id="333-agi",
        allow_store=False,
    )
    assert standing.valid is False
    assert "retired" in standing.reason.lower()
    assert act_token.verify_act(v2_token) is not None


def test_p1b_mint_v2_without_private_key_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ARIFOS_ACT_MINT_VERSION", "v2")
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", "must-not-downgrade-to-hmac")
    monkeypatch.delenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_FILE", str(tmp_path / "missing.pem"))

    with pytest.raises(RuntimeError, match="private key"):
        act_token.mint_act(sid="SEAL-no-key", actor="333-agi", auth="LIMITED_MUTATE", av=True)


def test_p1b_f11_egress_redacts_act_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    priv_pem, _ = _gen_ed25519_pair()
    monkeypatch.setenv("ARIFOS_ACT_MINT_VERSION", "v2")
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", priv_pem)
    token, _ = act_token.mint_act(sid="SEAL-redact", actor="333-agi", auth="LIMITED_MUTATE", av=True)

    redacted_str = _mask_sct_in_string(f"bearer={token} done")
    assert token not in redacted_str
    assert "act_v2.<redacted:sha256:" in redacted_str

    egress = _mask_sct_egress({"session_token": token, "nested": {"msg": token}}, "arif_forge")
    assert token not in json.dumps(egress)
    assert egress["session_token"].startswith("act_v2.<redacted:sha256:")
    assert egress["nested"]["msg"].startswith("act_v2.<redacted:sha256:")


def test_p1b_http_binding_verify_ed25519_and_legacy_rejection(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.testclient import TestClient

    from arifosmcp.runtime.f6.authority_binding import BindingStore
    from arifosmcp.runtime.f6.execution_boundary import (
        canonical_action_fingerprint,
        issue_authority_binding,
    )
    from arifosmcp.server import app

    priv_pem, pub_pem = _gen_ed25519_pair()
    db_path = tmp_path / "bindings.db"
    legacy_secret = "legacy-secret-for-http-401-test"
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", legacy_secret)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.setenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM", pub_pem)

    manifest = {"action": "write", "resource": "repo/p1b.py"}
    mhash = canonical_action_fingerprint(manifest)
    binding = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/p1b.py"],
        approved_action_hash=mhash,
        store=BindingStore(db_path),
    )

    v1_tok, _ = act_token.mint_act(
        sid="SEAL-http-v1", actor="333-AGI", auth="LIMITED_MUTATE", av=True, version=1
    )
    v2_tok, _ = act_token.mint_act(
        sid="SEAL-http-v2", actor="333-AGI", auth="LIMITED_MUTATE", av=True, version=2
    )

    monkeypatch.delenv("ARIFOS_SESSION_SECRET", raising=False)
    monkeypatch.delenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM", raising=False)
    monkeypatch.setenv("ARIFOS_ACT_VERIFY_MODE", "ed25519_only")

    body_dict = {
        "binding_id": binding["binding_id"],
        "actor_id": "333-AGI",
        "action": "write",
        "resource": "repo/p1b.py",
        "scope": "arif_forge",
        "manifest": manifest,
        "approved_action_hash": mhash,
        "consume_nonce": False,
    }
    raw_body = json.dumps(body_dict)
    ts = str(int(time.time()))
    hmac_sig = hmac.new(
        legacy_secret.encode("utf-8"), f"{ts}.{raw_body}".encode("utf-8"), hashlib.sha256
    ).hexdigest()

    client = TestClient(app)

    # 1. Legacy HMAC header rejected 401
    r_hmac = client.post(
        "/kernel/f6/binding/verify",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-ArifOS-Binding-Timestamp": ts,
            "X-ArifOS-Binding-Signature": hmac_sig,
        },
    )
    assert r_hmac.status_code == 401
    assert r_hmac.json()["reason_code"] == "LEGACY_HMAC_RETIRED"

    # 2. Legacy Bearer act_v1 rejected 401
    r_v1 = client.post(
        "/kernel/f6/binding/verify",
        content=raw_body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {v1_tok}"},
    )
    assert r_v1.status_code == 401

    # 3. Tampered act_v2 rejected 401
    p0, p1, p2 = v2_tok.split(".")
    r_tamper = client.post(
        "/kernel/f6/binding/verify",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {p0}.{p1}.{'A' * len(p2)}",
        },
    )
    assert r_tamper.status_code == 401

    # 4. Valid Ed25519 act_v2 passes 200 without ARIFOS_SESSION_SECRET
    r_ok = client.post(
        "/kernel/f6/binding/verify",
        content=raw_body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {v2_tok}"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["valid"] is True
    assert r_ok.json()["decision"] == "ALLOW"
