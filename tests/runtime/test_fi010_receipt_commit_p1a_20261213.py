"""FI-010 Slice 1 (P1a) — Cryptographic ACT-to-receipt join & verification tests.

Proves in isolated tmp_path stores (zero live /var/lib/arifos/ mutations):
  1. Idempotent ALTER TABLE migration on pre-P1a f6_execution_attempts schema.
  2. (a) Valid HMAC-SHA256 signed commit -> 200 VERIFIED_SIGNED + DB join + post-exec act_decision_event.v1 row.
  3. Valid Ed25519 signed commit -> 200 VERIFIED_SIGNED, forged Ed25519 -> 403 INVALID_SIGNATURE.
  4. (b) Forged HMAC signature -> 403 INVALID_SIGNATURE.
  5. (c) Missing signature -> 403 MISSING_SIGNATURE & invalid sig_alg -> 403 INVALID_SIG_ALG.
  6. (d) Unconsumed nonce -> 403 NONCE_NOT_CONSUMED.
  7. (e) Actor / action / resource / receipt_hash mismatches -> 403 REJECT.
  8. Loopback & auth guards (401 unauthenticated, 403 EXTERNAL_PROXY_FORBIDDEN).
  9. Cross-language Python <-> A-FORGE canonicalReceiptHash + HMAC signature parity.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from arifosmcp.runtime.f6.authority_binding import (
    ActionRequest,
    BindingStore,
    canonical_receipt_hash,
    check_binding,
)
from arifosmcp.runtime.f6.execution_boundary import (
    canonical_action_fingerprint,
    issue_authority_binding,
)


def _signed_headers(secret: str, body: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.{raw.decode('utf-8')}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return raw, {
        "Content-Type": "application/json",
        "X-ArifOS-Binding-Timestamp": ts,
        "X-ArifOS-Binding-Signature": sig,
    }


def _issue_and_consume(
    store: BindingStore,
    *,
    consume: bool = True,
    seal_verdict_id: str = "SEAL-p1a-001",
    actor_id: str = "333-AGI",
    action: str = "write",
    resource: str = "repo/ok.py",
) -> dict:
    mhash = canonical_action_fingerprint({"action": action, "resource": resource})
    issued = issue_authority_binding(
        actor_id=actor_id,
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=[action],
        resource_patterns=[resource],
        seal_verdict_id=seal_verdict_id,
        approved_action_hash=mhash,
        consent_scope_id=None,
        store=store,
    )
    if consume:
        verdict = check_binding(
            ActionRequest(
                binding_id=issued["binding_id"],
                actor_id=actor_id,
                action=action,
                resource=resource,
                scope="arif_forge",
            ),
            store,
            state_guard=lambda _r, _b: (True, "ok"),
            consume_nonce=True,
        )
        assert verdict["decision"] == "ALLOW"
    return issued


def _build_commit_payload(
    *,
    binding_id: str,
    seal_verdict_id: str = "SEAL-p1a-001",
    act_fingerprint: str = "sha256:0123456789abcdef",
    actor_id: str = "333-AGI",
    action: str = "write",
    resource: str = "repo/ok.py",
    execution_state: str = "SUCCEEDED",
    receipt_id: str = "rcpt-p1a-001",
    effect_digest: str = "",
    secret: str = "",
) -> dict:
    rhash = canonical_receipt_hash(
        binding_id=binding_id,
        seal_verdict_id=seal_verdict_id,
        act_fingerprint=act_fingerprint,
        actor_id=actor_id,
        action=action,
        resource=resource,
        execution_state=execution_state,
        receipt_id=receipt_id,
        effect_digest=effect_digest,
    )
    sig = (
        hmac.new(secret.encode("utf-8"), rhash.encode("utf-8"), hashlib.sha256).hexdigest()
        if secret
        else ""
    )
    return {
        "binding_id": binding_id,
        "seal_verdict_id": seal_verdict_id,
        "act_fingerprint": act_fingerprint,
        "actor_id": actor_id,
        "action": action,
        "resource": resource,
        "execution_state": execution_state,
        "receipt_id": receipt_id,
        "effect_digest": effect_digest,
        "receipt_hash": rhash,
        "signature": sig,
        "sig_alg": "hmac-sha256",
    }


def test_p1a_01_idempotent_alter_table_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE f6_execution_attempts (
                attempt_id TEXT PRIMARY KEY,
                binding_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                session_id TEXT,
                seal_verdict_id TEXT,
                consent_scope_id TEXT,
                action TEXT NOT NULL,
                resource TEXT NOT NULL,
                state TEXT NOT NULL,
                receipt_id TEXT,
                receipt_status TEXT,
                effect_status TEXT,
                effect_evidence_json TEXT,
                error_detail TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        conn.commit()

    # Running BindingStore twice must upgrade idempotently without error
    BindingStore(db_path)
    BindingStore(db_path)
    with sqlite3.connect(db_path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(f6_execution_attempts)").fetchall()}
    assert {"act_fingerprint", "receipt_hash", "receipt_sig_status"}.issubset(cols)


def test_p1a_02_rest_commit_positive_and_mandatory_negatives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "p1a_bindings.db"
    ev_dir = tmp_path / "act_events"
    secret = "test-only-dummy-hmac-key-32-bytes"
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", secret)
    monkeypatch.setenv("ACT_DECISION_EVENT_DIR", str(ev_dir))

    from starlette.testclient import TestClient
    from arifosmcp.server import app

    store = BindingStore(db_path)
    issued = _issue_and_consume(store, consume=True)
    unconsumed = _issue_and_consume(store, consume=False, seal_verdict_id="SEAL-p1a-unconsumed")
    client = TestClient(app)

    # (a) Valid HMAC-SHA256 signed commit -> 200 VERIFIED_SIGNED
    good_body = _build_commit_payload(binding_id=issued["binding_id"], secret=secret)
    raw, hdrs = _signed_headers(secret, good_body)
    resp = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["status"] == "VERIFIED_SIGNED"
    assert data["receipt_sig_status"] == "VALID"
    assert data["ledger_appended"] is True

    attempts = store.list_attempts(issued["binding_id"])
    assert len(attempts) == 1
    assert attempts[0]["receipt_status"] == "VERIFIED_SIGNED"
    assert attempts[0]["receipt_sig_status"] == "VALID"
    assert attempts[0]["act_fingerprint"] == "sha256:0123456789abcdef"
    assert attempts[0]["receipt_hash"] == good_body["receipt_hash"]

    ev_files = list(ev_dir.glob("act_decisions_*.jsonl"))
    assert len(ev_files) == 1
    ev_row = json.loads(ev_files[0].read_text(encoding="utf-8").strip().splitlines()[-1])
    assert ev_row["schema"] == "act_decision_event.v1"
    assert ev_row["binding_id"] == issued["binding_id"]
    assert ev_row["receipt_id"] == "rcpt-p1a-001"
    assert ev_row["execution_state"] == "SUCCEEDED"

    # (b) Forged signature -> 403 REJECT
    forged = dict(good_body, signature="f" * 64)
    raw, hdrs = _signed_headers(secret, forged)
    r_forged = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert r_forged.status_code == 403
    assert r_forged.json()["status"] == "REJECT"
    assert r_forged.json()["reason_code"] == "INVALID_SIGNATURE"

    # (c) Missing signature -> 403 REJECT
    missing_sig = dict(good_body, signature="")
    raw, hdrs = _signed_headers(secret, missing_sig)
    r_missing = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert r_missing.status_code == 403
    assert r_missing.json()["reason_code"] == "MISSING_SIGNATURE"

    # Invalid sig_alg -> 403 REJECT
    bad_alg = dict(good_body, sig_alg="none")
    raw, hdrs = _signed_headers(secret, bad_alg)
    r_alg = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert r_alg.status_code == 403
    assert r_alg.json()["reason_code"] == "INVALID_SIG_ALG"

    # (d) Unconsumed nonce -> 403 REJECT
    unconsumed_body = _build_commit_payload(
        binding_id=unconsumed["binding_id"],
        seal_verdict_id="SEAL-p1a-unconsumed",
        secret=secret,
    )
    raw, hdrs = _signed_headers(secret, unconsumed_body)
    r_unconsumed = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert r_unconsumed.status_code == 403
    assert r_unconsumed.json()["reason_code"] == "NONCE_NOT_CONSUMED"

    # (e) Actor / action / resource / receipt_hash mismatches -> 403 REJECT
    for field_override, expected_code in [
        ({"actor_id": "rogue-actor"}, "ACTOR_MISMATCH"),
        ({"action": "delete"}, "ACTION_MISMATCH"),
        ({"resource": "repo/evil.py"}, "RESOURCE_MISMATCH"),
    ]:
        bad = _build_commit_payload(
            binding_id=issued["binding_id"],
            secret=secret,
            **field_override,
        )
        raw, hdrs = _signed_headers(secret, bad)
        r_mis = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
        assert r_mis.status_code == 403
        assert r_mis.json()["reason_code"] == expected_code

    tampered_hash = dict(good_body, receipt_hash="0" * 64)
    raw, hdrs = _signed_headers(secret, tampered_hash)
    r_hash = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert r_hash.status_code == 403
    assert r_hash.json()["reason_code"] == "RECEIPT_HASH_MISMATCH"

    # Auth & loopback proxy checks
    r_unauth = client.post("/kernel/f6/receipt/commit", json=good_body)
    assert r_unauth.status_code == 401
    raw, hdrs = _signed_headers(secret, good_body)
    hdrs["X-Forwarded-For"] = "8.8.8.8"
    r_proxy = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert r_proxy.status_code == 403
    assert r_proxy.json()["reason_code"] == "EXTERNAL_PROXY_FORBIDDEN"

    # Ensure zero rejected rows contaminated f6_execution_attempts
    assert len(store.list_attempts(issued["binding_id"])) == 1
    assert len(store.list_attempts(unconsumed["binding_id"])) == 0


def test_p1a_03_ed25519_receipt_verify_and_forged_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ed25519_bindings.db"
    ev_dir = tmp_path / "act_events_ed"
    secret = "test-only-dummy-hmac-key-32-bytes"
    priv = Ed25519PrivateKey.generate()
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")

    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", secret)
    monkeypatch.setenv("ACT_DECISION_EVENT_DIR", str(ev_dir))
    monkeypatch.setenv("ARIFOS_EXECUTOR_PUBKEYS_JSON", json.dumps({"exec-k1": pub_pem}))

    from starlette.testclient import TestClient
    from arifosmcp.server import app

    store = BindingStore(db_path)
    issued = _issue_and_consume(store, consume=True, seal_verdict_id="SEAL-ed-001")
    body = _build_commit_payload(
        binding_id=issued["binding_id"],
        seal_verdict_id="SEAL-ed-001",
        receipt_id="rcpt-ed-001",
    )
    sig_hex = priv.sign(body["receipt_hash"].encode("utf-8")).hex()
    body["signature"] = sig_hex
    body["sig_alg"] = "ed25519"
    body["key_id"] = "exec-k1"

    client = TestClient(app)
    raw, hdrs = _signed_headers(secret, body)
    ok_resp = client.post("/kernel/f6/receipt/commit", content=raw, headers=hdrs)
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "VERIFIED_SIGNED"

    # Forged Ed25519 signature -> 403 INVALID_SIGNATURE
    forged = dict(body, signature="00" * 64)
    raw_bad, hdrs_bad = _signed_headers(secret, forged)
    bad_resp = client.post("/kernel/f6/receipt/commit", content=raw_bad, headers=hdrs_bad)
    assert bad_resp.status_code == 403
    assert bad_resp.json()["reason_code"] == "INVALID_SIGNATURE"


def test_p1a_04_cross_language_receipt_hash_and_hmac_parity() -> None:
    node_bin = shutil.which("node")
    ts_js = Path(
        "/root/worktrees/fi-010-p1a-receipt-join/A-FORGE/dist/src/infrastructure/governance/bindingVerifier.js"
    )
    if not node_bin or not ts_js.is_file():
        pytest.skip("node or built A-FORGE bindingVerifier.js absent")

    secret = "test-only-dummy-hmac-key-32-bytes"
    sample = {
        "binding_id": "f6b-parity-1",
        "seal_verdict_id": "SEAL-parity-1",
        "act_fingerprint": "sha256:abcdef0123456789",
        "actor_id": "333-AGI",
        "action": "write",
        "resource": "repo/parity.py",
        "execution_state": "SUCCEEDED",
        "receipt_id": "rcpt-parity-1",
        "effect_digest": "",
    }
    py_hash = canonical_receipt_hash(**sample)
    py_sig = hmac.new(secret.encode("utf-8"), py_hash.encode("utf-8"), hashlib.sha256).hexdigest()

    script = (
        f'import {{ canonicalReceiptHash, signExecutionReceiptHmac }} from "{ts_js}";'
        f"const obj = {json.dumps(sample)};"
        f"const h = canonicalReceiptHash(obj);"
        f"const s = signExecutionReceiptHmac(h, {json.dumps(secret)});"
        "console.log(JSON.stringify({ h, s }));"
    )
    out = subprocess.check_output([node_bin, "--input-type=module", "-e", script], text=True).strip()
    ts_res = json.loads(out)
    assert ts_res["h"] == py_hash
    assert ts_res["s"] == py_sig
