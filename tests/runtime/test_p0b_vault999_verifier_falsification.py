"""
P0-B VAULT999 Verifier Falsification Suite (isolated fixtures, zero prod touch).

Tests all 13 adversarial / boundary cases from AAA::INIT P0-B across BOTH:
  1. core.vault999.verify.verify_chain (legacy file-based verifier)
  2. arifosmcp.runtime.canonical_vault_chain.verify_chain (F004 canonical verifier)
  3. core.vault999.verify_live.verify_live_chain (empty-table false-green check)

Plus positive controls to prove valid chains verify cleanly as VERIFIED.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from arifosmcp.runtime import canonical_vault_chain as cvc
from core.vault999 import verify as legacy_verify
from core.vault999 import verify_live


@pytest.fixture
def vault_env(monkeypatch, tmp_path: Path):
    """Isolated vault dir + ephemeral HMAC key (never touches production)."""
    monkeypatch.setenv("ARIFOS_VAULT_HMAC_KEY", "test-isolated-ephemeral-hmac-key-p0b")
    monkeypatch.setenv("ARIFOS_VAULT_SIG_ENFORCE", "1")
    d = tmp_path / "vault999"
    d.mkdir()
    return d


def _build_canonical_chain(vault: Path, count: int = 3) -> list[dict]:
    rows = []
    for i in range(count):
        res = cvc.append_receipt(
            actor_id="arifos",
            session_id=f"sess-p0b-{i}",
            operation_id=f"op-p0b-{i}",
            tool_name="verify_test",
            result_hash=f"sha256:{'a' * 63}{i}",
            vault_dir=vault,
        )
        assert res.ok and res.receipt is not None
        rows.append(res.receipt)
    return rows


def _build_legacy_linked_jsonl(path: Path, count: int = 3) -> list[dict]:
    """Build a valid prev_hash -> sha256 linked legacy JSONL ledger."""
    entries = []
    prev = "genesis"
    for i in range(1, count + 1):
        entry = {
            "seq": i,
            "id": f"leg-{i}",
            "prev_hash": prev,
            "sha256": f"sha256:{str(i) * 64}",
            "verdict": "SEAL",
        }
        entries.append(entry)
        prev = entry["sha256"]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return entries


# ── Positive Controls ─────────────────────────────────────────────────────────


def test_positive_control_canonical_chain_verified(vault_env: Path):
    rows = _build_canonical_chain(vault_env, 3)
    cp = {"seq": rows[1]["sequence"], "hash": rows[1]["receipt_hash"]}
    res = cvc.verify_chain(vault_env, scope="canonical", trusted_checkpoint=cp)
    assert res.verified is True
    assert res.verification_state == "VERIFIED"
    assert res.entries == 3
    assert res.signed_entries == 3


def test_positive_control_legacy_file_verifier_verified(tmp_path: Path):
    fp = tmp_path / "outcomes.jsonl"
    entries = _build_legacy_linked_jsonl(fp, 3)
    cp = {"seq": 2, "hash": entries[1]["sha256"]}
    res = legacy_verify.verify_chain(str(fp), trusted_checkpoint=cp)
    assert res["valid"] is True
    assert res["verification_state"] == "VERIFIED"
    assert res["chain_broken"] is False
    assert res["checked_chained_entries"] == 3


# ── 13 P0-B Adversarial / Boundary Cases ──────────────────────────────────────


def test_01_single_byte_modification_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 3)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    e2 = json.loads(lines[1])
    e2["actor_id"] = "arifosX"
    lines[1] = json.dumps(e2)
    chain_p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.HASH_MISMATCH in r_canon.failure_classes

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["verification_state"] == "FAIL"
    assert r_leg["chain_broken"] is True


def test_02_deleted_record_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 3)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    chain_p.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.CHAIN_BREAK in r_canon.failure_classes

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["chain_broken"] is True


def test_03_reordered_records_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 3)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    chain_p.write_text("\n".join([lines[0], lines[2], lines[1]]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.CHAIN_BREAK in r_canon.failure_classes

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["chain_broken"] is True


def test_04_duplicate_entry_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 2)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    chain_p.write_text("\n".join([lines[0], lines[1], lines[1]]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.DUPLICATE_RECEIPT in r_canon.failure_classes

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["chain_broken"] is True


def test_05_truncated_history_fails(vault_env: Path):
    rows = _build_canonical_chain(vault_env, 3)
    cp = {"seq": rows[2]["sequence"], "hash": rows[2]["receipt_hash"]}
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    # Case A: truncated tail relative to trusted checkpoint
    chain_p.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical", trusted_checkpoint=cp)
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.CHECKPOINT_MISMATCH in r_canon.failure_classes

    r_leg = legacy_verify.verify_chain(str(chain_p), trusted_checkpoint=cp)
    assert r_leg["valid"] is False
    assert r_leg["chain_broken"] is True

    # Case B: truncated mid-line JSON byte truncation
    chain_p.write_text(lines[0] + "\n" + lines[1][:25] + "\n", encoding="utf-8")
    r_leg_corrupt = legacy_verify.verify_chain(str(chain_p))
    assert r_leg_corrupt["valid"] is False
    assert r_leg_corrupt["broken_count"] >= 1


def test_06_incorrect_predecessor_hash_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 2)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    e2 = json.loads(lines[1])
    e2["previous_hash"] = "sha256:" + "f" * 64
    e2["prev_hash"] = "sha256:" + "f" * 64
    chain_p.write_text("\n".join([lines[0], json.dumps(e2)]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["chain_broken"] is True


def test_07_invalid_signature_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 2)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    e2 = json.loads(lines[1])
    e2["signature"] = "hmac-sha256:" + "0" * 64
    chain_p.write_text("\n".join([lines[0], json.dumps(e2)]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.SIGNATURE_FAIL in r_canon.failure_classes


def test_08_unknown_signer_fails(vault_env: Path):
    _build_canonical_chain(vault_env, 2)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    e2 = json.loads(lines[1])
    e2["sig_key_id"] = "rogue-signer-99"
    chain_p.write_text("\n".join([lines[0], json.dumps(e2)]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "FAIL"
    assert cvc.GapClass.WRONG_KEY in r_canon.failure_classes


def test_09_wrong_epoch_or_post_canonical_unadmitted_not_verified(vault_env: Path):
    _build_canonical_chain(vault_env, 2)
    chain_p = vault_env / cvc.CHAIN_FILENAME
    lines = chain_p.read_text().splitlines()
    rogue_js_row = {
        "seq": 153,
        "prev_hash": "sha256:fake",
        "this_hash": "sha256:fake2",
        "epoch": "2026-12-13T23:16:02.590Z",
        "seal_version": 2,
        "event_type": "a2a.general",
        "actor": "FI-003",
        "signature": None,
    }
    chain_p.write_text("\n".join(lines + [json.dumps(rogue_js_row)]) + "\n", encoding="utf-8")

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.post_canonical_noncanonical == 1
    assert r_canon.verification_state != "VERIFIED"
    assert r_canon.verification_state in ("PARTIAL", "FAIL")


def test_10_wrong_ledger_schema_unverifiable(vault_env: Path):
    chain_p = vault_env / cvc.CHAIN_FILENAME
    chain_p.write_text(
        json.dumps({"hello": "world", "note": "arbitrary json without hashes"}) + "\n",
        encoding="utf-8",
    )

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["verification_state"] == "UNVERIFIABLE"

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "UNVERIFIABLE"


def test_11_empty_verification_scope_never_passes(vault_env: Path):
    # Case A: 0-byte file
    chain_p = vault_env / cvc.CHAIN_FILENAME
    chain_p.write_text("", encoding="utf-8")

    r_leg = legacy_verify.verify_chain(str(chain_p))
    assert r_leg["valid"] is False
    assert r_leg["verification_state"] == "UNVERIFIABLE"

    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is False
    assert r_canon.verification_state == "UNVERIFIABLE"

    # Case B: non-empty file with 0 canonical entries under scope="canonical"
    chain_p.write_text(
        json.dumps({"seq": 1, "this_hash": "sha256:abc", "seal_version": 2}) + "\n",
        encoding="utf-8",
    )
    r_zero_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_zero_canon.verified is False
    assert r_zero_canon.verification_state == "UNVERIFIABLE"

    # Case C: verify_live_chain with empty vault_seals table (mocked asyncpg)
    class _FakeConn:
        async def fetch(self, *args, **kwargs):
            return []

        async def close(self):
            return None

    import sys
    import types

    async def _connect(*args, **kwargs):
        return _FakeConn()

    fake_asyncpg = types.SimpleNamespace(connect=_connect)
    old = sys.modules.get("asyncpg")
    sys.modules["asyncpg"] = fake_asyncpg
    try:
        r_live = asyncio.run(verify_live.verify_live_chain(dsn="postgresql://fake/db"))
    finally:
        if old is not None:
            sys.modules["asyncpg"] = old
        else:
            sys.modules.pop("asyncpg", None)
    assert r_live["valid"] is False
    assert r_live["verification_state"] == "UNVERIFIABLE"


def test_12_stale_derived_head_detected_without_falsifying_chain(vault_env: Path):
    rows = _build_canonical_chain(vault_env, 3)
    # Write a stale head cache pointing to seq 1
    head_p = vault_env / cvc.HEAD_FILENAME
    head_p.write_text(
        json.dumps({"seq": 1, "hash": rows[0]["receipt_hash"], "derived": True}),
        encoding="utf-8",
    )
    r_canon = cvc.verify_chain(vault_env, scope="canonical")
    assert r_canon.verified is True
    assert r_canon.derived_head_stale is True


def test_13_alternative_history_against_trusted_checkpoint_fails(vault_env: Path):
    rows = _build_canonical_chain(vault_env, 2)
    trusted_cp = {"seq": rows[1]["sequence"], "hash": rows[1]["receipt_hash"]}

    # Construct a brand-new validly signed fork in a clean directory
    fork_dir = vault_env.parent / "fork_vault"
    fork_dir.mkdir()
    _build_canonical_chain(fork_dir, 2)  # different receipt_id/timestamp/hashes at seq 2!

    r_fork = cvc.verify_chain(fork_dir, scope="canonical", trusted_checkpoint=trusted_cp)
    assert r_fork.verified is False
    assert r_fork.verification_state == "FAIL"
    assert cvc.GapClass.CHECKPOINT_MISMATCH in r_fork.failure_classes


def test_keyless_verification_marks_unverifiable(vault_env: Path, monkeypatch):
    _build_canonical_chain(vault_env, 2)
    monkeypatch.delenv("ARIFOS_VAULT_HMAC_KEY", raising=False)
    monkeypatch.delenv("ARIFOS_VAULT_HMAC_KEY_FILE", raising=False)

    r_keyless = cvc.verify_chain(vault_env, scope="canonical")
    assert r_keyless.signed_unverifiable == 2
    assert r_keyless.verification_state == "UNVERIFIABLE"

    r_strict = cvc.verify_chain(vault_env, scope="canonical", require_sig_verification=True)
    assert r_strict.verified is False
    assert r_strict.verification_state == "UNVERIFIABLE"
