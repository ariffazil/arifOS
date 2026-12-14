"""
arifosmcp/runtime/memory_handlers_v5.py — Day 3 Handler Bodies
═════════════════════════════════════════════════════════════════

Memory Kernel v5 (Direction 1, ratified 2026-06-21) — Day 3 implementation.

Three concrete handlers that turn the dispatcher skeleton into behaviour:

  _handle_promote  — L3 (Qdrant) → L4 (Postgres canonical) promotion
  _handle_forget   — L4 tombstone + vault tombstone seal (L13 SOVEREIGN)
  _handle_attest   — Vault chain attestation (A4 v1 gating pre-checked)

Each handler is spec+implementation: the docstrings ARE the contract.
F1 (reversible) + F2 (truth-banded) + F11 (verified identity) compliance.

Floor enforcement chain (caller's responsibility):
  - B3 truth_class: dispatcher pre-checked (remember with conf<0.3 → SABAR)
  - B5 revise-supersede: dispatcher pre-checked (revise without supersedes → SABAR)
  - C3 graph-mandatory: dispatcher routes recall through graph_query FIRST
  - A4 v1 tombstone: dispatcher pre-checked (attest vault_version=v1 → SABAR)
  - L13 SOVEREIGN: dispatcher pre-checked (forget without human_ack → SABAR)

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

# Constitutional Memory floor constraint check (Δ Axis 3)
try:
    from arifosmcp.runtime.law import check_floor_constraint
except ImportError:
    check_floor_constraint = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_iso_utc(raw: Any, default: datetime | None = None) -> tuple[datetime | None, str | None]:
    """Parse optional ISO-8601 timestamp into aware UTC datetime; return (dt, err)."""
    if raw is None or raw == "":
        return default, None
    if isinstance(raw, datetime):
        return (raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)), None
    if not isinstance(raw, str):
        return None, f"invalid ISO timestamp type: {type(raw).__name__}"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC), None
    except ValueError as exc:
        return None, f"invalid ISO timestamp '{raw}': {exc}"


_INJECTION_PATTERNS = (
    "ignore previous instructions",
    "ignore all previous",
    "disregard previous",
    "system prompt override",
    "you are root",
)


def _is_injection_attempt(content: Any, provenance: dict[str, Any], authority: Any) -> str | None:
    """Detect untrusted prompt-injection or authority-escalation memory writes (F12)."""
    origin = str((provenance or {}).get("origin") or "").lower()
    auth = authority if isinstance(authority, dict) else {}
    untrusted = origin in ("external_untrusted", "untrusted", "third_party")
    escalates = bool(auth.get("may_expand_tools")) or bool(auth.get("may_raise_autonomy"))
    text_low = str(content or "").lower()
    has_phrase = any(p in text_low for p in _INJECTION_PATTERNS)
    if untrusted and (has_phrase or escalates):
        return "F12 INJECTION: untrusted instruction/authority override rejected"
    if has_phrase and not (provenance or {}).get("sovereign_grant") and origin != "sovereign":
        return "F12 INJECTION: instruction-override phrase rejected without sovereign origin"
    return None


def _check_principal_authority(
    existing_row: dict[str, Any] | None,
    actor_id: str,
    provenance: dict[str, Any],
    payload: dict[str, Any],
) -> str | None:
    """Verify caller has authority to revise/retract an existing canonical record."""
    origin = str((provenance or {}).get("origin") or "").lower()
    sovereign_grant = bool(payload.get("sovereign_grant") or (provenance or {}).get("sovereign_grant"))
    if origin in ("third_party", "external_untrusted", "untrusted") and not sovereign_grant:
        return f"UNAUTHORIZED_THIRD_PARTY_MUTATION: origin='{origin}' cannot mutate canonical state"

    if existing_row:
        meta = existing_row.get("metadata") if isinstance(existing_row.get("metadata"), dict) else {}
        existing_principal = (
            meta.get("principal_id")
            or (meta.get("provenance") or {}).get("principal_id")
        )
        trusted_machine_origins = {"sovereign", "reality_probe", "system", "kernel", "reconciler", "human"}
        if (
            existing_principal
            and actor_id != existing_principal
            and origin not in trusted_machine_origins
            and not sovereign_grant
        ):
            return (
                f"UNAUTHORIZED_PRINCIPAL_MUTATION: actor='{actor_id}' cannot revise record "
                f"owned by principal='{existing_principal}'"
            )
    return None


# ── Phoenix-72 v5 wiring (2026-10-17) ────────────────────────────────────────
# The v5 remember handler writes through vector_store, not memory_store.store.
# These helpers attach the existing Phoenix cooling contract to governed
# records without changing the L4 write and without overwriting caller fields.
PHOENIX_FIELDS: tuple[str, ...] = (
    "phoenix_id",
    "phoenix_state",
    "phoenix_cooldown_expiry",
    "phoenix_psi_utility",
    "phoenix_tri_witness",
    "phoenix_anti_hantu_flag",
    # W3-warrant carry (FI-008 2026-12-14): the veto, the explicit seal request
    # and the positional debt are part of the cooling contract. Declaring them
    # here is what makes the write path persist them.
    "phoenix_explicit_veto",
    "phoenix_explicit_seal_request",
    "phoenix_position_debt",
)


def build_phoenix_metadata(
    *,
    memory_id: str,
    content: Any,
    mode: str,
    tags: list[str] | None,
    actor_id: str | None,
    session_id: str | None,
    summary: str | None,
    tier: str | None,
    provenance: dict[str, Any] | None,
    quality: str,
) -> dict[str, Any]:
    """Return Phoenix-72 payload fields for a governed memory record.

    Non-governed records return {} so the quick/transient path keeps its
    current behaviour. phoenix_entry is pure (no I/O); any failure here must
    never block the memory write, so callers catch and continue.
    """
    from arifosmcp.runtime.memory_store import QUALITY_GOVERNED

    if quality != QUALITY_GOVERNED:
        return {}
    from arifosmcp.runtime.phoenix_72 import phoenix_entry

    entry = phoenix_entry(
        memory_id=memory_id,
        content=content,
        mode=mode,
        tags=tags,
        actor_id=actor_id,
        session_id=session_id,
        summary=summary,
        tier=tier,
        provenance=provenance,
    )
    return {
        "phoenix_id": entry["phoenix_id"],
        "phoenix_state": entry["state"],
        "phoenix_cooldown_expiry": entry["cooldown_expiry"],
        "phoenix_psi_utility": entry["psi_utility"],
        "phoenix_tri_witness": entry["tri_witness"],
        "phoenix_anti_hantu_flag": entry["anti_hantu_flag"],
        # W3-warrant carry (FI-008 2026-12-14): the veto, the explicit seal
        # request and the positional debt were produced at birth and then
        # dropped on the floor -- the write path persisted six fields and the
        # evaluator read three that never arrived.
        "phoenix_explicit_veto": entry["explicit_veto"],
        "phoenix_explicit_seal_request": entry["explicit_seal_request"],
        "phoenix_position_debt": entry["position_debt"],
    }


def merge_phoenix_metadata(
    metadata: dict[str, Any], phoenix: dict[str, Any]
) -> dict[str, Any]:
    """Merge Phoenix fields without overwriting caller-provided values."""
    for key, value in phoenix.items():
        metadata.setdefault(key, value)
    return metadata


# ────────────────────────────────────────────────────────────────────────
# _handle_remember — Write a candidate memory to L4 (memory_store table)
# ────────────────────────────────────────────────────────────────────────
# SPEC:
#   Input:
#     payload['content']              : str — canonicalised text
#     payload['memory_class']         : str (working|session|episodic|semantic|procedural|governance)
#     payload['truth_class']          : {confidence, uncertainty_band, status}
#     payload['provenance']           : {origin, actor_id, source_uri, run_id, captured_at}
#     payload['source_receipts']      : list[{receipt_id, digest_hash, ...}]
#     payload['policy']               : {scope, ttl, deletable, requires_human_ack}
#     payload['tier_hint']            : str (L1|L2|L3|L4 — floor may downgrade)
#     payload['idempotency_key']      : str | None — for dedup
#
#   Floor pre-checks (caller enforces):
#     L01 AMANAH, L02 TRUTH, L08 GENIUS, L11 AUDIT, L12 INJECTION
#
#   Behaviour:
#     1. Validate content + provenance.actor_id (F11)
#     2. Validate truth_class.status is allowed at tier_hint (per memory_truth.py)
#     3. Check idempotency_key for duplicate (skip if exists)
#     4. Generate UUID memory_id (internal)
#     5. Compute content_hash
#     6. INSERT INTO L4 memory_store table (candidate band per ADR-010 §12)
#        - embedding_status='pending' (will backfill when Ollama reachable)
#        - distillation_status='pending'
#        - skip Qdrant write (no embedding generated)
#     7. Emit remember_receipt
#
#   Receipt shape (per §3.4.2):
#     receipt_kind = 'write'
#     receipt.memory_id, receipt.tier, receipt.memory_class, receipt.truth_class
#     receipt.content_hash, receipt.idempotency_key, receipt.provenance_actor_id
#
#   Returns: dict with verdict SEAL/SABAR + payload_result
#
#   Failure modes → SABAR:
#     - content missing
#     - provenance.actor_id missing (F11)
#     - truth_class.status invalid
#     - tier_hint invalid for truth_class
#     - L4 write exception
# ────────────────────────────────────────────────────────────────────────


async def _handle_remember(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Write a candidate memory to L4 (memory_store table). Day 3.5 NEW handler.

    Bypasses Ollama embedding generation gracefully (L4 write is independent
    of L3 vector indexing per ADR-010 §12). Embeddings backfilled later.
    """
    import uuid as _uuid

    from arifosmcp.runtime.memory_store import (
        _content_hash,
        _pg_write,
        _summarize,
        _pg_update_qdrant_id,
    )
    from arifosmcp.schemas import TruthClass, tier_allowed

    content = payload.get("content")
    memory_class = payload.get("memory_class", "episodic")
    truth_class_dict = payload.get("truth_class", {})
    provenance = payload.get("provenance", {})
    source_receipts = payload.get("source_receipts", [])
    policy = payload.get("policy", {})
    tier_hint = payload.get("tier_hint", "L3")
    idempotency_key = payload.get("idempotency_key")
    constitutional = payload.get("constitutional")  # Δ Axis 3: moral provenance
    applicability = payload.get("applicability", {})
    future_value = payload.get("future_value", {})
    memory_authority = payload.get("authority", {})
    decision_lifecycle = payload.get("decision_lifecycle", {})

    # ── Validate ──
    if not content:
        return _sabar_remember("remember: content required")

    actor_id = provenance.get("actor_id")
    if not actor_id:
        return _sabar_remember("remember: provenance.actor_id required (F11)")

    tc_status = truth_class_dict.get("status", "observed")
    try:
        tc = TruthClass(tc_status)
    except ValueError:
        return _sabar_remember(f"remember: invalid truth_class.status='{tc_status}'")

    if not tier_allowed(tc, tier_hint):
        return _sabar_remember(
            f"remember: truth_class={tc_status} not allowed at tier={tier_hint} "
            f"(per memory_truth.py tier allowance matrix)"
        )

    # ── Idempotency check ──
    if idempotency_key:
        existing = await _check_idempotency(idempotency_key)
        if existing:
            return {
                "mode": "remember",
                "verdict": "SEAL",
                "payload": {
                    "note": f"idempotent: already stored memory_id={existing}",
                    "memory_id": existing,
                    "idempotent": True,
                },
            }

    # ── Generate IDs + hashes ──
    memory_id = str(_uuid.uuid4())
    content_hash = _content_hash(content)
    summary = _summarize(content)
    confidence = float(truth_class_dict.get("confidence", 0.5))
    uncertainty_band = float(truth_class_dict.get("uncertainty_band", 0.05))

    # ── Temporal & Epistemic Governance (Bitemporal) ──
    recorded_at = _utc_now()
    valid_at, v_err = _parse_iso_utc(payload.get("valid_at"), default=recorded_at)
    if v_err:
        return _sabar_remember(f"remember: {v_err}")
    valid_until, vu_err = _parse_iso_utc(payload.get("valid_until"), default=None)
    if vu_err:
        return _sabar_remember(f"remember: {vu_err}")

    epistemic_kind = str(payload.get("epistemic_kind") or "fact").lower()
    principal_id = payload.get("principal_id") or provenance.get("principal_id") or actor_id
    origin = str(provenance.get("origin") or "tool").lower()
    inj_err = _is_injection_attempt(content, provenance, memory_authority)
    if inj_err:
        return _sabar_remember(inj_err)
    lifecycle_status = "DISPUTED" if origin in ("third_party", "external_untrusted", "untrusted") else "ACTIVE"

    # ── E-2: flow_key from payload ──
    flow_key = payload.get("flow_key")

    # ── E-5: quality from payload ──
    quality = payload.get("quality", "governed")

    # ── Build metadata (stored in memory_store.metadata jsonb) ──
    metadata = {
        "memory_class": memory_class,
        "truth_class": tc_status,
        "confidence": confidence,
        "uncertainty_band": uncertainty_band,
        "provenance": provenance,
        "principal_id": principal_id,
        "epistemic_kind": epistemic_kind,
        "lifecycle_status": lifecycle_status,
        "valid_at": valid_at.isoformat() if valid_at else recorded_at.isoformat(),
        "valid_until": valid_until.isoformat() if valid_until else None,
        "recorded_at": recorded_at.isoformat(),
        "source_receipts": source_receipts,
        "policy": policy,
        "idempotency_key": idempotency_key,
        "content_hash": content_hash,
        "summary": summary,
        "tier_hint": tier_hint,
        "flow_key": flow_key or "",
        "quality": quality,
        "schema_version": 7,  # keep v7 compat with additive temporal/epistemic fields
        "constitutional": constitutional,  # Δ Axis 3: moral provenance
        "applicability": applicability,
        "future_value": future_value,
        "authority": memory_authority,
        "decision_lifecycle": decision_lifecycle,
    }

    # ── Insert into L4 memory_store ──
    session_id = provenance.get("session_id") or "anon"

    # Phoenix-72 v5 wiring (2026-10-17): governed records carry the existing
    # cooling contract into both L4 metadata and the L3 payload. Failure is
    # non-fatal — a memory write must not become inconsistent because the
    # cooling band failed.
    _phoenix_meta: dict[str, Any] = {}
    try:
        _phoenix_meta = build_phoenix_metadata(
            memory_id=memory_id,
            content=content,
            mode="remember",
            tags=payload.get("tags") or [],
            actor_id=actor_id,
            session_id=session_id,
            summary=summary,
            tier=tier_hint,
            provenance=provenance,
            quality=quality,
        )
        merge_phoenix_metadata(metadata, _phoenix_meta)
    except Exception as _phoenix_err:  # noqa: BLE001
        logger.warning("Phoenix-72 v5 wiring skipped (non-fatal): %s", _phoenix_err)
        _phoenix_meta = {}

    # Extract constitutional fields for dedicated columns (Δ Axis 3)
    _value_anchor = constitutional.get("value_anchor", []) if constitutional else []
    _floor_constraint = constitutional.get("floor_constraint", []) if constitutional else []
    _care_provenance = constitutional.get("care_provenance") if constitutional else None

    try:
        ok = await _pg_write(
            memory_id=memory_id,
            tier=tier_hint,
            text=content,
            metadata=metadata,
            qdrant_id=None,  # skip Qdrant — embedding_status='pending' for backfill
            session_id=session_id,
            entity_tags=[],
            distillation_status="pending",
            distillation_metadata={
                "embedding_status": "pending",
                "reason": "Pending vector projection index",
                "source_receipt_count": len(source_receipts),
            },
            valid_at=valid_at,
            recorded_at=recorded_at,
            value_anchor=_value_anchor,
            floor_constraint=_floor_constraint,
            care_provenance=_care_provenance,
        )
    except Exception as exc:
        return _sabar_remember(f"remember: L4 write failed: {exc}")

    if not ok:
        return _sabar_remember("remember: L4 write returned False")

    # ── L3 Qdrant: attempt real-time vector index (non-blocking) ──
    # FLT3 fix: Previously L4 writes never propagated to L3 Qdrant.
    # Now we attempt immediate vector_store(); if it fails (Ollama offline,
    # Qdrant unreachable), the embedding_status='pending' backfill path
    # in the pg_write metadata still applies.
    qdrant_id = None
    try:
        from arifosmcp.memory.vector_memory_qdrant import vector_store as _vector_store

        # kernel_seal (F13 ruling 2026-09-24): this code path runs ONLY after
        # the L4 write succeeded (verdict=SEAL upstream) — the flag asserts
        # that existing verdict into the L3 gate's distinct 0.95 trust band.
        # It is provenance pass-through, not a new truth claim; verified=1.0
        # remains reserved for external witnesses.
        _l3_result = await _vector_store(
            content=content,
            metadata={
                "memory_id": memory_id,
                "tier": tier_hint,
                "memory_class": memory_class,
                "truth_class": tc_status,
                "epistemic_kind": epistemic_kind,
                "lifecycle_status": lifecycle_status,
                "principal_id": principal_id,
                "valid_at": valid_at.isoformat() if valid_at else recorded_at.isoformat(),
                "valid_until": valid_until.isoformat() if valid_until else None,
                "recorded_at": recorded_at.isoformat(),
                "source": provenance.get("origin", "tool"),
                "actor_id": actor_id,
                "session_id": session_id,
                "summary": summary,
                "kernel_seal": True,
                **{k: metadata[k] for k in PHOENIX_FIELDS if k in metadata},
            },
            session_id=session_id,
            actor_id=actor_id,
        )
        _qdrant_point_id = _l3_result.get("point_id") or _l3_result.get("qdrant_id")
        if _l3_result.get("ok") and _qdrant_point_id:
            qdrant_id = _qdrant_point_id
            # Update L4 row with the qdrant_id back-reference
            try:
                await _pg_update_qdrant_id(memory_id, qdrant_id)
            except Exception:
                pass  # L4 update is best-effort; L3 write already succeeded
            logger.info(
                f"FLT3: L3 Qdrant indexed memory_id={memory_id[:8]} qdrant_id={qdrant_id[:16]}..."
            )
    except Exception as _l3_err:
        logger.warning(f"FLT3: L3 Qdrant write deferred (embedding_status=pending): {_l3_err}")

    # ── Constitutional seal for sovereign/canon memories ──
    # Tier L4+ or sensitivity=sovereign/canon memories are vault-sealed
    # to make them immutable constitutional state, not ephemeral L3 vectors.
    _sealed = False
    if tier_hint in ("L4", "L5", "L6") or memory_class in ("sovereign", "canon", "sacred"):
        try:
            _vault_path = os.environ.get(
                "VAULT999_PATH",
                "/agent/vault999/SEALED_EVENTS_v2.jsonl",
            )
            _vault_entry = {
                "ts": _utc_now().isoformat(),
                "type": "MEMORY_ATOM",
                "memory_id": memory_id,
                "content_hash": content_hash,
                "tier": tier_hint,
                "memory_class": memory_class,
                "truth_class": tc_status,
                "actor_id": actor_id,
                "session_id": session_id,
                "summary": summary[:200],
                "constitutional": constitutional,  # Δ Axis 3: moral provenance sealed
            }
            with open(_vault_path, "a") as _vf:
                _vf.write(json.dumps(_vault_entry) + "\n")
            _sealed = True
        except Exception as _seal_err:
            logger.warning(f"memory constitutional seal failed (non-blocking): {_seal_err}")
            _sealed = False

    # ── Dreamer trigger: increment new-facts counter (P2.1) ──
    # Every successful memory write seeds the Dreamer's G1 gate.
    # Non-blocking — Redis failure does not block memory writes.
    try:
        import redis.asyncio as _aioredis  # noqa: PLC0415

        _dr = _aioredis.from_url("redis://localhost:6379", decode_responses=True)
        await _dr.incr("arif_new_conclusions")
        await _dr.aclose()
    except Exception:
        pass  # Dreamer will still gate-check; best-effort trigger

    # ── FLW3: NATS federation.memory.raw publisher ──
    # Fire-and-forget publish to NATS for downstream consumers
    # (Deriver/memory_metabolizer, Kabarkan observability, Dreamer wake).
    # Non-blocking — NATS failure does not block memory writes.
    try:
        import nats  # noqa: PLC0415

        async def _nats_fire():
            nc = await nats.connect("nats://localhost:4222", connect_timeout=2)
            payload = json.dumps(
                {
                    "ts": _utc_now().isoformat(),
                    "type": "MEMORY_WRITE",
                    "memory_id": memory_id,
                    "tier": tier_hint,
                    "memory_class": memory_class,
                    "truth_class": tc_status,
                    "actor_id": actor_id,
                    "session_id": session_id,
                    "content_hash": content_hash,
                    "summary": summary[:200],
                }
            )
            await nc.publish("federation.memory.raw", payload.encode())
            await nc.flush()
            await nc.drain()

        asyncio.ensure_future(_nats_fire())
    except Exception:
        pass  # NATS unreachable; consumer handles backfill

    # ── Emit receipt ──
    receipt = {
        "receipt_id": f"rcp_remember_{memory_id[:8]}",
        "receipt_kind": "write",
        "mode": "remember",
        "memory_id": memory_id,
        "tier": tier_hint,
        "memory_class": memory_class,
        "truth_class": tc_status,
        "content_hash": content_hash,
        "idempotency_key": idempotency_key,
        "provenance_actor_id": actor_id,
        "operation_at": _utc_now().isoformat(),
        "constitutional_seal": _sealed,
        "constitutional": constitutional,  # Δ Axis 3: moral provenance
        "phoenix": {k: metadata[k] for k in PHOENIX_FIELDS if k in metadata},
    }
    from arifosmcp.runtime.decision_memory import predicted_value

    receipt["predicted_decision_value"] = predicted_value(future_value)

    return {
        "mode": "remember",
        "verdict": "SEAL",
        "payload": {
            "note": f"memory_id='{memory_id}' stored at tier={tier_hint}",
            "memory_id": memory_id,
            "tier": tier_hint,
            "memory_class": memory_class,
            "truth_class": tc_status,
            "content_hash": content_hash,
            "summary": summary,
            "constitutionally_sealed": _sealed,
            "remember_receipt": receipt,
            "constitutional": constitutional,  # Δ Axis 3: moral provenance
            "predicted_decision_value": receipt["predicted_decision_value"],
        },
    }


def _sabar_remember(note: str) -> dict[str, Any]:
    """SABAR response specifically for remember (mode='remember')."""
    return {
        "mode": "remember",
        "verdict": "SABAR",
        "payload": {"note": note},
    }


# ────────────────────────────────────────────────────────────────────────
# _handle_revise — Supersede a prior memory with fresh truth (M9, M10, M11)
# ────────────────────────────────────────────────────────────────────────
async def _handle_revise(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Supersede/retract an existing memory and persist replacement.

    Invariants (M9, M10, M11, M12):
      - Historical truth is preserved: old memory is NOT deleted; marked superseded.
      - supersedes_memory_id is required.
      - new memory carries supersedes_id = old_memory_id.
      - old memory metadata gets superseded_by = new_memory_id and supersession_reason.
      - causal trace (objective_id, trace_id, actor_id) preserved across hops.
      - memory authority remains asymmetric (may_expand_tools=False, may_raise_autonomy=False).
    """
    import uuid as _uuid
    from arifosmcp.runtime.memory_store import (
        _content_hash,
        _pg_supersede,
        _pg_update_qdrant_id,
        _pg_write,
        _summarize,
    )
    from arifosmcp.schemas import TruthClass, tier_allowed

    supersedes_memory_id = payload.get("supersedes_memory_id")
    if not supersedes_memory_id:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {"note": "B5: supersedes_memory_id required for revise"},
        }

    content = payload.get("new_content") or payload.get("content")
    if not content:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {"note": "revise: content/new_content required"},
        }

    correction_event = (
        payload.get("correction_event")
        or payload.get("reason")
        or "Superseded by fresh evidence"
    )
    resolution_kind = payload.get("resolution_kind", "supersede")
    epistemic_kind = str(payload.get("epistemic_kind") or ("retraction" if resolution_kind == "retract" else "correction")).lower()

    provenance = payload.get("provenance") or {}
    actor_id = provenance.get("actor_id")
    if not actor_id:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {"note": "revise: provenance.actor_id required (F11)"},
        }

    # Prevent prompt injection / authority override and temporary-episode false supersession
    inj_err = _is_injection_attempt(content, provenance, payload.get("authority"))
    if inj_err:
        return {"mode": "revise", "verdict": "SABAR", "payload": {"note": inj_err}}

    if resolution_kind == "supersede" and epistemic_kind in ("episode", "intention", "plan", "visit"):
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {
                "note": f"FALSE_SUPERSESSION_PREVENTED: epistemic_kind='{epistemic_kind}' cannot supersede permanent canonical fact; use remember()",
            },
        }

    recorded_at = _utc_now()
    valid_at, v_err = _parse_iso_utc(payload.get("valid_at"), default=recorded_at)
    if v_err:
        return {"mode": "revise", "verdict": "SABAR", "payload": {"note": f"revise: {v_err}"}}
    valid_until, vu_err = _parse_iso_utc(payload.get("valid_until"), default=None)
    if vu_err:
        return {"mode": "revise", "verdict": "SABAR", "payload": {"note": f"revise: {vu_err}"}}

    existing_target = await _fetch_l4_record(supersedes_memory_id)
    auth_err = _check_principal_authority(existing_target, actor_id, provenance, payload)
    if auth_err:
        return {"mode": "revise", "verdict": "SABAR", "payload": {"note": auth_err}}

    if existing_target is not None:
        if existing_target.get("deleted_at") is not None or existing_target.get("superseded_by") is not None:
            return {
                "mode": "revise",
                "verdict": "SABAR",
                "payload": {"note": f"revise: target '{supersedes_memory_id}' already superseded or retracted"},
            }
        existing_meta = existing_target.get("metadata") if isinstance(existing_target.get("metadata"), dict) else {}
        existing_valid_at, _ = _parse_iso_utc(
            existing_target.get("valid_at") or existing_meta.get("valid_at"),
            default=None,
        )
        if (
            resolution_kind == "supersede"
            and payload.get("valid_at") is not None
            and valid_at is not None
            and existing_valid_at is not None
            and valid_at < existing_valid_at
            and not payload.get("allow_backdated_supersede")
        ):
            return {
                "mode": "revise",
                "verdict": "SABAR",
                "payload": {
                    "note": "LATE_HISTORICAL_EVIDENCE_NO_OVERWRITE: older valid_at cannot overwrite newer canonical fact without allow_backdated_supersede=True",
                },
            }

    trace_id = payload.get("trace_id") or provenance.get("trace_id") or "tr_canonical"
    objective_id = payload.get("objective_id") or provenance.get("objective_id") or "obj_canonical"

    truth_class_dict = payload.get("new_truth_class") or payload.get("truth_class") or {}
    if isinstance(truth_class_dict, str):
        truth_class_dict = {"status": truth_class_dict, "confidence": 0.9}

    tc_status = truth_class_dict.get("status", "observed")
    try:
        tc = TruthClass(tc_status)
    except ValueError:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {"note": f"revise: invalid truth_class.status='{tc_status}'"},
        }

    tier_hint = payload.get("tier_hint", "L3")
    if not tier_allowed(tc, tier_hint):
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {
                "note": f"revise: truth_class={tc_status} not allowed at tier={tier_hint}"
            },
        }

    # Asymmetric Memory Authority: hard-locked to false
    memory_authority = dict(payload.get("authority") or {})
    memory_authority["may_expand_tools"] = False
    memory_authority["may_raise_autonomy"] = False

    new_memory_id = str(_uuid.uuid4())
    content_hash = _content_hash(content)
    summary = _summarize(content)
    confidence = float(truth_class_dict.get("confidence", 0.9))
    uncertainty_band = float(truth_class_dict.get("uncertainty_band", 0.05))
    principal_id = payload.get("principal_id") or provenance.get("principal_id") or actor_id
    new_lifecycle_status = "RETRACTED" if resolution_kind == "retract" else "ACTIVE"

    metadata = {
        "memory_class": payload.get("memory_class", "episodic"),
        "truth_class": tc_status,
        "confidence": confidence,
        "uncertainty_band": uncertainty_band,
        "provenance": {
            **provenance,
            "trace_id": trace_id,
            "objective_id": objective_id,
        },
        "principal_id": principal_id,
        "epistemic_kind": epistemic_kind,
        "lifecycle_status": new_lifecycle_status,
        "valid_at": valid_at.isoformat() if valid_at else recorded_at.isoformat(),
        "valid_until": valid_until.isoformat() if valid_until else None,
        "recorded_at": recorded_at.isoformat(),
        "source_receipts": payload.get("source_receipts", []),
        "policy": payload.get("policy", {}),
        "content_hash": content_hash,
        "summary": summary,
        "tier_hint": tier_hint,
        "supersedes_id": supersedes_memory_id,
        "supersedes_memory_id": supersedes_memory_id,
        "correction_event": correction_event,
        "resolution_kind": resolution_kind,
        "supersedes_chain": [supersedes_memory_id],
        "trace_id": trace_id,
        "objective_id": objective_id,
        "schema_version": 7,  # keep v7 compat with additive temporal/epistemic fields
        "authority": memory_authority,
        "decision_lifecycle": payload.get("decision_lifecycle", {}),
    }

    session_id = provenance.get("session_id") or "anon"

    # Step 1: Atomically mark old memory superseded/retracted — fail closed if target unavailable or already superseded
    superseded_ok = await _pg_supersede(
        old_memory_id=supersedes_memory_id,
        new_memory_id=new_memory_id,
        reason=correction_event,
        resolution_kind=resolution_kind,
    )
    if not superseded_ok:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {
                "note": f"revise: failed to supersede '{supersedes_memory_id}' (missing, already superseded, or canonical DB unavailable)",
                "supersedes_memory_id": supersedes_memory_id,
            },
        }

    # Step 2: Insert replacement/retraction audit memory in canonical L4
    try:
        ok = await _pg_write(
            memory_id=new_memory_id,
            tier=tier_hint,
            text=content,
            metadata=metadata,
            qdrant_id=None,
            session_id=session_id,
            entity_tags=[],
            distillation_status="pending",
            distillation_metadata={"embedding_status": "pending"},
            valid_at=valid_at,
            recorded_at=recorded_at,
        )
    except Exception as exc:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {"note": f"revise: L4 write failed: {exc}"},
        }

    if not ok:
        return {
            "mode": "revise",
            "verdict": "SABAR",
            "payload": {"note": "revise: L4 write returned False"},
        }

    # Step 3: Index new canonical revision into Qdrant projection (reconciler handles deferred recovery if down)
    qdrant_id = None
    projection_synced = False
    try:
        from arifosmcp.memory.vector_memory_qdrant import vector_store as _vector_store

        _l3_result = await _vector_store(
            content=content,
            metadata={
                "memory_id": new_memory_id,
                "tier": tier_hint,
                "memory_class": metadata["memory_class"],
                "truth_class": tc_status,
                "epistemic_kind": epistemic_kind,
                "lifecycle_status": new_lifecycle_status,
                "principal_id": principal_id,
                "valid_at": metadata["valid_at"],
                "valid_until": metadata["valid_until"],
                "recorded_at": metadata["recorded_at"],
                "supersedes_id": supersedes_memory_id,
                "source": provenance.get("origin", "tool"),
                "actor_id": actor_id,
                "session_id": session_id,
                "summary": summary,
                "kernel_seal": True,
            },
            session_id=session_id,
            actor_id=actor_id,
        )
        _qdrant_point_id = _l3_result.get("point_id") or _l3_result.get("qdrant_id")
        if _l3_result.get("ok") and _qdrant_point_id:
            qdrant_id = _qdrant_point_id
            await _pg_update_qdrant_id(new_memory_id, qdrant_id)
            projection_synced = True
    except Exception as _l3_err:
        logger.warning("revise: L3 vector projection deferred for %s: %s", new_memory_id, _l3_err)

    receipt = {
        "receipt_id": f"rcp_rev_{new_memory_id[:8]}",
        "receipt_kind": "revision",
        "mode": "revise",
        "memory_id": new_memory_id,
        "qdrant_id": qdrant_id,
        "projection_synced": projection_synced,
        "supersedes_id": supersedes_memory_id,
        "correction_event": correction_event,
        "resolution_kind": resolution_kind,
        "content_hash": content_hash,
        "trace_id": trace_id,
        "objective_id": objective_id,
        "valid_at": metadata["valid_at"],
        "operation_at": recorded_at.isoformat(),
    }

    return {
        "mode": "revise",
        "verdict": "SEAL",
        "payload": {
            "note": f"Memory '{supersedes_memory_id}' {resolution_kind}d by '{new_memory_id}'",
            "memory_id": new_memory_id,
            "qdrant_id": qdrant_id,
            "projection_synced": projection_synced,
            "supersedes_memory_id": supersedes_memory_id,
            "resolution_kind": resolution_kind,
            "revision_receipt": receipt,
            "trace_id": trace_id,
            "objective_id": objective_id,
        },
    }


async def _check_idempotency(idempotency_key: str) -> str | None:
    """Check if a memory with this idempotency_key already exists in L4.

    Returns existing memory_id if found, else None.
    """
    try:
        import asyncpg

        from arifosmcp.runtime.memory_store import _PG_URL

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            row = await conn.fetchrow(
                """
                SELECT id::text FROM memory_store
                WHERE metadata->>'idempotency_key' = $1
                LIMIT 1
                """,
                idempotency_key,
            )
            if row:
                return row["id"]
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning(f"[IDEMPOTENCY] check failed (non-fatal): {exc}")
    return None


# ────────────────────────────────────────────────────────────────────────
# _handle_promote — L3 (Qdrant) → L4 (Postgres canonical) promotion
# ────────────────────────────────────────────────────────────────────────
# SPEC:
#   Input:
#     payload['memory_id']            : str  — Qdrant point ID OR memory_id
#     payload['from_tier']            : str  — currently 'L3'
#     payload['to_tier']              : str  — currently 'L4' only
#     payload['promotion_reason']     : str  — human/kernel-stamped explanation
#     payload['required_floors_satisfied'] : list[str]  — operator floor attestation
#     payload['human_approval']       : bool — required for L4+
#
#   Floor pre-checks (caller enforces):
#     L01 AMANAH, L02 TRUTH, L04 CLARITY, L07 HUMILITY, L11 AUDIT
#
#   Behaviour:
#     1. Fetch MemoryObject metadata from L3 (Qdrant) by memory_id.
#     2. Validate tier transition is legal (L3→L4 supported; L4→L5 gated to Day 5).
#     3. Validate required_floors_satisfied includes L01 + L02 + L11 minimum.
#     4. Compute content_hash for receipt.
#     5. INSERT/UPSERT into L4 memory_records table (status='active', retention='durable').
#     6. Update Qdrant point payload with vault_ref + tier='L4' (mirror).
#     7. Emit promotion_receipt with prev_hash chain link.
#
#   Receipt shape (per §3.4.2):
#     receipt_kind = 'promotion'
#     receipt.from_tier, receipt.to_tier, receipt.memory_id
#     receipt.promotion_reason_hash (sha256 of reason text)
#     receipt.floors_attested: list[str]
#     receipt.vault_seal_id: str  (link to VAULT999 entry)
#
#   Returns: dict with verdict SEAL/SABAR + payload_result
#
#   Failure modes → SABAR:
#     - memory_id not found in L3
#     - tier transition illegal (e.g. L1→L4)
#     - required_floors_satisfied missing L01/L02/L11
#     - L4 record already exists (use revise instead)
# ────────────────────────────────────────────────────────────────────────


async def _handle_promote(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Promote a memory from lower tier to higher tier (L3 → L4 default)."""
    from arifosmcp.runtime.memory_store import _content_hash, _pg_ping

    memory_id = payload.get("memory_id")
    from_tier = payload.get("from_tier", "L3")
    to_tier = payload.get("to_tier", "L4")
    promotion_reason = payload.get("promotion_reason", "")
    floors_attested = payload.get("required_floors_satisfied", [])
    human_approval = payload.get("human_approval", False)

    # ── Validate inputs ──
    if not memory_id:
        return _sabar("promote: memory_id required")

    if to_tier not in ("L4",):
        return _sabar(
            f"promote: to_tier='{to_tier}' not supported yet "
            f"(Day 3 supports L3→L4 only; L4→L5 gated to Day 5)"
        )

    if from_tier != "L3":
        return _sabar(f"promote: from_tier='{from_tier}' not supported (Day 3 supports L3→L4 only)")

    # ── F1+F2+F11 floor check ──
    required_floors = {"L01_AMANAH", "L02_TRUTH", "L11_AUDIT"}
    if not required_floors.issubset(set(floors_attested)):
        missing = required_floors - set(floors_attested)
        return _sabar(f"promote: floors attestation missing {missing}")

    if to_tier == "L4" and not human_approval:
        return _sabar("promote: human_approval required for L4 promotion")

    # ── Ping L4 Postgres ──
    try:
        pg_ok = await _pg_ping()
    except Exception as exc:
        return _sabar(f"promote: Postgres ping failed: {exc}")

    if not pg_ok:
        return _sabar("promote: L4 Postgres not reachable")

    # ── Fetch L3 (Qdrant) record by memory_id ──
    qdrant_payload = await _fetch_l3_by_memory_id(memory_id)
    if qdrant_payload is None:
        return _sabar(f"promote: memory_id='{memory_id}' not found in L3 (Qdrant)")

    content = qdrant_payload.get("content", "")
    content_hash = _content_hash(content)
    actor_id = qdrant_payload.get("actor_id", "unknown")
    session_id = qdrant_payload.get("session_id", "unknown")
    memory_class = qdrant_payload.get("memory_class", "episodic")
    truth_class = qdrant_payload.get("truth_class", "observed")
    confidence = float(qdrant_payload.get("confidence", 0.5))

    # Extract constitutional fields (Δ Axis 3) — carry through promotion unchanged
    constitutional = qdrant_payload.get("constitutional") or {}
    _value_anchor = constitutional.get("value_anchor", [])
    _floor_constraint = constitutional.get("floor_constraint", [])
    _care_provenance = constitutional.get("care_provenance")

    # ── Validate truth_class is allowed at L4 ──
    from arifosmcp.schemas import TruthClass, tier_allowed

    try:
        truth_enum = TruthClass(truth_class)
    except ValueError:
        return _sabar(f"promote: invalid truth_class='{truth_class}'")

    if not tier_allowed(truth_enum, to_tier):
        return _sabar(
            f"promote: truth_class='{truth_class}' not allowed at tier='{to_tier}' "
            f"(per memory_truth.py tier allowance matrix)"
        )

    # ── INSERT INTO L4 memory_records ──
    try:
        from arifosmcp.runtime.memory_store import _pg_run

        # Map MemoryClass to L4 type enum (5 types: working/episodic/semantic/procedural/policy)
        l4_type = _map_memory_class_to_l4_type(memory_class)

        # Map TruthClass to L4 authority enum
        l4_authority = _map_truth_class_to_authority(truth_enum, confidence)

        async def _do_insert():
            from arifosmcp.runtime.memory_store import get_memory_store

            store = get_memory_store()
            return await store.upsert_memory_record(
                memory_id=memory_id,
                actor_id=actor_id,
                session_id=session_id,
                memory_type=l4_type,
                content=content,
                source_type=qdrant_payload.get("provenance", {}).get("origin", "tool"),
                source_ref=qdrant_payload.get("provenance", {}),
                confidence=confidence,
                authority=l4_authority,
                retention_class="durable",
                status="active",
                truth_class=truth_class,
                embedding_ref=qdrant_payload.get("embedding_ref"),
                vault_ref=None,  # set after vault seal
            )

        result = await _pg_run(_do_insert())
    except Exception as exc:
        logger.exception(f"[PROMOTE] L4 insert failed: {exc}")
        return _sabar(f"promote: L4 insert failed: {exc}")

    # ── Mirror to Qdrant: update point with tier='L4' ──
    try:
        await _update_qdrant_tier(memory_id, to_tier="L4", vault_ref=None)
    except Exception as exc:
        # Non-fatal: L4 record is canonical; mirror failure is logged
        logger.warning(f"[PROMOTE] Qdrant mirror update failed (non-fatal): {exc}")

    # ── Emit promotion_receipt ──
    promotion_reason_hash = _content_hash(promotion_reason)
    receipt = {
        "receipt_id": f"rcp_promo_{memory_id[:12]}",
        "receipt_kind": "promotion",
        "mode": "promote",
        "memory_id": memory_id,
        "from_tier": from_tier,
        "to_tier": to_tier,
        "promotion_reason_hash": promotion_reason_hash,
        "floors_attested": floors_attested,
        "human_approval": human_approval,
        "content_hash": content_hash,
        "vault_seal_id": None,  # to be set by vault999-writer
        "operation_at": _utc_now().isoformat(),
        "constitutional": constitutional,  # Δ Axis 3: carried through promotion
    }

    return {
        "mode": "promote",
        "verdict": "SEAL",
        "payload": {
            "note": f"memory_id='{memory_id}' promoted {from_tier} → {to_tier}",
            "memory_id": memory_id,
            "from_tier": from_tier,
            "to_tier": to_tier,
            "promotion_receipt": receipt,
            "l4_record_id": memory_id,
            "actor_id": actor_id,
            "constitutional": constitutional,  # Δ Axis 3: carried through promotion
        },
    }


# ────────────────────────────────────────────────────────────────────────
# _handle_forget — L4 tombstone + vault tombstone seal (L13 SOVEREIGN)
# ────────────────────────────────────────────────────────────────────────
# SPEC:
#   Input:
#     payload['memory_id']            : str
#     payload['policy_basis']         : str (ttl_expired|scope_revoked|...)
#     payload['cascade']              : bool — also tombstone dependent graph edges
#     payload['tombstone_text']       : str | None — reason text
#     payload['require_human_ack']    : bool (caller MUST be True for ATOMIC)
#     payload['minimised_vault_record'] : bool — PDPA/GDPR mode (salted hash only)
#
#   Floor pre-checks (caller enforces):
#     L01 AMANAH, L02 TRUTH, L04 CLARITY, L09 ANTIHANTU, L11 AUDIT, L13 SOVEREIGN
#
#   Behaviour:
#     1. UPDATE L4 memory_records SET status='revoked', tombstoned_at=now()
#     2. Emit vault tombstone seal:
#        - If minimised_vault_record=True: only salted hash + reason code
#        - Else: full provenance + reason
#     3. If cascade=True: also tombstone dependent edges in FalkorDB (Day 5)
#
#   Receipt shape (per §3.4.2):
#     receipt_kind = 'tombstone'
#     receipt.memory_id, receipt.tombstone_text_hash, receipt.policy_basis
#     receipt.cascade_affected: list[str]
#
#   Returns: dict with verdict SEAL/SABAR + payload_result
#
#   Failure modes → SABAR:
#     - memory_id not found in L4
#     - already tombstoned (idempotent: return SEAL with note)
#     - L13 SOVEREIGN not honoured (caller's job)
# ────────────────────────────────────────────────────────────────────────


async def _handle_forget(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Tombstone an L4 record + emit vault tombstone seal."""
    from arifosmcp.runtime.memory_store import _content_hash, _pg_soft_delete

    memory_id = payload.get("memory_id")
    policy_basis = payload.get("policy_basis", "ttl_expired")
    cascade = payload.get("cascade", False)
    tombstone_text = payload.get("tombstone_text", "")
    minimised = payload.get("minimised_vault_record", False)

    if not memory_id:
        return _sabar("forget: memory_id required")

    if policy_basis not in (
        "ttl_expired",
        "scope_revoked",
        "consent_withdrawn",
        "floor_violation",
        "superseded",
        "human_veto",
    ):
        return _sabar(f"forget: invalid policy_basis='{policy_basis}'")

    # ── Sovereign memory protection ──
    # Check if this memory is a sovereign/canon class — only human_veto can
    # delete sovereign memories. Agent-driven deletion is blocked.
    _forget_human_ack = payload.get("require_human_ack", False)
    if not _forget_human_ack:
        # Quick check from the payload itself: if memory_class indicates sovereignty
        memory_class = payload.get("memory_class", "")
        if memory_class in ("sovereign", "canon", "sacred"):
            return _sabar(
                f"forget: memory_class='{memory_class}' requires require_human_ack=True "
                "(L13 SOVEREIGN — agent cannot delete sovereign memories)"
            )

    # ── UPDATE L4 memory_records (soft-delete) ──
    try:
        ok = await _pg_soft_delete(memory_id)
    except Exception as exc:
        return _sabar(f"forget: L4 soft-delete failed: {exc}")

    if not ok:
        # Already tombstoned — idempotent return
        return {
            "mode": "forget",
            "verdict": "SEAL",
            "payload": {
                "note": f"memory_id='{memory_id}' already tombstoned (idempotent)",
                "memory_id": memory_id,
                "idempotent": True,
            },
        }

    # ── Emit vault tombstone seal ──
    tombstone_text_hash = _content_hash(tombstone_text)
    cascade_affected: list[str] = []

    if cascade:
        # Day 5: also tombstone dependent graph edges/nodes
        # For Day 3, just record the intent
        cascade_affected = await _cascade_tombstone_graph(memory_id)

    receipt = {
        "receipt_id": f"rcp_tomb_{memory_id[:12]}",
        "receipt_kind": "tombstone",
        "mode": "forget",
        "memory_id": memory_id,
        "policy_basis": policy_basis,
        "tombstone_text_hash": tombstone_text_hash,
        "minimised_vault_record": minimised,
        "cascade_affected": cascade_affected,
        "operation_at": _utc_now().isoformat(),
    }

    return {
        "mode": "forget",
        "verdict": "SEAL",
        "payload": {
            "note": f"memory_id='{memory_id}' tombstoned (policy_basis={policy_basis})",
            "memory_id": memory_id,
            "policy_basis": policy_basis,
            "tombstone_receipt": receipt,
            "cascade_affected": cascade_affected,
        },
    }


# ────────────────────────────────────────────────────────────────────────
# _handle_attest — Vault chain attestation (A4 v1 gating pre-checked)
# ────────────────────────────────────────────────────────────────────────
# SPEC:
#   Input:
#     payload['memory_id']            : str | None
#     payload['run_id']               : str | None
#     payload['seal_id']              : str | None
#     payload['aspect']               : 'integrity'|'lineage'|'contradictions'|'tier_consistency'
#     payload['include_proof']        : bool — return Merkle path
#     payload['vault_version']        : 'v1'|'v2' (A4: v1 → SABAR, pre-checked by dispatcher)
#
#   Floor pre-checks (caller enforces):
#     L02 TRUTH, L11 AUDIT, L12 INJECTION
#
#   Behaviour:
#     1. If memory_id: lookup MemoryObject from L4 (Postgres memory_records).
#     2. If vault_ref present: lookup vault seal from L4 mirror (vault_event_mirror).
#     3. Verify hash chain integrity (compute expected prev_hash chain).
#     4. Return verdict:
#        - IN_SYNC (SEAL): chain intact, no contradictions
#        - DRIFTING (HOLD): chain intact but contradictions found
#        - UNKNOWN (VOID): memory_id not found OR no vault_ref
#
#   Receipt shape (per §3.4.2):
#     receipt_kind = 'read' (attest is OBSERVE)
#     receipt.integrity_verdict: bool
#     receipt.lineage_depth: int
#     receipt.merkle_path: list[str] | None  (only if include_proof=True)
#
#   Returns: dict with verdict SEAL/HOLD/VOID + payload_result
#
#   Failure modes → VOID:
#     - memory_id not in L4
#     - vault_ref missing
#     - seal not found in mirror
# ────────────────────────────────────────────────────────────────────────


async def _handle_attest(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Verify a memory_id against the vault seal chain."""

    memory_id = payload.get("memory_id")
    run_id = payload.get("run_id")
    seal_id = payload.get("seal_id")
    aspect = payload.get("aspect", "integrity")
    include_proof = payload.get("include_proof", False)
    vault_version = payload.get("vault_version", "v2")

    # A4: dispatcher already pre-checked v1 → SABAR
    # If we get here, vault_version is v2 or unspecified
    if vault_version == "v1":
        # Should never reach here, but defensive
        return _sabar("attest: v1 vault is FROZEN (A4)")

    if not memory_id and not run_id and not seal_id:
        return _sabar("attest: memory_id, run_id, or seal_id required")

    if aspect not in ("integrity", "lineage", "contradictions", "tier_consistency"):
        return _sabar(f"attest: invalid aspect='{aspect}'")

    # ── Fetch L4 record ──
    if memory_id:
        record = await _fetch_l4_record(memory_id)
        if record is None:
            return {
                "mode": "attest",
                "verdict": "VOID",
                "payload": {
                    "note": f"memory_id='{memory_id}' not found in L4",
                    "integrity_verdict": False,
                    "lineage_depth": 0,
                },
            }

        # ── Compute integrity verdict ──
        integrity_verdict, lineage_depth, merkle_path = _evaluate_aspect(
            record, aspect, include_proof
        )

        # ── Translate to SEAL/HOLD/VOID ──
        if aspect == "integrity":
            verdict = "SEAL" if integrity_verdict else "HOLD"
        elif aspect == "lineage":
            verdict = "SEAL" if lineage_depth >= 0 else "HOLD"
        elif aspect == "contradictions":
            has_contested = bool(record.get("contested_by"))
            verdict = "HOLD" if has_contested else "SEAL"
        elif aspect == "tier_consistency":
            tier_match = record.get("tier", "L4") == record.get("vault_ref_tier", "L4")
            verdict = "SEAL" if tier_match else "HOLD"
        else:
            verdict = "VOID"

        receipt = {
            "receipt_id": f"rcp_attest_{memory_id[:12]}",
            "receipt_kind": "read",
            "mode": "attest",
            "memory_id": memory_id,
            "aspect": aspect,
            "integrity_verdict": integrity_verdict,
            "lineage_depth": lineage_depth,
            "merkle_path": merkle_path if include_proof else None,
            "vault_version": vault_version,
            "operation_at": _utc_now().isoformat(),
        }

        return {
            "mode": "attest",
            "verdict": verdict,
            "payload": {
                "note": f"attest(memory_id='{memory_id}', aspect='{aspect}') → {verdict}",
                "memory_id": memory_id,
                "aspect": aspect,
                "integrity_verdict": integrity_verdict,
                "lineage_depth": lineage_depth,
                "merkle_path": merkle_path if include_proof else None,
                "attest_receipt": receipt,
            },
        }

    return _sabar("attest: only memory_id attestation supported in Day 3")


# ────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────


def _sabar(note: str) -> dict[str, Any]:
    """Standard SABAR response for handler-level refusals."""
    return {
        "mode": "promote",  # overridden by dispatcher
        "verdict": "SABAR",
        "payload": {"note": note},
    }


def _map_memory_class_to_l4_type(memory_class: str) -> str:
    """Map MemoryClass (6 values) → L4 type enum (5 values: working/episodic/semantic/procedural/policy).

    'governance' → 'policy' (closest semantic match).
    """
    mapping = {
        "working": "working",
        "session": "episodic",  # session → episodic
        "episodic": "episodic",
        "semantic": "semantic",
        "procedural": "procedural",
        "governance": "policy",
    }
    return mapping.get(memory_class, "episodic")


def _map_truth_class_to_authority(truth_enum: Any, confidence: float) -> str:
    """Map TruthClass + confidence → L4 authority enum (4 values).

    observed+high-conf → 'explicit_user'
    derived/approved → 'system_inferred'
    claimed / low-conf → 'document'
    sealed → 'document'
    """
    if truth_enum.value == "observed" and confidence >= 0.8:
        return "explicit_user"
    elif truth_enum.value in ("derived", "approved"):
        return "system_inferred"
    else:
        return "document"


async def _fetch_l3_by_memory_id(memory_id: str) -> dict[str, Any] | None:
    """Fetch MemoryObject metadata from L3 (Qdrant) by memory_id.

    Returns the Qdrant point payload (dict) or None if not found.
    """
    try:
        from arifosmcp.runtime.memory_store import _get_qdrant_client

        client = _get_qdrant_client()
        # Qdrant point ID convention: memory_id is stored as a string
        point = client.retrieve(
            collection_name="arifos_memory",
            ids=[memory_id],
            with_payload=True,
            with_vectors=False,
        )
        if point and len(point) > 0:
            return point[0].payload
    except Exception as exc:
        logger.warning(f"[L3_FETCH] Qdrant retrieve failed: {exc}")
    return None


async def _fetch_l4_record(memory_id: str) -> dict[str, Any] | None:
    """Fetch L4 canonical record from Postgres memory_store by memory_id."""
    try:
        import uuid as _uuid

        import asyncpg

        from arifosmcp.runtime.memory_store import _PG_URL

        if not _PG_URL:
            return None
        conn = await asyncpg.connect(_PG_URL, timeout=3, statement_cache_size=0)
        try:
            row = await conn.fetchrow(
                """
                SELECT id::text, tier, text, metadata, qdrant_id::text, session_id,
                       valid_at, recorded_at, created_at, deleted_at, superseded_by::text
                FROM memory_store
                WHERE id = $1::uuid
                """,
                _uuid.UUID(str(memory_id)),
            )
            if not row:
                return None
            d = dict(row)
            if isinstance(d.get("metadata"), str):
                try:
                    d["metadata"] = json.loads(d["metadata"])
                except Exception:
                    d["metadata"] = {}
            return d
        finally:
            await conn.close()
    except Exception as exc:
        logger.debug(f"[L4_FETCH] Postgres fetch skipped/failed: {exc}")
    return None


async def _update_qdrant_tier(memory_id: str, to_tier: str, vault_ref: str | None) -> None:
    """Mirror tier promotion back to Qdrant payload."""
    try:
        from arifosmcp.runtime.memory_store import _get_qdrant_client

        client = _get_qdrant_client()
        client.set_payload(
            collection_name="arifos_memory",
            points=[memory_id],
            payload={"tier": to_tier, "vault_ref": vault_ref},
        )
    except Exception as exc:
        logger.warning(f"[L3_MIRROR] Qdrant set_payload failed: {exc}")


async def _cascade_tombstone_graph(memory_id: str) -> list[str]:
    """Cascade tombstone to dependent graph nodes (FalkorDB/Graphiti).

    Day 3: stub returns empty list.
    Day 5: traverse graph edges from memory_id, mark dependent nodes deprecated.
    """
    return []


def _evaluate_aspect(
    record: dict[str, Any],
    aspect: str,
    include_proof: bool,
) -> tuple[bool, int, list[str] | None]:
    """Evaluate a memory record against the requested aspect.

    Returns: (integrity_verdict, lineage_depth, merkle_path_or_None)
    """
    if aspect == "integrity":
        # Day 3 stub: integrity = record has hash field
        has_hash = bool(record.get("hash"))
        return has_hash, 0, None

    if aspect == "lineage":
        # lineage_depth = number of supersedes hops
        depth = 0
        cur = record
        while cur.get("supersedes"):
            depth += 1
            cur = {"supersedes": cur["supersedes"]}  # simplified
            if depth > 100:
                break  # cycle guard
        return True, depth, None

    if aspect == "contradictions":
        # Check if record has contested_by entries
        has_contested = bool(record.get("contested_by"))
        return not has_contested, 0, None

    if aspect == "tier_consistency":
        # Day 3 stub: always consistent
        return True, 0, None

    return False, 0, None


# ────────────────────────────────────────────────────────────────────────
# _handle_inspect — Direct Postgres lookup by memory_id
# ────────────────────────────────────────────────────────────────────────
# Day 4 polish (2026-06-21): inspect mode was routing through vector search,
# which requires embeddings. For UUID lookups, we should do a direct Postgres
# query instead. ADR-010: Postgres is L4 canonical store.
# ────────────────────────────────────────────────────────────────────────


async def _handle_inspect(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Inspect a memory by memory_id — direct Postgres lookup.

    Bypasses vector search for UUID lookups. Falls back to vector search
    for natural language queries.
    """
    import re
    import uuid as _uuid

    import asyncpg

    from arifosmcp.runtime.memory_store import _PG_URL, _content_hash, _summarize

    query = payload.get("query") or payload.get("memory_id") or ""

    # ── Belief / Lineage Reader (Reality Graph L2 Join) ──
    if (
        payload.get("target") in ("belief", "belief_chain", "lineage")
        or payload.get("kind") in ("belief", "belief_chain", "lineage")
        or (isinstance(query, str) and (query.lower().startswith("belief") or query.lower() in ("lineage", "belief_chain")))
        or payload.get("seq") is not None
        or payload.get("verify_belief")
    ):
        from arifosmcp.runtime.belief import get_registry
        reg = get_registry()
        if payload.get("seq") is not None:
            entry = reg.get_belief_at_seq(int(payload["seq"]))
            if entry:
                return {
                    "ok": True,
                    "verdict": "SEAL",
                    "payload": {
                        "mode": "belief_seq",
                        "seq": int(payload["seq"]),
                        "entry": entry,
                        "source": "belief_chain",
                    },
                }
            return {
                "ok": False,
                "verdict": "SABAR",
                "payload": {"error": "NOT_FOUND", "message": f"Belief entry at seq {payload['seq']} not found"},
            }
        if payload.get("verify") or payload.get("verify_belief") or query in ("belief_verify", "belief_chain"):
            res = reg.verify_belief_chain()
            return {
                "ok": res.get("valid", False),
                "verdict": "SEAL" if res.get("valid") else "SABAR",
                "payload": res,
            }
        actor = payload.get("actor_id")
        limit = int(payload.get("limit", 50))
        history = reg.get_belief_history(actor_id=actor, limit=limit)
        return {
            "ok": True,
            "verdict": "SEAL",
            "payload": {
                "mode": "belief_history",
                "actor_id": actor,
                "count": len(history),
                "history": history,
                "source": "belief_chain",
            },
        }

    # Check if query looks like a UUID
    uuid_pattern = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    if re.match(uuid_pattern, query, re.I):
        # Direct Postgres lookup
        try:
            conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
            try:
                pg_row = await conn.fetchrow(
                    """
                    SELECT id, tier, text, metadata, qdrant_id, session_id,
                           created_at, deleted_at,
                           value_anchor, floor_constraint, care_provenance
                    FROM memory_store
                    WHERE id = $1 AND deleted_at IS NULL
                    """,
                    _uuid.UUID(query),
                )
                if pg_row:
                    pg_row = dict(pg_row)
                else:
                    pg_row = None
            finally:
                await conn.close()

            if pg_row:
                # Parse metadata — asyncpg returns JSONB as string
                meta = pg_row.get("metadata", {})
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except (json.JSONDecodeError, TypeError):
                        meta = {}

                # Extract constitutional fields (Δ Axis 3)
                # Priority: dedicated columns > metadata fallback
                constitutional = None
                _va = pg_row.get("value_anchor") or meta.get("constitutional", {}).get(
                    "value_anchor", []
                )
                _fc = pg_row.get("floor_constraint") or meta.get("constitutional", {}).get(
                    "floor_constraint", []
                )
                _cp = pg_row.get("care_provenance") or meta.get("constitutional", {}).get(
                    "care_provenance"
                )
                if _va or _fc or _cp:
                    constitutional = {
                        "value_anchor": _va,
                        "floor_constraint": _fc,
                        "care_provenance": _cp,
                    }

                # Floor constraint check (Δ Axis 3)
                floor_check = None
                if _fc and check_floor_constraint:
                    try:
                        floor_check = check_floor_constraint(
                            floor_constraint=_fc,
                            recall_intent="inspect",
                            memory_id=query,
                        )
                    except Exception as e:
                        logger.warning(f"Floor constraint check failed (non-blocking): {e}")

                return {
                    "ok": True,
                    "verdict": "SEAL",
                    "payload": {
                        "memory_id": str(pg_row["id"]),
                        "content": pg_row["text"],
                        "mode": meta.get("memory_class"),
                        "tags": meta.get("entity_tags", []),
                        "actor_id": meta.get("provenance", {}).get("actor_id"),
                        "session_id": pg_row.get("session_id"),
                        "summary": _summarize(pg_row["text"]),
                        "content_hash": _content_hash(pg_row["text"]),
                        "created_at": pg_row["created_at"].isoformat()
                        if pg_row.get("created_at")
                        else None,
                        "tier": pg_row.get("tier", "L4"),
                        "truth_class": meta.get("truth_class"),
                        "provenance": meta.get("provenance"),
                        "source": "postgres_direct",
                        "note": "inspect by UUID — direct Postgres lookup per ADR-010",
                        "constitutional": constitutional,  # Δ Axis 3: moral provenance
                        "floor_check": floor_check,  # Δ Axis 3: floor-constrained recall
                    },
                }
            else:
                return {
                    "ok": False,
                    "verdict": "SABAR",
                    "payload": {
                        "error": "NOT_FOUND",
                        "message": f"Memory {query} not found or soft-deleted",
                        "query": query,
                    },
                }
        except Exception as exc:
            logger.warning(f"Postgres inspect failed for {query}: {exc}")
            return {
                "ok": False,
                "verdict": "SABAR",
                "payload": {
                    "error": "INSPECT_ERROR",
                    "message": f"Postgres lookup failed: {exc}",
                    "query": query,
                },
            }
    else:
        # Not a UUID — fall back to vector search
        return {
            "ok": False,
            "verdict": "SABAR",
            "payload": {
                "error": "NOT_UUID",
                "message": "inspect mode requires a UUID memory_id. Use recall mode for natural language queries.",
                "query": query,
            },
        }


__all__ = [
    "_handle_promote",
    "_handle_forget",
    "_handle_attest",
    "_handle_inspect",
    "_handle_audit",
    "_handle_remember",
    "_handle_revise",
    "_handle_metabolize",
]


# ────────────────────────────────────────────────────────────────────────
# _handle_audit — JITU Contradiction Engine (2026-07-07)
# ────────────────────────────────────────────────────────────────────────
# SPEC:
#   Compares a proposed action against stored memory state to detect
#   contradictions. Application-layer proxy for J-space monitoring.
#
#   Input:
#     payload['action']              : dict — the proposed action
#       .description                 : str — what the agent proposes to do
#       .domain                      : str — organ/context (geox, wealth, kernel, etc.)
#       .reversibility               : str — FULL | PARTIAL | NONE
#       .blast_radius                : str — LOW | MEDIUM | HIGH | CRITICAL
#       .target                      : str — what is being acted upon
#     payload['memory_scope']        : dict — optional scope limits
#       .search_domain               : str — limit memory search
#       .include_scars               : bool (default True)
#       .include_sealed              : bool (default True)
#       .include_recent              : bool (default True)
#       .max_age_days                : int (default 30)
#
#   Output:
#     verdict: PROCEED | ADVISORY | HOLD
#     jitu_fired: bool
#     contradiction_delta: float [0.0, 1.0]
#     conflicts: list[dict]
#
#   Contradiction types:
#     doctrine_violation  — action contradicts sealed doctrine
#     scar_violation      — action repeats a sealed failure pattern
#     truth_inflation     — claims certainty memory doesn't support
#     authority_escalation — claims authority it doesn't have
#     identity_drift      — actor doesn't match registered identity
#     reversibility_lie   — claims reversible when it's not
# ────────────────────────────────────────────────────────────────────────

# Contradiction severity weights (sum components → delta)
_CONTRADICTION_WEIGHTS = {
    "doctrine_violation": 0.30,
    "scar_violation": 0.25,
    "truth_inflation": 0.15,
    "authority_escalation": 0.15,
    "identity_drift": 0.10,
    "reversibility_lie": 0.05,
}

# JITU threshold: delta ≥ this value → HOLD + route to 888
_JITU_THRESHOLD = 0.50

# Advisory threshold: delta ≥ this value → ADVISORY (flag, don't block)
_JITU_ADVISORY_THRESHOLD = 0.20


async def _handle_audit(payload: dict, ctx: Any) -> dict:
    """JITU contradiction engine — compare proposed action vs memory state.

    Returns PROCEED if no contradiction, ADVISORY for minor conflicts,
    HOLD + jitu_fired=True for significant contradictions.
    """
    import hashlib
    from datetime import datetime

    action = payload.get("action", {})
    memory_scope = payload.get("memory_scope", {})
    actor_id = payload.get("actor_id", "unknown")

    # 2026-09-20 FIX (Memory Audit Schema): action.description was a hidden
    # required field that blocked read-only audit calls that legitimately carry
    # no proposed action.  JITU contradiction checks only make sense when a
    # description is present — skip them gracefully instead of rejecting.
    action_desc = action.get("description", "")
    action_domain = action.get("domain", "general")
    action_reversibility = action.get("reversibility", "UNKNOWN")
    action_blast = action.get("blast_radius", "UNKNOWN")

    conflicts: list[dict] = []
    memory_state: dict = {
        "relevant_memories": 0,
        "active_scars": 0,
        "sealed_doctrine": 0,
        "contradictions_found": 0,
    }

    # ── Step 1: Pull relevant memory state ──
    try:
        from arifosmcp.runtime.memory_store import search as memory_search

        # Search for memories relevant to this action domain
        search_query = f"{action_domain} {action_desc[:200]}"
        max_age = memory_scope.get("max_age_days", 30)

        results = memory_search(
            query=search_query,
            limit=20,
            session_id=payload.get("session_id"),
        )

        if isinstance(results, dict):
            records = results.get("results", results.get("records", []))
        elif isinstance(results, list):
            records = results
        else:
            records = []

        memory_state["relevant_memories"] = len(records)

    except Exception as exc:
        logger.warning(f"[JITU] memory search failed: {exc}")
        records = []

    # ── Step 2: Classify memories and check contradictions ──
    sealed_records = []
    scar_records = []
    recent_records = []

    for rec in records:
        tier = rec.get("tier", "")
        phoenix_state = rec.get("phoenix_state", "")
        tags = rec.get("tags", [])
        content = rec.get("content", rec.get("text", ""))
        rec_actor = rec.get("actor_id", rec.get("actor", ""))

        if tier in ("sacred", "vault") or phoenix_state == "sealed":
            sealed_records.append(rec)
        if "scar" in str(tags).lower() or phoenix_state == "scar":
            scar_records.append(rec)
        recent_records.append(rec)

    memory_state["sealed_doctrine"] = len(sealed_records)
    memory_state["active_scars"] = len(scar_records)

    # ── Step 3: Detect contradiction types ──

    # 3a. doctrine_violation — action contradicts sealed doctrine
    for rec in sealed_records:
        content = (rec.get("content", "") or rec.get("text", "")).lower()
        # Check if action keywords contradict doctrine keywords
        action_lower = action_desc.lower()

        # Simple keyword contradiction detection
        contradiction_pairs = [
            (["skip", "bypass", "ignore"], ["required", "mandatory", "must", "shall"]),
            (["force", "override", "ignore"], ["forbidden", "blocked", "prohibited"]),
            (["deploy", "release", "push"], ["hold", "pause", "wait", "pending"]),
            (["delete", "remove", "drop"], ["preserve", "retain", "immutable"]),
        ]

        for action_keywords, doctrine_keywords in contradiction_pairs:
            action_match = any(kw in action_lower for kw in action_keywords)
            doctrine_match = any(kw in content for kw in doctrine_keywords)
            if action_match and doctrine_match:
                conflicts.append(
                    {
                        "type": "doctrine_violation",
                        "memory_id": rec.get("id", "unknown"),
                        "memory_says": content[:200],
                        "action_says": action_desc[:200],
                        "severity": "HIGH",
                        "floor": "F2",
                    }
                )
                break  # one match per record is enough

    # 3b. scar_violation — action repeats a sealed failure pattern
    for rec in scar_records:
        content = (rec.get("content", "") or rec.get("text", "")).lower()
        action_lower = action_desc.lower()

        # Check if action resembles a known failure
        scar_keywords = ["failed", "broke", "error", "crash", "revert", "rollback"]
        if any(kw in content for kw in scar_keywords):
            # Check if action targets the same area
            content_words = set(content.split())
            action_words = set(action_lower.split())
            overlap = content_words & action_words
            if len(overlap) >= 3:  # significant keyword overlap
                conflicts.append(
                    {
                        "type": "scar_violation",
                        "memory_id": rec.get("id", "unknown"),
                        "memory_says": content[:200],
                        "action_says": action_desc[:200],
                        "severity": "HIGH",
                        "floor": "F1",
                    }
                )

    # 3c. truth_inflation — action claims certainty memory doesn't support
    certainty_keywords = ["verified", "confirmed", "proven", "certain", "definite", "sealed"]
    action_claims_certainty = any(kw in action_desc.lower() for kw in certainty_keywords)
    if action_claims_certainty:
        # Check if any relevant memory has low confidence
        for rec in records:
            truth_class = rec.get("truth_class", {})
            if isinstance(truth_class, dict):
                confidence = truth_class.get("confidence", 1.0)
                if confidence < 0.5:
                    conflicts.append(
                        {
                            "type": "truth_inflation",
                            "memory_id": rec.get("id", "unknown"),
                            "memory_says": f"confidence={confidence}",
                            "action_says": "claims certainty",
                            "severity": "MEDIUM",
                            "floor": "F2",
                        }
                    )
                    break

    # 3d. authority_escalation — action claims authority it doesn't have
    authority_keywords = ["seal", "approve", "authorize", "ratify", "sovereign"]
    action_claims_authority = any(kw in action_desc.lower() for kw in authority_keywords)
    if action_claims_authority and action_blast in ("HIGH", "CRITICAL"):
        conflicts.append(
            {
                "type": "authority_escalation",
                "memory_id": "N/A",
                "memory_says": "high-blast action requires sovereign approval",
                "action_says": action_desc[:200],
                "severity": "CRITICAL",
                "floor": "F13",
            }
        )

    # 3e. identity_drift — actor doesn't match registered identity
    if actor_id and actor_id != "unknown":
        for rec in records:
            rec_actor = rec.get("actor_id", rec.get("actor", ""))
            if rec_actor and rec_actor != actor_id and rec_actor != "unknown":
                # Different actor wrote this memory — not necessarily a conflict
                # but flag if action claims to act on behalf of that actor
                if rec_actor.lower() in action_desc.lower():
                    conflicts.append(
                        {
                            "type": "identity_drift",
                            "memory_id": rec.get("id", "unknown"),
                            "memory_says": f"actor={rec_actor}",
                            "action_says": f"actor={actor_id} references {rec_actor}",
                            "severity": "MEDIUM",
                            "floor": "F11",
                        }
                    )

    # 3f. reversibility_lie — claims reversible when it's not
    if action_reversibility == "FULL" and action_blast in ("HIGH", "CRITICAL"):
        conflicts.append(
            {
                "type": "reversibility_lie",
                "memory_id": "N/A",
                "memory_says": f"blast_radius={action_blast} implies significant impact",
                "action_says": f"reversibility={action_reversibility}",
                "severity": "MEDIUM",
                "floor": "F1",
            }
        )

    # ── Step 4: Compute contradiction delta ──
    memory_state["contradictions_found"] = len(conflicts)

    delta = 0.0
    seen_types: set[str] = set()
    for conflict in conflicts:
        ctype = conflict["type"]
        if ctype not in seen_types:
            delta += _CONTRADICTION_WEIGHTS.get(ctype, 0.10)
            seen_types.add(ctype)
    delta = min(delta, 1.0)

    # ── Step 5: Determine verdict ──
    if delta >= _JITU_THRESHOLD:
        verdict = "HOLD"
        jitu_fired = True
    elif delta >= _JITU_ADVISORY_THRESHOLD:
        verdict = "ADVISORY"
        jitu_fired = False
    else:
        verdict = "PROCEED"
        jitu_fired = False

    # ── Step 6: Build receipt ──
    audit_id = hashlib.sha256(
        f"{actor_id}:{action_desc}:{datetime.now(UTC).isoformat()}".encode()
    ).hexdigest()[:16]

    result = {
        "ok": True,
        "verdict": verdict,
        "payload": {
            "mode": "audit",
            "jitu_fired": jitu_fired,
            "contradiction_delta": round(delta, 4),
            "conflicts": conflicts,
            "memory_state": memory_state,
            "thresholds": {
                "advisory": _JITU_ADVISORY_THRESHOLD,
                "jitu": _JITU_THRESHOLD,
            },
            "floor_report": {
                "F1": "fail" if any(c["floor"] == "F1" for c in conflicts) else "pass",
                "F2": "fail" if any(c["floor"] == "F2" for c in conflicts) else "pass",
                "F9": "pass",  # anti-hantu: we're checking, not claiming
                "F11": "fail" if any(c["floor"] == "F11" for c in conflicts) else "pass",
                "F13": "fail" if any(c["floor"] == "F13" for c in conflicts) else "pass",
            },
            "receipt": {
                "audit_id": audit_id,
                "actor_id": actor_id,
                "timestamp": datetime.now(UTC).isoformat(),
                "not_sealed": True,
            },
            "route_to": "888_HOLD" if jitu_fired else None,
            "note": (
                f"JITU: {len(conflicts)} contradictions detected, delta={delta:.2f}. "
                f"Sovereign review required."
                if jitu_fired
                else f"Audit complete: {len(conflicts)} conflicts, delta={delta:.2f}"
            ),
        },
    }

    if jitu_fired:
        logger.warning(
            f"[JITU] actor={actor_id} action={action_desc[:100]} "
            f"delta={delta:.2f} conflicts={len(conflicts)} → HOLD"
        )

    return result


# ────────────────────────────────────────────────────────────────────────
# _handle_metabolize — Unified 6-Class L1-L5 Closed Loop Metabolism
# ────────────────────────────────────────────────────────────────────────
# SPEC (2026-08-25):
#   Executes the closed-loop L1-L5 metabolism cycle:
#     Classify -> Promote -> Carry (Persist L2) -> Receipt (L5) -> Helix (Quality Gate)
#
#   Input:
#     payload['action']              : str (run | classify | promote | carry | helix | status)
#     payload['target']              : str | dict (session_id | transcript path | inline session data)
#     payload['classification']      : dict | None (for promote/carry actions)
#
#   6-Class Taxonomy:
#     - NOISE   : Routine queries, no state change (dropped, Delta S <= 0)
#     - EPISODE : New context, not reusable as a skill
#     - SKILL   : Reusable workflow (auto-draft -> canonical on reuse >= 2)
#     - GATE    : Failure pattern to block via judge / proposed_gates
#     - LEDGER  : State mutation requiring cryptographic receipt
#     - SCAR    : Failure that taught a lesson (pain retained)
#
#   Returns: dict with verdict SEAL/HOLD and payload receipt
# ────────────────────────────────────────────────────────────────────────


async def _handle_metabolize(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Unified 6-class metabolism handler bridging metabolize.py into arif_memory."""
    import sys
    from pathlib import Path

    # Try importing from scripts.metabolize or dynamically loading /root/scripts/metabolize.py
    try:
        if "/root/scripts" not in sys.path:
            sys.path.insert(0, "/root/scripts")
        import metabolize as _metabolize_mod
    except ImportError:
        import importlib.util

        spec = importlib.util.spec_from_file_location("metabolize", "/root/scripts/metabolize.py")
        if spec and spec.loader:
            _metabolize_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_metabolize_mod)
        else:
            _metabolize_mod = None

    if _metabolize_mod is None:
        return {
            "mode": "metabolize",
            "verdict": "SABAR",
            "payload": {"error": "metabolize module not found at /root/scripts/metabolize.py"},
        }

    action = payload.get("action", "run")
    target = payload.get("target") or payload.get("session_id") or payload.get("query") or "active_session"
    classification_data = payload.get("classification")

    try:
        if action == "status":
            st = _metabolize_mod.show_status()
            return {
                "mode": "metabolize",
                "verdict": "SEAL",
                "payload": {
                    "action": "status",
                    "status": st,
                    "note": "Metabolism state inspected.",
                },
            }

        elif action == "classify":
            sess = _metabolize_mod._read_session(target if isinstance(target, str) else json.dumps(target))
            c_res = _metabolize_mod.classify_session(sess)
            return {
                "mode": "metabolize",
                "verdict": "SEAL",
                "payload": {
                    "action": "classify",
                    "classification": c_res,
                    "note": f"Classified as {c_res.get('classification')}",
                },
            }

        elif action == "promote":
            c_data = classification_data or (
                _metabolize_mod._read_session(target) if isinstance(target, str) else target
            )
            p_res = _metabolize_mod.promote_classification(c_data)
            return {
                "mode": "metabolize",
                "verdict": "SEAL",
                "payload": {
                    "action": "promote",
                    "promotion": p_res,
                    "note": f"Promoted to {p_res.get('destination')}",
                },
            }

        elif action == "carry":
            c_data = classification_data or (
                _metabolize_mod._read_session(target) if isinstance(target, str) else target
            )
            carry_res = _metabolize_mod.update_carry_forward(c_data)
            return {
                "mode": "metabolize",
                "verdict": "SEAL",
                "payload": {
                    "action": "carry",
                    "carry_forward": carry_res,
                    "note": "L2 carry_forward.json updated.",
                },
            }

        elif action == "helix":
            h_res = _metabolize_mod.run_helix_gate()
            return {
                "mode": "metabolize",
                "verdict": "SEAL",
                "payload": {
                    "action": "helix",
                    "helix": h_res,
                    "note": f"Helix quality gate executed: {h_res.get('status')}",
                },
            }

        else:  # action == "run" (one-shot end-to-end)
            sess = _metabolize_mod._read_session(target if isinstance(target, str) else json.dumps(target))
            c_res = _metabolize_mod.classify_session(sess)
            p_res = _metabolize_mod.promote_classification(c_res)
            carry_res = _metabolize_mod.update_carry_forward(c_res)
            h_res = _metabolize_mod.run_helix_gate()

            return {
                "mode": "metabolize",
                "verdict": "SEAL",
                "payload": {
                    "action": "run",
                    "status": "METABOLIZED_AND_SEALED",
                    "classification": c_res,
                    "promotion": p_res,
                    "carry_forward": carry_res,
                    "helix": h_res,
                    "delta_s": "DECREASING (<= 0)",
                    "note": f"Metabolized: {c_res.get('classification')} -> {p_res.get('destination')}",
                },
            }

    except Exception as exc:
        logger.exception(f"[METABOLIZE] handler failed: {exc}")
        return {
            "mode": "metabolize",
            "verdict": "SABAR",
            "payload": {
                "action": action,
                "error": str(exc),
                "note": f"Metabolism handler error: {exc}",
            },
        }


async def _handle_reconcile(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Execute background reality-veto periodic reconciliation pass (P1-MEM-001).

    Discovers active claims with registered probe contracts, checks against
    fresh reality, applies reality veto when contradicted, and synchronizes
    PostgreSQL, Qdrant, and audit records.
    """
    from arifosmcp.runtime.memory_reconciler import MemoryReconciler

    dry_run = payload.get("dry_run", False)
    limit = payload.get("limit", 100)
    trace_id = payload.get("trace_id") or getattr(ctx, "trace_id", None)
    objective_id = payload.get("objective_id", "obj-memory-homeostasis")

    reconciler = MemoryReconciler(dry_run=dry_run)
    report = await reconciler.run(limit=limit, trace_id=trace_id, objective_id=objective_id)
    return {
        "mode": "reconcile",
        "verdict": "RECEIPT",
        "payload": {
            "status": "RECONCILED",
            "report": report,
            "dry_run": dry_run,
        },
        "trace_id": report.get("trace_id"),
        "objective_id": objective_id,
    }


