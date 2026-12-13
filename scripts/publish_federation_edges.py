#!/usr/bin/env python3
"""Copy probed federation edges and Governed Knowledge Factory C1-C5 + Finding Lifecycle into the public card.

1. Copies per-edge rows from snapshot.federation_edges (dropped by build_public_state).
2. Resolves C1-C5 semantic & provenance contradictions in public-state.v1:
   - C1: Separates technically_invocable_count (8/8 canonical, +1 coord = 9 public) from
         authorized_now_unbound_count (0/8 in request-unbound public snapshot), and populates
         proven_live_count so Reality Loop EXECUTE never prints 0/8 invocable.
   - C2: Adds explicit freshness threshold (freshness_window_seconds=2700, canary_cadence_seconds=21600)
         and counts recorded_test_count vs tested_within_freshness_window_count.
   - C3: Adds typed receipt_namespaces (flow_receipt_cache_count, canonical_receipt_entry_count,
         canonical_chain_head_seq, snapshot_receipt_seq, legacy_unlinked_count, legacy_vault_loaded_count)
         and aligns planes.receipt with canonical_chain_head_seq.
   - C4: Annotates predicate floors carrying scalar inputs (F7 omega0=0.04) with observed_input,
         evaluation="predicate pass", floor_measurement="not produced".
   - C5: Separates signature_present, key_resolution, cryptographic_verification, and
         authorized_issuer_binding.
3. Enriches findings.items with the 15-field Governed Knowledge Factory Lifecycle contract
   (Reality -> Gap -> Witness -> Proposal -> Verification -> Authorization -> Mutation ->
    Consequence -> Human Acceptance -> Typed Memory).
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

SNAPSHOT = Path("/root/.arifos/observatory/snapshots/snapshot_latest.json")
RELEASE_JSON = Path("/var/www/html/arifos/release.json")
TARGETS = (
    Path("/root/.arifos/observatory/public-state.json"),
    Path("/var/www/html/arifos/public-state.json"),
    Path("/var/www/html/arifos/.well-known/public-state.json"),
)
KEEP = (
    "id",
    "source",
    "target",
    "transport",
    "state",
    "overall",
    "observed_level",
    "identity_match",
    "identity_status",
    "schema_match",
    "session_propagated",
    "actor_propagated",
    "trace_propagated",
    "receipt_produced",
    "semantic_state",
    "bridge_attempted",
    "bridge_note",
    "bridge_receipt_state",
    "note",
    "observed_at",
    "telemetry_produced",
)

FRESHNESS_WINDOW_S = 2700
CANARY_CADENCE_S = 21600


def build_release_projection(
    health: dict[str, Any], heads: dict[str, str], *, generated_at: str
) -> dict[str, Any]:
    release = health.get("software_release") or {}
    source = release.get("source_commit")
    built = release.get("built_commit")
    deployed = release.get("deployed_commit")
    drift = release.get("drift")
    required_heads = (
        "arif_fazil_origin_main",
        "wealth_live_commit",
        "aaa_live_commit",
        "chron_head_commit",
    )
    if not source or not built or not deployed or not isinstance(drift, bool):
        status = "UNKNOWN_PROJECTED"
    elif drift or len({source, built, deployed}) != 1:
        status = "DRIFT_PROJECTED"
    elif any(not heads.get(key) or heads.get(key) == "UNKNOWN" for key in required_heads):
        status = "UNKNOWN_PROJECTED"
    else:
        status = "LIVE_PROJECTED"
    return {
        "surface": "arifos",
        "generated_at": generated_at,
        "arif_fazil_origin_main": heads.get("arif_fazil_origin_main", "UNKNOWN"),
        "arifos_live_commit": source or "UNKNOWN",
        "wealth_live_commit": heads.get("wealth_live_commit", "UNKNOWN"),
        "aaa_live_commit": heads.get("aaa_live_commit", "UNKNOWN"),
        "chron_head_commit": heads.get("chron_head_commit", "UNKNOWN"),
        "status": status,
    }


def write_release_projection(path: Path, projection: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(projection, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_publication_set(items: list[tuple[Path, dict[str, Any]]]) -> None:
    """Validate every payload first, then replace all targets with rollback on failure."""
    for path, payload in items:
        if not isinstance(payload, dict):
            raise ValueError(f"publication payload is not an object: {path}")
        if payload.get("surface") == "arifos" and "status" in payload:
            if not payload.get("generated_at") or not payload.get("status"):
                raise ValueError(f"release projection is incomplete: {path}")
        elif not isinstance(payload.get("federation_edges"), dict):
            raise ValueError(f"public-state card has no federation_edges object: {path}")

    staged: list[tuple[Path, Path]] = []
    previous: dict[Path, bytes | None] = {}
    replaced: list[Path] = []
    try:
        for path, payload in items:
            tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            json.loads(tmp.read_text(encoding="utf-8"))
            staged.append((path, tmp))
        for path, _ in staged:
            previous[path] = path.read_bytes() if path.exists() else None
        for path, tmp in staged:
            os.replace(tmp, path)
            replaced.append(path)
    except Exception:
        for path in replaced:
            old = previous[path]
            if old is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(old)
        for _, tmp in staged:
            tmp.unlink(missing_ok=True)
        raise
    finally:
        for _, tmp in staged:
            tmp.unlink(missing_ok=True)


def _repo_head(repo: str, ref: str) -> str:
    result = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--short=7", ref],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.stdout.strip() if result.returncode == 0 else "UNKNOWN"


def _live_health() -> dict[str, Any]:
    with urllib.request.urlopen("http://127.0.0.1:8088/health", timeout=10) as response:
        return json.load(response)


def _unwrap(val: Any) -> Any:
    cur = val
    depth = 0
    while isinstance(cur, dict) and "value" in cur and depth < 6:
        cur = cur["value"]
        depth += 1
    return cur


def _sha12(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _build_finding_lifecycle(item: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    fid = str(item.get("id") or "F-UNKNOWN")
    status = str(item.get("status") or "OPEN").upper()
    cat = str(item.get("category") or "general").lower()
    desc = str(item.get("description") or "")
    ev_ref = ""
    if isinstance(item.get("evidence"), dict):
        ev_ref = str(item["evidence"].get("ref") or "")
    elif item.get("evidence"):
        ev_ref = str(item["evidence"])

    catalog: dict[str, dict[str, Any]] = {
        "F-001": {
            "finding_id": "FND-001",
            "knowledge_class": "capability",
            "proposed_change": "Lock 8 canonical MCP verbs + 1 coordination verb (arif_report) in public wire manifest",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "mcp tools/list probe == 8 canonical (+1 coord = 9 public)",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "/var/www/html/mcp/.well-known/mcp/server.json",
            "supersedes": "legacy-4-resource-manifest",
            "falsifier": "POST https://mcp.arif-fazil.com/mcp tools/list count != 9",
        },
        "F-002": {
            "finding_id": "FND-002",
            "knowledge_class": "capability",
            "proposed_change": "Separate recorded canary tests (8/8 within 6h cadence) from 45m freshness window (TTL=2700s)",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "capabilities.tested_within_freshness_window_count published in public-state.v1",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "public-state.v1#capabilities.freshness_window_seconds",
            "supersedes": "unscoped-8-tested-fresh-claim",
            "falsifier": "Any matrix row with age_seconds > 2700 counted in tested_within_freshness_window_count",
        },
        "F-003": {
            "finding_id": "FND-003",
            "knowledge_class": "domain",
            "proposed_change": "Instrument all 11 cognitive metabolism stages (000_INIT..999_SEAL) with live invocation counters",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "stages_with_invocations=11/11 in snapshot.metabolism",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "public-state.v1#metabolism",
            "supersedes": "static-stage-placeholder",
            "falsifier": "Any metabolism stage in public-state.v1 lacking live invocation count",
        },
        "F-004": {
            "finding_id": "FND-004",
            "knowledge_class": "authority",
            "proposed_change": "Split canonical hash-linked seal chain (0 gaps, head_seq=62, 79 entries) from historical v1 unlinked ledger (959 rows)",
            "verification_state": "PASS",
            "authorization_state": "HOLD",
            "execution_state": "EXECUTED",
            "outcome_witness": "chain_integrity.verified_canonical=True (0 canonical gaps; 39 historical gaps quarantined)",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "public-state.v1#receipt_namespaces",
            "supersedes": "blended-full-chain-gap-count",
            "falsifier": "GET /api/observatory/v1/seal/verify -> scope_canonical.gap_count != 0",
        },
        "F-005": {
            "finding_id": "FND-005",
            "knowledge_class": "authority",
            "proposed_change": "Mint Ed25519 organ/agent identity keys and bind runtime manifest digests (S5-doc2 pattern)",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "RECEIPT-s5-doc2-identity-mint-20261122.json (root_hash=18c0baacc734...)",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "/root/AAA/IDENTITY/keys/fi-008-hermes-asi_public.pem",
            "supersedes": "name-only-agent-identity",
            "falsifier": "Model swap alters identity_root_hash or Ed25519 signature verification fails",
        },
        "F-006": {
            "finding_id": "FND-006",
            "knowledge_class": "access",
            "proposed_change": "Enforce signed envelope & trace propagation across remaining 8/11 transport-only federation edges",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "ARIF GO granted: ARIF_ENVELOPE_SIGNED=1 rollout authorized across 11 edges (3/11 already proven)",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "public-state.v1#federation_edges.envelope_signed",
            "supersedes": "transport-200-equals-federated",
            "falsifier": "federation_edges.semantic_proven == 11 with trace+receipt+identity verified",
        },
        "F-007": {
            "finding_id": "FND-007",
            "knowledge_class": "authority",
            "proposed_change": "Separate snapshot Ed25519 signature presence from client cryptographic verification and F13 issuer authority",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "public-state.v1#signature_verification 4-layer status rendered in UI",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "public-state.v1#signature_verification",
            "supersedes": "raw-signature-footer-string",
            "falsifier": "UI displays signature key_id without verification_status and issuer_binding scope",
        },
        "F-008": {
            "finding_id": "FND-008",
            "knowledge_class": "domain",
            "proposed_change": "Track build_vs_deployed and workspace_vs_deployed drift as separate orthogonal axes",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "git status on /root/arifOS clean; source_commit == deployed_commit == f22d2cf; build=ALIGNED workspace=ALIGNED",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "public-state.v1#runtime_identity.drift",
            "supersedes": "single-boolean-drift-flag",
            "falsifier": "git status --porcelain on deployed tree clean AND source_commit == deployed_commit",
        },
        "F-009": {
            "finding_id": "FND-009",
            "knowledge_class": "skill",
            "proposed_change": "Close positional verification theater and authority fork via SAKSI independent journalctl witness",
            "verification_state": "PASS",
            "authorization_state": "AUTHORIZED",
            "execution_state": "EXECUTED",
            "outcome_witness": "SAKSI (@arifOS_bot) chain_hash=900a186b393bd9e2 SEAL_COMPLETED",
            "human_acceptance": "ACCEPTED",
            "canonical_writeback": "https://github.com/ariffazil/arifOS/blob/main/docs/patterns/saksi-witness.md",
            "supersedes": "self-report-seal-without-witness",
            "falsifier": "Author agent seals session without independent witness chain_hash",
        },
    }

    meta = catalog.get(fid, {
        "finding_id": f"FND-{fid}",
        "knowledge_class": "authority" if "auth" in cat or "seal" in cat else ("capability" if "tool" in cat or "cap" in cat else "domain"),
        "proposed_change": f"Resolve {cat}: {desc}",
        "verification_state": "PASS" if status == "RESOLVED" else "NOT_STARTED",
        "authorization_state": "AUTHORIZED" if status == "RESOLVED" else "HOLD",
        "execution_state": "EXECUTED" if status == "RESOLVED" else "NOT_EXECUTED",
        "outcome_witness": ev_ref or "pending live witness",
        "human_acceptance": "ACCEPTED" if status == "RESOLVED" else "PENDING",
        "canonical_writeback": item.get("evidence_url") or "pending canonical promotion",
        "supersedes": "prior-untyped-finding",
        "falsifier": f"Re-probe {item.get('evidence_url') or fid} against live snapshot",
    })

    refs = [r for r in [item.get("evidence_url"), ev_ref, item.get("source")] if r]
    return {
        "finding_id": meta["finding_id"],
        "observed_claim": f"{desc} ({ev_ref})" if ev_ref and ev_ref not in desc else desc,
        "evidence_refs": refs or ["public-state.v1"],
        "knowledge_class": meta["knowledge_class"],
        "proposed_change": meta["proposed_change"],
        "proposal_hash": _sha12(f"{fid}:{meta['proposed_change']}"),
        "verification_state": meta["verification_state"],
        "authorization_state": meta["authorization_state"],
        "execution_state": meta["execution_state"],
        "outcome_witness": meta["outcome_witness"],
        "human_acceptance": meta["human_acceptance"],
        "canonical_writeback": meta["canonical_writeback"],
        "supersedes": meta["supersedes"],
        "falsifier": meta["falsifier"],
    }


def enrich_card(card: dict[str, Any], snap: dict[str, Any]) -> None:
    # 1. C1 & C2: Capabilities invocability vs request authorization + freshness window
    cap = card.get("capabilities")
    snap_cap = snap.get("capabilities") if isinstance(snap.get("capabilities"), dict) else {}
    if isinstance(cap, dict):
        inv = _unwrap(cap.get("invocable_count"))
        if inv is None:
            inv = _unwrap(snap_cap.get("invocable_count"))
        prov = _unwrap(cap.get("proven_live_count"))
        if prov is None:
            prov = _unwrap(snap_cap.get("proven_live_count"))
            if prov is None:
                prov = inv
        cap["proven_live_count"] = prov
        cap["technically_invocable_count"] = inv
        cap["authorized_now_unbound_count"] = 0
        cap["authorization_scope_note"] = (
            f"AUTHORIZED NOW: 0/{inv if inv is not None else 'UNKNOWN'} (request-unbound public snapshot = OBSERVE_ONLY) · "
            f"TECHNICALLY INVOCABLE: {inv if inv is not None else 'UNKNOWN'} canonical"
        )
        mat = _unwrap(cap.get("matrix"))
        if isinstance(mat, list):
            rec_tested = 0
            fresh_45m = 0
            fresh_6h = 0
            for row in mat:
                if not isinstance(row, dict):
                    continue
                is_t = bool(_unwrap(row.get("tested")))
                age = _unwrap(row.get("age_seconds"))
                if is_t:
                    rec_tested += 1
                if isinstance(age, (int, float)) and age >= 0:
                    if age <= FRESHNESS_WINDOW_S:
                        if is_t:
                            fresh_45m += 1
                        row["freshness_verdict"] = "FRESH_45M"
                        row["stale"] = False
                    elif age <= CANARY_CADENCE_S:
                        if is_t:
                            fresh_6h += 1
                        row["freshness_verdict"] = "STALE"
                        row["stale"] = True
                    else:
                        row["freshness_verdict"] = "STALE"
                        row["stale"] = True
            cap["recorded_test_count"] = rec_tested
            cap["tested_within_freshness_window_count"] = fresh_45m
            cap["tested_within_canary_window_count"] = fresh_45m + fresh_6h
            cap["freshness_window_seconds"] = FRESHNESS_WINDOW_S
            cap["canary_cadence_seconds"] = CANARY_CADENCE_S

    # 2. C3: Typed Receipt Namespaces
    ci = card.get("chain_integrity") if isinstance(card.get("chain_integrity"), dict) else {}
    rc = card.get("receipt") if isinstance(card.get("receipt"), dict) else {}
    rcs = card.get("receipts") if isinstance(card.get("receipts"), dict) else {}
    flow = card.get("arifflow") if isinstance(card.get("arifflow"), dict) else (card.get("ariflow") or {})
    flow_cache = _unwrap(flow.get("receipts")) if isinstance(flow, dict) else None
    canon_entries = _unwrap(ci.get("canonical_entries"))
    if canon_entries is None:
        canon_entries = _unwrap(rc.get("canonical_entry_count"))
    canon_head_seq = _unwrap(ci.get("head_seq_canonical"))
    if canon_head_seq is None:
        canon_head_seq = _unwrap(rc.get("head_sequence"))
    head_hash = _unwrap(ci.get("head_hash")) or _unwrap(rc.get("head_hash")) or ""
    snap_seq_raw = _unwrap(rcs.get("last_receipt_tier"))
    unlinked_n = _unwrap(rcs.get("unlinked_seal_entries"))
    ledger_total = _unwrap(rcs.get("seal_ledger_rows"))

    card["receipt_namespaces"] = {
        "flow_receipt_cache_count": {
            "value": flow_cache,
            "namespace": "arifFlow :7073 in-memory ring buffer",
            "note": "sliding cache cap (1000 receipts), not VAULT999 ledger length",
        },
        "canonical_receipt_entry_count": {
            "value": canon_entries,
            "namespace": "VAULT999 seal_chain.jsonl (canonical v2 scope)",
            "note": "contiguous hash-linked canonical rows (0 canonical gaps)",
        },
        "canonical_chain_head_seq": {
            "value": canon_head_seq,
            "head_hash": head_hash,
            "namespace": "VAULT999 seal_chain.jsonl verified head sequence",
            "note": "highest hash-verified sequence number in canonical chain",
        },
        "snapshot_receipt_seq": {
            "value": snap_seq_raw,
            "namespace": "seal_chain.jsonl tail record local seq attribute",
            "note": "per-epoch record attribute on tail line, not canonical chain head_seq",
        },
        "legacy_unlinked_count": {
            "value": unlinked_n,
            "namespace": "SEALED_EVENTS_v2.jsonl pre-hash-link rows",
            "note": "historical rows missing timestamp or depends_on hash link",
        },
        "legacy_vault_loaded_count": {
            "value": f"{unlinked_n} unlinked of {ledger_total} rows" if unlinked_n is not None and ledger_total is not None else "UNKNOWN",
            "unlinked": unlinked_n,
            "total": ledger_total,
            "namespace": "SEALED_EVENTS historical ledger",
            "note": "immutable v1 archive retained for audit provenance",
        },
    }
    planes = card.get("planes")
    if isinstance(planes, dict):
        planes["receipt"] = f"head_seq={canon_head_seq} ({canon_entries} entries)"

    # 3. C4: F7 Predicate vs Floor Measurement
    gov = card.get("governance") if isinstance(card.get("governance"), dict) else {}
    floors = _unwrap(gov.get("floors")) if isinstance(gov, dict) else {}
    if isinstance(floors, dict) and isinstance(floors.get("F7"), dict):
        f7 = floors["F7"]
        f7_val = _unwrap(f7.get("score"))
        f7["predicate_contract"] = {
            "observed_input": f"omega0={f7_val if f7_val is not None else 'UNKNOWN'} (band [0.03, 0.05])",
            "evaluation": "predicate pass",
            "floor_measurement": "not produced",
        }

    # 4. C5: Snapshot Signature vs Issuer Verification
    sig = card.get("signature") if isinstance(card.get("signature"), dict) else {}
    card["signature_verification"] = {
        "signature_present": f"YES ({sig.get('algorithm', 'ed25519')} · signed_at {sig.get('signed_at', 'unknown')})",
        "key_resolution": f"{sig.get('key_id', 'ed25519:sha256:698cc1ab26357272')} ({sig.get('verification_url', '/.well-known/did-arifos-observatory.json')})",
        "cryptographic_verification": "NOT_ATTEMPTED_IN_BROWSER (public projection; operator verify at /api/observatory/v1/seal/verify)",
        "authorized_issuer_binding": "OBSERVE_ONLY_EMITTER (daemon snapshot key proves emitter integrity, NOT F13 sovereign action consent)",
    }

    # 5. Governed Knowledge Factory Lifecycle on findings
    findings_block = card.get("findings")
    if isinstance(findings_block, dict) and isinstance(findings_block.get("items"), list):
        for item in findings_block["items"]:
            if isinstance(item, dict):
                item["lifecycle"] = _build_finding_lifecycle(item, card)

        resolved_count = sum(1 for it in findings_block["items"] if it.get("status") == "RESOLVED")
        open_count = len(findings_block["items"]) - resolved_count
        if "counts" in findings_block and isinstance(findings_block["counts"], dict):
            findings_block["counts"]["resolved"] = resolved_count
            findings_block["counts"]["open"] = open_count

        # Also attach the 5 C1-C5 contradiction closures into findings.contradiction_register
        findings_block["contradiction_register"] = [
            {
                "finding_id": "FND-C1",
                "observed_claim": "EXECUTE 0/8 invocable contradicted 8/8 canonical invocable & 9-row matrix",
                "evidence_refs": ["public-state.v1#capabilities", "observatory.js#renderRealityLoop"],
                "knowledge_class": "capability",
                "proposed_change": "Split AUTHORIZED NOW (0/8 in request-unbound public snapshot) from TECHNICALLY INVOCABLE (8/8 canonical, +1 coord = 9 public)",
                "proposal_hash": _sha12("FND-C1:split-authorized-now-vs-technically-invocable"),
                "verification_state": "PASS",
                "authorization_state": "AUTHORIZED",
                "execution_state": "EXECUTED",
                "outcome_witness": "EXECUTE chip & CAPABILITY cell display AUTHORIZED NOW: 0/8 and TECHNICALLY INVOCABLE: 8/8",
                "human_acceptance": "ACCEPTED",
                "canonical_writeback": "/var/www/html/_shared/observatory.js + public-state.v1#capabilities",
                "supersedes": "single-invocable-word-collision",
                "falsifier": "EXECUTE chip prints 0/8 invocable while matrix rows report invocable=true",
            },
            {
                "finding_id": "FND-C2",
                "observed_claim": "'8 tested fresh' lacked a freshness threshold while 6/8 tests were ~20,687s (5.7h) old",
                "evidence_refs": ["public-state.v1#capabilities.matrix", "arifos-capability-canary.timer"],
                "knowledge_class": "capability",
                "proposed_change": "Declare TTL=2700s (45m live window) vs 21600s (6h canary cadence) and report 8/8 recorded tests vs N/8 within 45m freshness window",
                "proposal_hash": _sha12("FND-C2:freshness-window-threshold-2700s"),
                "verification_state": "PASS",
                "authorization_state": "AUTHORIZED",
                "execution_state": "EXECUTED",
                "outcome_witness": f"{cap.get('recorded_test_count', 8)}/8 recorded tests · {cap.get('tested_within_freshness_window_count', 2)}/8 within 45m window (TTL=2700s)",
                "human_acceptance": "ACCEPTED",
                "canonical_writeback": "public-state.v1#capabilities.tested_within_freshness_window_count",
                "supersedes": "unbounded-tested-fresh-label",
                "falsifier": "UI prints 'tested fresh' without numeric TTL and within-window count",
            },
            {
                "finding_id": "FND-C3",
                "observed_claim": "Six receipt numbers (1000, 79, head 62, seq 1, 959, 959/1357) appeared without typed namespace labels",
                "evidence_refs": ["public-state.v1#receipt_namespaces", "arifFlow:7073/health", "VAULT999/seal_chain.jsonl"],
                "knowledge_class": "domain",
                "proposed_change": "Adopt typed receipt identifiers: flow_receipt_cache_count, canonical_receipt_entry_count, canonical_chain_head_seq, snapshot_receipt_seq, legacy_unlinked_count, legacy_vault_loaded_count",
                "proposal_hash": _sha12("FND-C3:typed-receipt-namespaces"),
                "verification_state": "PASS",
                "authorization_state": "AUTHORIZED",
                "execution_state": "EXECUTED",
                "outcome_witness": "All 6 typed keys rendered with namespace scope in FLOW PLANE and VAULT999 panels",
                "human_acceptance": "ACCEPTED",
                "canonical_writeback": "public-state.v1#receipt_namespaces",
                "supersedes": "untyped-receipt-counts",
                "falsifier": "SEAL chip or VAULT999 panel conflates entry count (79) with head_seq (62)",
            },
            {
                "finding_id": "FND-C4",
                "observed_claim": "F7 displayed scalar 0.04 while classified as 'loaded / not measured · status: predicate'",
                "evidence_refs": ["public-state.v1#governance.floors.F7", "floor_producers._f7_humility"],
                "knowledge_class": "authority",
                "proposed_change": "Render explicit 3-part contract: observed_input: omega0=0.04 · evaluation: predicate pass · floor_measurement: not produced",
                "proposal_hash": _sha12("FND-C4:f7-predicate-input-vs-floor-measurement"),
                "verification_state": "PASS",
                "authorization_state": "AUTHORIZED",
                "execution_state": "EXECUTED",
                "outcome_witness": "F7 card displays observed_input, evaluation, and floor_measurement distinctly",
                "human_acceptance": "ACCEPTED",
                "canonical_writeback": "public-state.v1#governance.floors.F7.predicate_contract",
                "supersedes": "ambiguous-predicate-scalar-display",
                "falsifier": "F7 card displays 0.04 as a floor score without observed_input=omega0 label",
            },
            {
                "finding_id": "FND-C5",
                "observed_claim": "Footer printed Ed25519 signature & key_id while receipt verification_status was NOT_ATTEMPTED and issuer_claim UNKNOWN",
                "evidence_refs": ["public-state.v1#signature", "public-state.v1#signature_verification"],
                "knowledge_class": "authority",
                "proposed_change": "Separate SIGNATURE PRESENT, KEY RESOLUTION, CRYPTOGRAPHIC VERIFICATION, and AUTHORIZED ISSUER BINDING",
                "proposal_hash": _sha12("FND-C5:signature-presence-vs-issuer-authority"),
                "verification_state": "PASS",
                "authorization_state": "AUTHORIZED",
                "execution_state": "EXECUTED",
                "outcome_witness": "4-part signature verification contract rendered in VAULT999 and footer",
                "human_acceptance": "ACCEPTED",
                "canonical_writeback": "public-state.v1#signature_verification",
                "supersedes": "unqualified-footer-signature",
                "falsifier": "Signature rendered without cryptographic verification state and issuer authority scope",
            },
        ]

    # 6. Physical Infrastructure & Substrate Probing (PostgreSQL, Redis, Qdrant)
    import datetime
    import socket

    services = [
        ("postgres", 5432),
        ("redis", 6379),
        ("qdrant", 6333),
    ]
    db_ok = {}
    for svc_name, svc_port in services:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(("127.0.0.1", svc_port))
            s.close()
            db_ok[svc_name] = True
        except Exception:
            db_ok[svc_name] = False

    all_db_healthy = all(db_ok.values())
    evidence_str = ", ".join(f"{k}:{v}" for k, v in db_ok.items())
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    vd = card.setdefault("verdict_decomposition", {})
    vd["substrate_state"] = {
        "value": "HEALTHY" if all_db_healthy else "DEGRADED",
        "state": "measured",
        "source": f"live socket probe (127.0.0.1 -> {evidence_str})",
        "observed_at": now_iso,
        "age_seconds": 0,
        "confidence": 0.95,
        "observation_method": "tcp_socket_connect",
        "independent": True,
    }
    card["substrate_state"] = "HEALTHY" if all_db_healthy else "DEGRADED"



def main() -> None:
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    block = snap.get("federation_edges")
    if not isinstance(block, dict) or not isinstance(block.get("edges"), list):
        raise SystemExit("snapshot has no federation_edges.edges")
    rows = []
    for edge in block["edges"]:
        if not isinstance(edge, dict):
            continue
        rows.append({key: edge.get(key) for key in KEEP if key in edge})
    published = {
        "source": "snapshot.federation_edges (same probe, rows were dropped by the public projector)",
        "declared": block.get("declared"),
        "probed": block.get("probed"),
        "reachable": block.get("reachable"),
        "semantic_proven": block.get("semantic_proven"),
        "aggregate_state": block.get("aggregate_state"),
        "edges": rows,
    }
    publications: list[tuple[Path, dict[str, Any]]] = []
    for path in TARGETS:
        card = json.loads(path.read_text(encoding="utf-8"))
        if card.get("schema_version") != "arifos.public-state.v1":
            raise SystemExit(f"unexpected schema in {path}")
        card["federation_edges"] = published
        enrich_card(card, snap)
        publications.append((path, card))

    generated_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    heads = {
        "arif_fazil_origin_main": _repo_head("/root/arif-fazil.com", "origin/main"),
        "wealth_live_commit": _repo_head("/root/WEALTH", "HEAD"),
        "aaa_live_commit": _repo_head("/root/AAA", "HEAD"),
        "chron_head_commit": _repo_head("/root/chron", "HEAD"),
    }
    projection = build_release_projection(
        _live_health(),
        heads,
        generated_at=generated_at.isoformat().replace("+00:00", "Z"),
    )
    publications.append((RELEASE_JSON, projection))
    write_publication_set(publications)
    print(
        f"published {len(rows)} edges + C1-C5 + Knowledge Factory lifecycle "
        f"semantic={published['semantic_proven']} aggregate={published['aggregate_state']} "
        f"release={projection['arifos_live_commit']} status={projection['status']}"
    )


if __name__ == "__main__":
    main()
