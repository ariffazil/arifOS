"""
VAULT999 Hash-Chain Verifier — canonical audit replay engine.

Forged 2026-08-02: External audit (Claude Opus) found vault_replay=false
and receipt_chain_valid=false because the import path was wrong and the
function name didn't match.

Forged 2026-08-31: Added verify_live.verify_live_chain() for Postgres
vault_seals, but left file-based verify_chain() vacuous (never set
chain_broken=True).

Repaired 2026-12-14 (AAA::INIT P0-B): File-based verify_chain() now
enforces non-empty verification scope, hash-field presence, predecessor
hash continuity, duplicate/sequence checks, F004 digest recomputation,
and optional trusted_checkpoint verification, returning explicit
verification_state in {VERIFIED, FAIL, UNVERIFIABLE, PARTIAL}.

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

import asyncio
import hashlib
import json
import os
import time
from typing import Any


# Canonical vault path (symlink /root/VAULT999 → /root/arifOS/VAULT999/outcomes.jsonl)
_VAULT_PATH = os.environ.get(
    "VAULT999_PATH",
    "/root/arifOS/VAULT999/outcomes.jsonl",
)

# Legacy paths for backward compat
_LEGACY_PATHS = [
    "/root/arifOS/VAULT999/vault999.jsonl",
    "/root/arifOS/VAULT999/SEALED_EVENTS.jsonl",
    "/root/arifOS/VAULT999/SEALED_EVENTS_v2.jsonl",
]


def _hash_entry(entry: dict[str, Any], prev_hash: str = "") -> str:
    """Compute SHA-256 of a vault entry, chained with previous hash.

    Retained for legacy file-based ledger verification. The authoritative
    source of truth is now Postgres `vault_seals` — see verify_live.py.
    """
    payload = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    chain_input = f"{prev_hash}:{payload}"
    return hashlib.sha256(chain_input.encode()).hexdigest()


def _bare_hash(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    return s[7:] if s.startswith("sha256:") else s


def verify_chain(
    vault_path: str | None = None,
    *,
    trusted_checkpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify the file-based JSONL ledger (fail-closed on empty/schema-less/tampered chains).

    For live Postgres vault_seals verification, use verify_live_sync() / verify_live_chain().
    """
    path = vault_path or _VAULT_PATH
    if not os.path.exists(path):
        return {
            "valid": False,
            "verification_state": "UNVERIFIABLE",
            "chain_length": 0,
            "checked_chained_entries": 0,
            "broken_count": 0,
            "chain_broken": False,
            "head_hash": "",
            "failure_reasons": ["vault_file_not_found"],
            "verified_at": time.time(),
            "vault_path": path,
            "error": "vault_file_not_found",
        }

    entries: list[dict[str, Any]] = []
    broken_count = 0
    failure_reasons: list[str] = []

    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                broken_count += 1
                failure_reasons.append("json_decode_error")
                continue
            if not isinstance(parsed, dict):
                broken_count += 1
                failure_reasons.append("non_object_json_row")
                continue
            entries.append(parsed)

    if not entries:
        state = "FAIL" if broken_count > 0 else "UNVERIFIABLE"
        if broken_count == 0:
            failure_reasons.append("empty_verification_scope")
        return {
            "valid": False,
            "verification_state": state,
            "chain_length": 0,
            "checked_chained_entries": 0,
            "broken_count": broken_count,
            "chain_broken": broken_count > 0,
            "head_hash": "",
            "failure_reasons": sorted(set(failure_reasons)),
            "verified_at": time.time(),
            "vault_path": path,
        }

    try:
        from arifosmcp.runtime.canonical_vault_chain import compute_receipt_hash as _compute_f004_hash
    except Exception:
        _compute_f004_hash = None

    chain_broken = broken_count > 0
    prev_stored_hash: str | None = None
    checked_chained_entries = 0
    seen_ids: set[str] = set()
    seen_seqs: set[int] = set()
    last_seq: int | None = None
    seq_hashes: dict[int, str] = {}
    head_hash = ""

    for entry in entries:
        stored_hash = (
            entry.get("receipt_hash")
            or entry.get("this_hash")
            or entry.get("chain_hash")
            or entry.get("sha256")
            or entry.get("hash")
        )
        stored_prev = entry.get("previous_hash") or entry.get("prev_hash")
        seq_val = entry.get("sequence", entry.get("seq"))
        rid = (
            entry.get("receipt_id")
            or entry.get("id")
            or entry.get("decision_reference")
            or entry.get("operation_id")
        )

        if rid is not None and str(rid).strip():
            rid_s = str(rid).strip()
            if rid_s in seen_ids:
                chain_broken = True
                broken_count += 1
                failure_reasons.append("duplicate_receipt_id")
            seen_ids.add(rid_s)

        if isinstance(seq_val, int) and not isinstance(seq_val, bool):
            if seq_val in seen_seqs or (last_seq is not None and seq_val <= last_seq):
                chain_broken = True
                broken_count += 1
                failure_reasons.append("duplicate_or_reordered_sequence")
            seen_seqs.add(seq_val)
            last_seq = seq_val

        bare_stored = _bare_hash(stored_hash)
        if not bare_stored:
            prev_stored_hash = None
            continue

        checked_chained_entries += 1
        head_hash = str(stored_hash).strip()
        if isinstance(seq_val, int) and not isinstance(seq_val, bool):
            seq_hashes[seq_val] = head_hash

        # Recompute canonical F004 digest when F004 body fields are present
        if (
            _compute_f004_hash is not None
            and entry.get("receipt_hash")
            and all(k in entry for k in ("sequence", "previous_hash", "timestamp", "actor_id"))
        ):
            expected_digest = _compute_f004_hash(entry)
            if _bare_hash(expected_digest) != _bare_hash(entry.get("receipt_hash")):
                chain_broken = True
                broken_count += 1
                failure_reasons.append("payload_hash_mismatch")

        bare_prev = _bare_hash(stored_prev)
        if prev_stored_hash is not None:
            if not bare_prev or bare_prev != prev_stored_hash:
                chain_broken = True
                broken_count += 1
                failure_reasons.append("prev_hash_mismatch")

        prev_stored_hash = bare_stored

    if trusted_checkpoint is not None:
        cp_seq = trusted_checkpoint.get("seq")
        cp_hash = _bare_hash(trusted_checkpoint.get("hash"))
        got_cp = _bare_hash(seq_hashes.get(cp_seq)) if isinstance(cp_seq, int) else None
        if not cp_hash or not got_cp or got_cp != cp_hash:
            chain_broken = True
            broken_count += 1
            failure_reasons.append("checkpoint_mismatch")

    if checked_chained_entries == 0 and not chain_broken:
        verification_state = "UNVERIFIABLE"
        failure_reasons.append("wrong_ledger_schema_no_hash_fields")
    elif chain_broken or broken_count > 0:
        verification_state = "FAIL"
    elif checked_chained_entries < len(entries):
        verification_state = "PARTIAL"
    else:
        verification_state = "VERIFIED"

    valid = verification_state == "VERIFIED"
    formatted_head = head_hash if (not head_hash or ":" in head_hash) else f"sha256:{head_hash}"

    return {
        "valid": valid,
        "verification_state": verification_state,
        "chain_length": len(entries),
        "checked_chained_entries": checked_chained_entries,
        "broken_count": broken_count,
        "chain_broken": chain_broken,
        "head_hash": formatted_head,
        "failure_reasons": sorted(set(failure_reasons)),
        "verified_at": time.time(),
        "vault_path": path,
    }


def verify_live_sync() -> dict[str, Any]:
    """Synchronous wrapper around the authoritative live verifier."""
    from .verify_live import verify_live_chain

    return asyncio.run(verify_live_chain())


def get_head_hash(vault_path: str | None = None) -> str:
    """Return the current VAULT999 head hash.

    For the live Postgres vault, delegates to verify_live_chain().
    For file-based legacy ledgers, uses the file chain.
    """
    result = verify_live_sync()
    if result.get("error"):
        # fallback to file
        return verify_chain(vault_path).get("head_hash", "")
    return result.get("head", {}).get("chain_hash", "")


def verify_vault_chain(vault_file_path: str) -> tuple[int, int]:
    """Legacy API — returns (valid_count, broken_count)."""
    result = verify_chain(vault_file_path)
    if result.get("error"):
        return 0, 0
    return result["chain_length"], result["broken_count"]


def main() -> None:
    print("=" * 48)
    print(" VAULT999 HASH-CHAIN VERIFIER (legacy + live)")
    print("=" * 48)

    print("\n[live — authoritative Postgres vault_seals]")
    live = verify_live_sync()
    if live.get("error"):
        print(f"  ERROR: {live['error']}")
    else:
        head = live.get("head") or {}
        print(f"  Entries:    {live['chain_length']}")
        print(f"  Mismatches: {live['mismatch_count']}")
        print(f"  Orphan prev: {live.get('orphan_prev_count', 0)}")
        print(f"  Valid:      {live['valid']}")
        print(f"  Chain rules: {live.get('chain_conventions', {})}")
        print(f"  Epoch forms: {live.get('epoch_conventions', {})}")
        print(f"  Head id:    {head.get('id')}")
        print(f"  Head chain: {head.get('chain_hash', '')[:48]}...")

    print("\n[legacy file-based paths]")
    paths = [_VAULT_PATH] + _LEGACY_PATHS
    for path in paths:
        if not os.path.exists(path):
            continue
        result = verify_chain(path)
        print(f"\n  Vault: {path}")
        print(f"    Entries:     {result['chain_length']}")
        print(f"    Broken:      {result['broken_count']}")
        print(f"    Chain valid: {result['valid']}")
        print(f"    Head hash:   {result['head_hash'][:48]}...")

    print("\n" + "=" * 48)


if __name__ == "__main__":
    main()
