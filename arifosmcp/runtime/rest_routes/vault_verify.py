"""
vault_verify.py — Public VAULT verification endpoint.

Exposes two public surfaces:
  GET /999/verify           — clean JSON proof for external agents (HEAD hash + chain status)
  GET /.well-known/arifos-vault-verify.json — legacy manifest for older consumers

Both routes: PUBLIC, OBSERVE_ONLY, no session or token required.
No raw receipts, no private data, no internal traces.

F9 compliance: every claim on the /999 page is backed by a live, checkable value here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ── Canonical vault chain module (F-004) ─────────────────────────────────────
# Import deferred inside functions to avoid startup failures if vault dir is missing.
VAULT_DIR = Path("/root/.local/share/arifos/vault999")

# Canonical arifOS DID — surfaced as a module constant so the falsification
# contract has a single, machine-discoverable anchor. The Phase 4.1 slice
# does NOT mint a new DID; this is the documented identity at
# docs/CANONICAL_DID.md (also known as did:web:arifos.arif-fazil.com).
# Exposed here so future falsification fields (e.g. cross_verify_did) can
# read the value without an extra import. No key rotation, no new DID.
CANONICAL_DID_PLACEHOLDER: str = "did:web:arifos.arif-fazil.com"


def _run_verify() -> dict[str, Any]:
    """Run canonical chain verify using the F-004 module. Never raises."""
    try:
        from arifosmcp.runtime.canonical_vault_chain import (
            CHAIN_FILENAME,
            _sig_enforce,
            _vault_hmac_key,
            derive_head,
            parse_chain_lines,
            verify_chain,
        )

        result = verify_chain(VAULT_DIR, scope="canonical")
        head = derive_head(VAULT_DIR)

        # Option (c) §5: measure full-file population & writer posture (never hide
        # non-canonical/unsigned rows behind the 79-entry F004 canonical slice).
        chain_path = VAULT_DIR / CHAIN_FILENAME
        parsed_lines = parse_chain_lines(chain_path) if chain_path.exists() else []
        total_lines = len(parsed_lines)
        signed_rows = 0
        unsigned_rows = 0
        admissible_rows = 0
        _admissible_verdicts = {"PASS", "SEAL", "PASS_L11_VERIFIED"}
        for pl in parsed_lines:
            if pl.corrupt or pl.entry is None:
                continue
            entry = pl.entry
            has_sig = bool(
                entry.get("signature")
                or entry.get("signatures")
                or entry.get("actor_signature")
            )
            if has_sig:
                signed_rows += 1
            else:
                unsigned_rows += 1
            verdict_u = str(entry.get("verdict") or "").strip().upper()
            if has_sig and verdict_u in _admissible_verdicts:
                admissible_rows += 1
        parseable_rows = signed_rows + unsigned_rows
        file_population = {
            "total_lines": total_lines,
            "parseable_rows": parseable_rows,
            "corrupt_lines": sum(1 for pl in parsed_lines if pl.corrupt),
            "canonical_f004_entries": result.canonical_entries,
            "noncanonical_entries": result.historical_entries,
            "post_canonical_noncanonical": result.post_canonical_noncanonical,
            "signed_rows": signed_rows,
            "unsigned_rows": unsigned_rows,
            "admissible_signed_adjudicated": admissible_rows,
            "unadjudicated_or_unsigned": max(0, parseable_rows - admissible_rows),
        }
        writer_posture = {
            "canonical_writer": "canonical_vault_chain.append_receipt",
            "canonical_admission_policy": "signed_and_adjudicated_only",
            "scope_verified": "canonical_f004_only",
            "hmac_key": "present" if _vault_hmac_key() else "absent",
            "sig_enforce": "on" if _sig_enforce() else "warn",
            "mixed_writers_detected": result.post_canonical_noncanonical > 0,
        }

        # A gap without a stated reason is unfalsifiable: an auditor sees
        # "gap_count: 2, violation_reasons: []" and cannot act on either.
        gaps = [
            {
                "seq": g.seq,
                "line": getattr(g, "line_no", None),
                "class": str(g.gap_class),
                "mechanism": getattr(g, "mechanism", None),
                "detail": getattr(g, "detail", "") or "",
            }
            for g in result.gaps
        ]

        # verify_chain().head_seq is the last record's own sequence;
        # derive_head()["seq"] is the count of canonical entries. Two
        # different quantities shared one field name across the two public
        # endpoints (44 vs 61 on the same chain), so publish both by name.
        return {
            "ok": True,
            "verified": result.verified,
            "verification_state": result.verification_state,
            "derived_head_stale": result.derived_head_stale,
            "post_canonical_noncanonical": result.post_canonical_noncanonical,
            "status": str(result.status),
            "entries": result.entries,
            "canonical_entries": result.canonical_entries,
            "historical_entries": result.historical_entries,
            "corrupt_lines": result.corrupt_lines,
            "gap_count": len(result.gaps),
            "gaps": gaps,
            "posture": {
                "hmac_key": "present" if _vault_hmac_key() else "absent",
                "sig_enforce": "on" if _sig_enforce() else "warn",
            },
            "file_population": file_population,
            "writer_posture": writer_posture,
            "head_hash": result.head_hash or head.get("hash"),
            "head_seq": result.head_seq if result.head_seq is not None else head.get("seq"),
            "head_entry_seq": result.head_seq,
            "head_count_seq": head.get("seq"),
            "head_actor": head.get("actor"),
            "head_timestamp": head.get("timestamp"),
            "failure_classes": result.failure_classes,
            "ledger_path": result.ledger_path,
        }
    except Exception as exc:
        return {
            "ok": False,
            "verified": False,
            "status": "error",
            "error": str(exc),
            "head_hash": None,
            "head_seq": None,
        }


# ── /999/verify — the endpoint that makes §2 honest ──────────────────────────


def get_vault_proof() -> dict[str, Any]:
    """
    Public proof response for GET /999/verify.

    Returns the minimum necessary to make 999-CLAIM-001 externally falsifiable:
      - head_hash:    sha256 of the latest seal (embed this on the /999 page)
      - head_seq:     sequence number of latest seal (count of canonical seals)
      - verified:     True only if verify_chain() passes with zero gaps
      - chain_status: human-readable status string
      - verified_at:  ISO timestamp of this check

    An external agent can:
      1. Fetch this JSON → record head_hash + verified_at
      2. Fetch again the next day → compare head_hash (chain grew = activity)
      3. Compare head_hash across two INDEPENDENT live endpoints
         (this one + /aaa/api/seal-chain/head) — NOT against a static page
         that may have been cached or hand-edited.
      4. If verified=False, chain_integrity is broken → 999-CLAIM-001 falsified.
    """
    now = datetime.now(UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    v = _run_verify()

    # ── Predicate gate: verified must be false when there is no last seal ──
    # Chain structural integrity (no broken hash links) is necessary but not
    # sufficient. A chain with zero gaps and null last_seal has no provable
    # recent activity — asserting verified=true is a silent false positive.
    verified_structural = v.get("verified", False)
    last_seal_ts = v.get("head_timestamp")
    verified = verified_structural and last_seal_ts is not None

    # Staleness: surface-level flag if last seal is older than 7 days
    chain_staleness_hours: float | None = None
    if last_seal_ts is not None:
        try:
            if isinstance(last_seal_ts, str):
                last_dt = datetime.fromisoformat(last_seal_ts.replace("Z", "+00:00"))
                chain_staleness_hours = round((now - last_dt).total_seconds() / 3600, 1)
        except (ValueError, TypeError):
            pass

    violation_reasons: list[str] = []
    if verified_structural and last_seal_ts is None:
        violation_reasons.append("last_seal_null: chain has no dated seal entry")
    if chain_staleness_hours is not None and chain_staleness_hours > 168:
        violation_reasons.append(f"stale: last seal {chain_staleness_hours}h ago (>168h)")
    post_canon = v.get("post_canonical_noncanonical", 0)
    if post_canon:
        pop = v.get("file_population") or {}
        violation_reasons.append(
            f"unadmitted_post_canonical_rows: {post_canon} non-canonical rows follow the F004 canonical tail "
            f"(file total={pop.get('total_lines')}, unsigned={pop.get('unsigned_rows')})"
        )
    # Every published gap must carry its own reason. gap_count > 0 with an
    # empty violation_reasons list tells an auditor the chain is broken and
    # refuses to say where.
    for g in v.get("gaps", []):
        violation_reasons.append(
            f"{g['class']}@seq{g['seq']} (line {g['line']}): {g['detail']}".strip()
        )

    return {
        # ── Core proof (the one line that matters) ────────────────────────
        "head": v.get("head_hash"),
        "head_seq": v.get("head_seq"),
        # head_seq is ambiguous by history: one endpoint stamps the last
        # record's sequence, the other the count of canonical entries.
        # Publish both quantities under unambiguous names so a witness can
        # tell which number it is comparing.
        "head_entry_seq": v.get("head_entry_seq"),
        "head_count_seq": v.get("head_count_seq"),
        # ── Integrity ─────────────────────────────────────────────────────
        "verified": verified,
        "verification_state": v.get("verification_state", "UNKNOWN"),
        "derived_head_stale": v.get("derived_head_stale", False),
        "chain_status": v.get("status", "unknown"),
        "gap_count": v.get("gap_count", 0),
        "gaps": v.get("gaps", []),
        # verified=false under warn posture is a different claim from
        # verified=false under enforce posture; the posture is part of the
        # proof, not an implementation detail.
        "verifier_posture": v.get("posture", {}),
        "writer_posture": v.get("writer_posture", {}),
        "file_population": v.get("file_population", {}),
        "canonical_entries": v.get("canonical_entries", 0),
        # ── Metadata ──────────────────────────────────────────────────────
        "last_seal": last_seal_ts,
        "last_actor": v.get("head_actor"),
        "verified_at": now_iso,
        "chain_staleness_hours": chain_staleness_hours,
        "violation_reasons": violation_reasons,
        "public": True,
        "vault": "VAULT999",
        "constitution": "F1–F13",
        # ── Falsification ─────────────────────────────────────────────────
        # 2026-07-25 (Phase 4.1 of silk-speed-jericho): cross-verification
        # is now against an INDEPENDENT live public reading — the AAA cockpit's
        # /api/seal-chain/head endpoint — not against a static HTML element
        # that the page itself renders. A static embed becomes stale after
        # the next seal and so cannot falsify anything by itself.
        "falsification": {
            "how_to_falsify_001": (
                "Record head_hash now. Alter any sealed record. "
                "Fetch /999/verify again — chain_status will show GAPS_FOUND "
                "and verified will be False. This breaks 999-CLAIM-001."
            ),
            "how_to_cross_verify": (
                "Compare the head_hash returned by this endpoint with the "
                "head_hash returned independently by GET "
                "https://aaa.arif-fazil.com/api/seal-chain/head. "
                "Both endpoints read the same underlying seal chain "
                "(/root/.local/share/arifos/vault999/seal_chain_head.json) "
                "but are served by independent processes (arifOS :8088 vs "
                "AAA :3001). They must match within one seal cycle "
                "(seconds). A persistent mismatch means either endpoint is "
                "stale, the chain has diverged, or one host is being served "
                "cached/transitional data. Use ONLY the two live endpoints "
                "named in cross_verify_endpoint — never any embedded or "
                "rendered value on a web page, which is a display "
                "convenience and goes stale after the next seal."
            ),
            "cross_verify_endpoint": "https://aaa.arif-fazil.com/api/seal-chain/head",
            "cross_verify_owner": "AAA cockpit (:3001)",
            "companion": "https://arif-fazil.com/000/",
        },
        # ── Internal (not exposed on page, but available to agents) ───────
        "_meta": {
            "failure_classes": v.get("failure_classes", {}),
            "corrupt_lines": v.get("corrupt_lines", 0),
            "historical_entries": v.get("historical_entries", 0),
            "ledger": v.get("ledger_path", str(VAULT_DIR / "seal_chain.jsonl")),
        },
    }


# ── /.well-known/arifos-vault-verify.json — legacy surface ───────────────────


def get_vault_verification_manifest() -> dict[str, Any]:
    """Legacy manifest for /.well-known/arifos-vault-verify.json consumers."""
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    v = _run_verify()

    manifest: dict[str, Any] = {
        "endpoint": "/.well-known/arifos-vault-verify.json",
        "spec_version": "vault-verify.v2",
        "generated_at": now,
        "access": "PUBLIC — OBSERVE_ONLY, no session or token required",
        "chain": {
            "total_entries": v.get("entries", 0),
            "canonical_entries": v.get("canonical_entries", 0),
            "historical_entries": v.get("historical_entries", 0),
            "corrupt_lines": v.get("corrupt_lines", 0),
            "chain_integrity": (
                "VERIFIED" if v.get("verified") else f"DEGRADED — {v.get('status', 'unknown')}"
            ),
            "gap_count": v.get("gap_count", 0),
            "head_hash": v.get("head_hash"),
            "head_seq": v.get("head_seq"),
            "head_actor": v.get("head_actor"),
            "head_timestamp": str(v.get("head_timestamp", "unknown"))[:19],
            "failure_classes": v.get("failure_classes", {}),
        },
        "verification": {
            "how_to_verify": [
                "1. GET /999/verify — machine-readable proof (head hash, chain status)",
                "2. Record head_hash + verified_at",
                "3. Fetch again tomorrow — compare head_hash (chain grew = activity proof)",
                "4. verified=False means chain_integrity is broken (CLAIM-001 falsified)",
                "5. Cross-verify: compare head_hash with the independent public "
                "reading at GET https://aaa.arif-fazil.com/api/seal-chain/head. "
                "Both endpoints read the same seal chain but are served by "
                "different processes (arifOS :8088 vs AAA :3001). Do NOT "
                "cross-verify against a static HTML element on this page — "
                "a static embed becomes stale after the next seal and is not "
                "a witness on its own.",
            ],
            "canonical_endpoint": "/999/verify",
            "cross_verify_endpoint": "https://aaa.arif-fazil.com/api/seal-chain/head",
            "cross_verify_owner": "AAA cockpit (:3001)",
            "operator_endpoints": {
                "verify": "/api/observatory/v1/seal/verify",
                "replay": "/api/observatory/v1/seal/replay",
            },
            "auth_required_for_operator": "X-Op-Token header (SHA-256 hash verified)",
        },
    }
    return manifest


# ── FastAPI / Starlette route handlers ───────────────────────────────────────


async def vault_proof_endpoint(request: Any) -> Any:
    """ASGI handler: GET /999/verify — clean public proof."""
    from starlette.responses import JSONResponse

    proof = get_vault_proof()
    return JSONResponse(
        proof,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=60",  # 60s — proof should be fresh
        },
    )


async def vault_verify_endpoint(request: Any) -> Any:
    """ASGI handler: GET /.well-known/arifos-vault-verify.json — legacy manifest."""
    from starlette.responses import JSONResponse

    manifest = get_vault_verification_manifest()
    return JSONResponse(
        manifest,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=300",
        },
    )
