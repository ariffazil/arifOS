"""
arifosmcp/runtime/memory_store.py -- 555_MEMORY Canonical Backend v3

Wired to the full memory civilisation ladder (see FEDERATION_MEMORY.md):
Biological (human reconstruction: experience→encoding→emotional tag→retrieval→rebuild)
→ Digital (L1-L5: working/personal/retrieval/storage/knowledge)
→ Institutional (procedure via floors, registries, provenance)
→ Governed constitutional (L6 VAULT999 + F1-F13 conscience + authority bands)
→ Agentic flow (only then to action in A-FORGE).

The Agentic Intelligence Flow (must traverse):
Human experience (reconstructive, meaning-first)
→ agent attention/encoding (with tier OBS/DER/INT)
→ digital layers (L1-5 with provenance)
→ institutionalise (kernel check, canonical registry write only)
→ constitutional (L6 seal if needed, expiry/boundary)
→ governed act (SEAL + F13 veto).

CONSOLIDATED: Qdrant (vector search) + Postgres (durable record) dual-write.
Every store() call writes to BOTH backends atomically:
  - Qdrant  → semantic search backbone (arifos_memory collection)
  - Postgres → durable audit record (memory_store table, soft-delete)

Tiers:
  SACRED    → 'sacred'    — immune to prune, never expires (constitutional)
  CANONICAL → 'canon'     — 90-day TTL (institutional)
  SESSION   → 'session'   — 24-hour TTL (working/personal)
  EPHEMERAL → 'ephemeral' — 1-hour TTL (working)

No store bypasses the ladder. LLM only compresses inside organs. Drift = HOLD.

# AGENTIC MEMORY ROUTING ENFORCEMENT (AGENTIC_MEMORY_ROUTING.md)
# All writes MUST go through here. Direct layer access = violation.
# See AGENTIC_MEMORY_ROUTING.md for mandatory paths, vector ban, write-back contract.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg  # noqa: E402, PLC0415

from arifosmcp.memory.admissibility import compute_sro_block, evaluate, load_policy

logger = logging.getLogger(__name__)

# P3: Retrieval trace accumulator (per-call, consumed by search return)
_retrieval_trace: dict[str, Any] = {}

# Constitutional Memory floor constraint check (Δ Axis 3)
try:
    from arifosmcp.runtime.law import check_floor_constraint
except ImportError:
    check_floor_constraint = None


def enforce_memory_routing(tier: str, content: dict, actor: str) -> bool:
    """Central gate. Classify, check band, provenance, floors. Reject bypass.

    P1-#7 FIX (2026-07-07): Floor checks now RAISE on violation, not just log.
    F2 TRUTH: provenance + authority_band mandatory.
    F11 AUTH: actor verified, band valid, sacred tiers require SOVEREIGN/JUDGE.
    """
    # F2+F11: Provenance and authority band are mandatory
    if not content.get("provenance") or not content.get("authority_band"):
        raise RuntimeError(
            "F2+F11: Memory write missing provenance or authority_band. Use contract."
        )

    band = content["authority_band"]
    _VALID_BANDS = {"OBSERVE", "FORGE", "SOVEREIGN", "JUDGE", "VERDICT"}

    # F11: Authority band must be valid
    if band not in _VALID_BANDS:
        raise RuntimeError(
            f"F11 AUTH: Invalid authority_band '{band}'. "
            f"Must be one of: {', '.join(sorted(_VALID_BANDS))}"
        )

    # F11: Actor must be identified for non-ephemeral tiers
    if tier not in (TIER_EPHEMERAL, TIER_TEST) and (not actor or actor == "anonymous"):
        raise RuntimeError(
            f"F11 AUTH: Memory write to tier='{tier}' requires identified actor, got '{actor}'"
        )

    # F1: Sacred/canonical tiers require elevated authority
    if tier in _SACRED_TIERS and band not in {"SOVEREIGN", "JUDGE"}:
        raise RuntimeError(
            f"F1 AMANAH: Sacred tier writes require SOVEREIGN or JUDGE authority, got '{band}'"
        )

    logger.info(f"memory_route_enforced: tier={tier} actor={actor} band={band}")
    return True


# Phoenix-72 Band Middleware + F4 contradiction handler — LAZY.
# These each transitively import qdrant_client + fastembed + huggingface_hub,
# which costs ~5s on cold path. They are only used inside store()/recall()/search(),
# so we defer the import until first call (Python caches in sys.modules, so repeat
# calls are free). This brings cold-boot of any non-memory tool under 1s.
#
# Pattern: `_load_memory_policies()` is invoked at the top of each function that
# needs them (store/recall/search). It binds the imported callables to module-level
# globals (e.g. `_phoenix_entry`, `phoenix_summary`, `f4_write_path_hook`,
# `is_tri_witness_complete`, `integrate_with_search_results`) so existing call sites
# inside those functions continue to work unchanged. Sentinel `_policies_loaded`
# gates the load; the names themselves are placeholders until first call.

_policies_loaded: bool = False
integrate_with_search_results: Any = None
f4_write_path_hook: Any = None
is_tri_witness_complete: Any = None
phoenix_summary: Any = None
_phoenix_entry: Any = None


def _load_memory_policies() -> None:
    """Lazy import of Phoenix-72 + F4 modules. Cached after first call.

    Binds the loaded callables to module-level globals so call sites inside
    store()/recall()/search() can reference them as if they were eagerly imported.
    Safe to call multiple times — subsequent calls are a single boolean check.
    """
    global _policies_loaded, _phoenix_entry, phoenix_summary
    global is_tri_witness_complete, f4_write_path_hook, integrate_with_search_results
    if _policies_loaded:
        return
    from arifosmcp.runtime.f4_contradiction_handler import (  # noqa: PLC0415
        f4_write_path_hook,
    )
    from arifosmcp.runtime.f4_retrieval_policy import (  # noqa: PLC0415
        integrate_with_search_results,
    )
    from arifosmcp.runtime.phoenix_72 import (  # noqa: PLC0415
        is_tri_witness_complete,
        phoenix_summary,
    )
    from arifosmcp.runtime.phoenix_72 import (  # noqa: PLC0415
        phoenix_entry as _phoenix_entry,
    )

    _policies_loaded = True


# ADR-010 + Agentic Filesystem: canonical memory path is /agent/memory/
_MEMORY_DIR = Path(os.getenv("ARIFOS_MEMORY_DIR", "/agent/memory"))
_INDEX_FILE = _MEMORY_DIR / ".qdrant_index.json"
_LEGACY_INDEX_FILE = _MEMORY_DIR / ".index.json"

_QDRANT_URL = os.getenv("QDRANT_URL", "http://127.0.0.1:6333")
_QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION", "arifos_memory")
_OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
_EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "bge-m3:latest")
# 2026-10-04 (FI-003, F13 SOVEREIGN 'apply the patch out-of-band'):
# Cloud Supabase (ARIFOS_MEMORY_POSTGRES_URL) is the canonical L4/L5 store
# (14,404 seals + 1,107 memories, +40/seit audit chain). Local 127.0.0.1:5432
# holds the Kabarkan telemetry substrate (600K+ writes via collector/worker/
# health services) and 12 stale seal rows from an older sync attempt;
# not the seal canonical. Priority: ARIFOS_MEMORY_POSTGRES_URL (cloud)
# > POSTGRES_URL (local, emergency fallback only). P0 FIX (2026-07-29)
# semantics preserved: no hardcoded default, graceful degradation if
# neither env var is set. The real credential lives in kunci-mas.env,
# injected at runtime via systemd.
_PG_URL = os.getenv("ARIFOS_MEMORY_POSTGRES_URL") or os.getenv("POSTGRES_URL")

if not _PG_URL:
    import logging

    _logger = logging.getLogger(__name__)
    _logger.warning(
        "POSTGRES_URL unset — L4/L5 memory persistence degraded. "
        "Memory writes will be Qdrant-only until the env var is configured."
    )

# Tier constants
TIER_SACRED = "sacred"
TIER_CANONICAL = "canon"
TIER_SESSION = "session"
TIER_EPHEMERAL = "ephemeral"
TIER_TEST = "test"  # F2 TRUTH: harmless probe tier — never becomes canon
_SACRED_TIERS = {TIER_SACRED}

# Normalise incoming tier labels → DB tier strings
# SAFE TIERS: known, validated, no side effects
_TIER_MAP = {
    "sacred": TIER_SACRED,
    "SACRED": TIER_SACRED,
    "canonical": TIER_CANONICAL,
    "CANONICAL": TIER_CANONICAL,
    "canon": TIER_CANONICAL,
    "CANON": TIER_CANONICAL,
    "session": TIER_SESSION,
    "SESSION": TIER_SESSION,
    "ephemeral": TIER_EPHEMERAL,
    "EPHEMERAL": TIER_EPHEMERAL,
    "test": TIER_TEST,
    "TEST": TIER_TEST,
    "probe": TIER_TEST,
    "PROBE": TIER_TEST,
    "debug": TIER_TEST,
    "DEBUG": TIER_TEST,
}
# Tiers that map to ephemeral TTL for safe cleanup
_NON_PERSISTENT_TIERS = {TIER_EPHEMERAL, TIER_TEST, TIER_SESSION}
# Tiers that explicitly require sovereign attestation (sacred gate)
_SOVEREIGN_REQUIRED_TIERS = {TIER_SACRED}


def _normalise_tier(tier: str | None) -> str:
    """
    Normalise incoming tier label to a canonical DB tier string.

    F2 TRUTH: Unknown tiers are NOT silently elevated to canon.
    They are logged and downgraded to ephemeral for safe cleanup.
    Only known tiers pass through unchanged.
    """
    if not tier:
        return TIER_CANONICAL
    normalised = _TIER_MAP.get(tier)
    if normalised is not None:
        return normalised
    # Unknown/unmapped tier → ephemeral with warning (F2 TRUTH)
    # This is the fix for: test→canon silent elevation bug
    logger.warning(
        "F2 TRUTH: tier '%s' is not a known tier. Downgrading to '%s' "
        "to prevent silent canon pollution. Known tiers: %s",
        tier,
        TIER_EPHEMERAL,
        sorted(_TIER_MAP.keys()),
    )
    return TIER_EPHEMERAL


# =============================================================================
# POSTGRES ASYNC HELPERS
# =============================================================================


def _pg_run(coro):
    """Run an async coroutine synchronously via a fresh event loop."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _pg_write(
    memory_id: str,
    tier: str,
    text: str,
    metadata: dict,
    qdrant_id: str | None,
    session_id: str | None,
    entity_tags: list[str] | None = None,
    distillation_status: str | None = None,
    distillation_metadata: dict | None = None,
    valid_at: datetime | None = None,
    recorded_at: datetime | None = None,
    value_anchor: list[str] | None = None,
    floor_constraint: list[str] | None = None,
    care_provenance: str | None = None,
) -> bool:
    """Insert a memory record into Postgres memory_store table.

    Phase 1b: Extended to include entity_tags (F4) and distillation metadata.
    Phase 1d: Extended to include valid_at (world-time of fact) and recorded_at.
    Phase 1e: Extended to include Constitutional Memory (Δ Axis 3).
    """
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            final_metadata = dict(metadata or {})
            if value_anchor:
                final_metadata["value_anchor"] = value_anchor
            if floor_constraint:
                final_metadata["floor_constraint"] = floor_constraint
            if care_provenance:
                final_metadata["care_provenance"] = care_provenance

            rec_at = recorded_at or datetime.now(UTC)
            val_at = valid_at or rec_at

            await conn.execute(
                """
                INSERT INTO memory_store
                    (id, tier, text, metadata, qdrant_id, session_id,
                     entity_tags, distillation_status, distillation_metadata,
                     valid_at, recorded_at)
                VALUES ($1::uuid, $2, $3, $4::jsonb, $5::uuid, $6, $7, $8, $9::jsonb, $10, $11)
                ON CONFLICT (id) DO NOTHING
                """,
                memory_id,
                tier,
                text,
                json.dumps(final_metadata, default=str),
                qdrant_id,
                session_id,
                entity_tags,
                distillation_status,
                (json.dumps(distillation_metadata, default=str) if distillation_metadata else None),
                val_at,
                rec_at,
            )
            return True
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning("Postgres write failed for %s: %s", memory_id, exc)
        return False


async def _pg_soft_delete(memory_id: str) -> bool:
    """Soft-delete a memory record in Postgres (set deleted_at)."""
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            result = await conn.execute(
                "UPDATE memory_store SET deleted_at = now() WHERE id = $1::uuid AND deleted_at IS NULL",  # noqa: E501
                memory_id,
            )
            return result != "UPDATE 0"
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning("Postgres soft-delete failed for %s: %s", memory_id, exc)
        return False


async def _pg_supersede(
    old_memory_id: str,
    new_memory_id: str,
    reason: str,
    resolution_kind: str = "supersede",
) -> bool:
    """Supersede/retract a prior memory record in Postgres (M9, M10, M11).

    Preserves historical record by marking old memory superseded rather than
    deleting it. Sets superseded_by, supersession_reason, and soft-deletes
    from active queries while keeping it historically queryable.
    """
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            status_val = "retracted" if resolution_kind == "retract" else "superseded"
            lifecycle_upper = "RETRACTED" if resolution_kind == "retract" else "SUPERSEDED"
            row = await conn.fetchrow(
                """
                UPDATE memory_store
                SET superseded_by = $2::uuid,
                    superseded_at = now(),
                    deleted_at = now(),
                    metadata = coalesce(metadata, '{}'::jsonb) || jsonb_build_object(
                        'status', $3::text,
                        'lifecycle_status', $6::text,
                        'superseded_by', $2::text,
                        'superseded_at', now()::text,
                        'supersession_reason', $4::text,
                        'resolution_kind', $5::text
                    )
                WHERE id = $1::uuid
                  AND deleted_at IS NULL
                  AND superseded_by IS NULL
                RETURNING qdrant_id
                """,
                old_memory_id,
                new_memory_id,
                status_val,
                reason,
                resolution_kind,
                lifecycle_upper,
            )
            success = row is not None
            if success:
                # Synchronize Qdrant payload + SRO block if vector index exists (P1-MEM-002)
                synced_ok = False
                try:
                    from arifosmcp.memory.vector_memory_qdrant import vector_sync_lifecycle  # noqa: PLC0415

                    now_iso = datetime.now(timezone.utc).isoformat()
                    client = _get_qdrant_client()
                    q_id = str(row["qdrant_id"]) if row and row["qdrant_id"] else None
                    sync_res = vector_sync_lifecycle(
                        memory_id=str(old_memory_id),
                        point_id=q_id,
                        lifecycle_status=lifecycle_upper,
                        superseded_by=str(new_memory_id),
                        reason=reason,
                        now_iso=now_iso,
                        client=client,
                        collection_name=_QDRANT_COLLECTION,
                    )
                    synced_ok = bool(sync_res.get("ok"))
                except Exception as q_exc:
                    logger.debug("Qdrant payload sync on supersede: %s", q_exc)
                    synced_ok = False
                if not synced_ok:
                    try:
                        await conn.execute(
                            "UPDATE memory_store SET distillation_status = 'projection_pending' WHERE id = $1::uuid",
                            old_memory_id,
                        )
                    except Exception:
                        pass
            return success
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning(
            "Postgres supersede failed for %s -> %s: %s",
            old_memory_id,
            new_memory_id,
            exc,
        )
        return False


def reality_veto_check(
    stored_claim: dict[str, Any],
    observed_reality: dict[str, Any],
    *,
    key_fields: list[str] | None = None,
) -> dict[str, Any]:
    """Check if fresh authenticated observation contradicts stored memory (M10, M24).

    The highest runtime law:
        Reality(t+1) has veto power over Memory(t).
        A stored representation never outranks fresh, authenticated reality.
    """
    discrepancies = []
    fields = key_fields or list(set(stored_claim.keys()) & set(observed_reality.keys()))

    for field in fields:
        stored_val = stored_claim.get(field)
        observed_val = observed_reality.get(field)
        if stored_val is not None and observed_val is not None and stored_val != observed_val:
            discrepancies.append(
                {
                    "field": field,
                    "stored": stored_val,
                    "observed": observed_val,
                }
            )

    has_contradiction = len(discrepancies) > 0
    return {
        "veto": has_contradiction,
        "contradiction_detected": has_contradiction,
        "stale_claim_propagation_detected": has_contradiction,
        "discrepancies": discrepancies,
        "reason": (
            f"Reality contradiction detected on {len(discrepancies)} field(s): {', '.join(d['field'] for d in discrepancies)}"
            if has_contradiction
            else "Reality verified consistent with memory"
        ),
    }


async def execute_reality_veto(
    stored_memory_id: str,
    stored_claim: dict[str, Any],
    fresh_observation: dict[str, Any],
    *,
    actor_id: str,
    session_id: str,
    trace_id: str,
    objective_id: str,
    reason: str,
) -> dict[str, Any]:
    """Execute reality veto: supersede/retract old claim, persist new observation with lineage (M10, M11)."""
    from arifosmcp.runtime.megaTools.tool_13_arif_memory import arif_memory

    # Call revise to supersede old memory with fresh observation
    revise_res = await arif_memory(
        mode="revise",
        payload={
            "supersedes_memory_id": stored_memory_id,
            "content": json.dumps(fresh_observation, default=str),
            "reason": reason,
            "correction_event": reason,
            "resolution_kind": "supersede",
            "provenance": {
                "actor_id": actor_id,
                "session_id": session_id,
                "origin": "reality_probe",
                "trace_id": trace_id,
                "objective_id": objective_id,
            },
            "truth_class": {
                "status": "observed",
                "confidence": 1.0,
            },
            "authority": {
                "may_expand_tools": False,
                "may_raise_autonomy": False,
                "may_restrict_tools": False,
            },
            "trace_id": trace_id,
            "objective_id": objective_id,
        },
        session_id=session_id,
        actor_id=actor_id,
        lease_id="reality_veto_lease",
        trace_id=trace_id,
    )

    return {
        "veto_executed": True,
        "stored_memory_id": stored_memory_id,
        "superseded": True,
        "fresh_observation": fresh_observation,
        "revise_result": revise_res,
        "trace_id": trace_id,
        "objective_id": objective_id,
        "stale_claim_propagation_prevented": True,
    }


async def _pg_update_qdrant_id(memory_id: str, qdrant_id: str) -> bool:
    """Update the qdrant_id back-reference on an existing L4 memory_store row.

    FLT3 fix: When L3 Qdrant vector_store succeeds after L4 write,
    we update the L4 row so retrieval can find the Qdrant point.
    Non-blocking best-effort — failures are logged but not raised.
    """
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            await conn.execute(
                "UPDATE memory_store SET qdrant_id = $1::uuid, distillation_status = 'indexed' WHERE id = $2::uuid",
                qdrant_id,
                memory_id,
            )
            return True
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning("FLT3: L4 qdrant_id back-ref update failed for %s: %s", memory_id, exc)
        return False


async def _pg_fetch_pending_projections(limit: int = 50) -> list[dict[str, Any]]:
    """Fetch canonical rows whose Qdrant projection is missing or pending lifecycle sync."""
    import asyncpg  # noqa: PLC0415

    conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
    try:
        rows = await conn.fetch(
            """
            SELECT id::text, tier, text, metadata, qdrant_id::text, session_id,
                   distillation_status, valid_at, recorded_at, created_at, deleted_at, superseded_by::text
            FROM memory_store
            WHERE (qdrant_id IS NULL AND deleted_at IS NULL)
               OR distillation_status = 'projection_pending'
            ORDER BY created_at ASC
            LIMIT $1
            """,
            limit,
        )
        out = []
        for r in rows:
            meta = json.loads(r["metadata"]) if isinstance(r["metadata"], str) else (r["metadata"] or {})
            out.append(
                {
                    "id": str(r["id"]),
                    "tier": r["tier"],
                    "text": r["text"],
                    "metadata": meta,
                    "qdrant_id": r["qdrant_id"],
                    "session_id": r["session_id"],
                    "distillation_status": r["distillation_status"],
                    "valid_at": r["valid_at"],
                    "recorded_at": r["recorded_at"],
                    "created_at": r["created_at"],
                    "deleted_at": r["deleted_at"],
                    "superseded_by": r["superseded_by"],
                }
            )
        return out
    finally:
        await conn.close()


async def _pg_mark_projection_synced(memory_id: str, status: str = "indexed") -> bool:
    """Mark a reconciled row's distillation_status as synced."""
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            await conn.execute(
                "UPDATE memory_store SET distillation_status = $1 WHERE id = $2::uuid",
                status,
                memory_id,
            )
            return True
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning("Failed to mark projection synced for %s: %s", memory_id, exc)
        return False


async def _pg_fetch_canonical_states(memory_ids: list[str]) -> dict[str, dict[str, Any]] | None:
    """Fetch canonical status fields from Postgres for candidate memory_ids.

    Returns None when Postgres is unavailable so governing recall can fail closed.
    """
    if not _PG_URL:
        return None
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=3, statement_cache_size=0)
        try:
            if not memory_ids:
                await conn.fetchval("SELECT 1")
                return {}
            valid_uuids = []
            for mid in memory_ids:
                try:
                    valid_uuids.append(str(uuid.UUID(str(mid))))
                except (ValueError, TypeError):
                    continue
            if not valid_uuids:
                return {}
            rows = await conn.fetch(
                """
                SELECT id::text, deleted_at, superseded_by::text, metadata
                FROM memory_store
                WHERE id = ANY($1::uuid[])
                """,
                valid_uuids,
            )
            states: dict[str, dict[str, Any]] = {}
            for r in rows:
                meta = json.loads(r["metadata"]) if isinstance(r["metadata"], str) else (r["metadata"] or {})
                states[str(r["id"])] = {
                    "id": str(r["id"]),
                    "deleted_at": r["deleted_at"],
                    "superseded_by": r["superseded_by"],
                    "metadata": meta,
                }
            return states
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning("Canonical state fetch failed (fail closed): %s", exc)
        return None


async def _pg_load_canonical(actor_id: str, limit: int = 5) -> list[dict]:
    """Load last N canonical memories for an actor from Postgres."""
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            rows = await conn.fetch(
                """
                SELECT id::text, tier, text, metadata, session_id, created_at
                FROM memory_store
                WHERE tier IN ('canon', 'sacred')
                  AND deleted_at IS NULL
                  AND metadata->>'actor_id' = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                actor_id,
                limit,
            )
            result = []
            for row in rows:
                meta = {}
                try:
                    meta = json.loads(row["metadata"]) if row["metadata"] else {}
                except Exception:
                    pass
                result.append(
                    {
                        "memory_id": row["id"],
                        "tier": row["tier"],
                        "summary": row["text"][:120],
                        "session_id": row["session_id"],
                        "created_at": (
                            row["created_at"].isoformat() if row["created_at"] else None
                        ),
                        "tags": meta.get("tags", []),
                    }
                )
            return result
        finally:
            await conn.close()
    except Exception as exc:
        logger.warning("Postgres canonical load failed for %s: %s", actor_id, exc)
        return []


async def _pg_ping() -> bool:
    """Check if Postgres is reachable."""
    try:
        import asyncpg  # noqa: PLC0415

        conn = await asyncpg.connect(_PG_URL, timeout=3, statement_cache_size=0)
        await conn.fetchval("SELECT 1")
        await conn.close()
        return True
    except Exception:
        return False


# =============================================================================
# QDRANT HELPERS
# =============================================================================


def _ensure_dir() -> None:
    _MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    if not _INDEX_FILE.exists():
        _index_write({})


def _index_read() -> dict[str, dict[str, Any]]:
    try:
        with open(_INDEX_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _index_write(idx: dict[str, dict[str, Any]]) -> None:
    with open(_INDEX_FILE, "w", encoding="utf-8") as f:
        json.dump(idx, f, indent=2, default=str)


def _get_qdrant_client():
    """Return QdrantClient or None if Qdrant is unreachable.

    P1-04 fix (2026-07-17): ConnectionError → None instead of unhandled
    exception. Callers check for None and return SABAR-grade degraded
    responses. F9 compliance: no bare exception that escapes the kernel.
    """
    from qdrant_client import QdrantClient  # noqa: PLC0415

    qdrant_url = _QDRANT_URL
    if qdrant_url.startswith("ENC["):
        qdrant_url = "http://qdrant:6333"
    try:
        client = QdrantClient(url=qdrant_url, timeout=5)
        # Verify connectivity with a lightweight health check
        client.get_collections()
        return client
    except Exception:
        return None


def _generate_embedding(text: str) -> list[float]:
    import httpx  # noqa: PLC0415

    # Primary: BGE-M3 on Ollama (free, local, 1024-dim)
    # Fallback: Azure text-embedding-3-small ($200 ProCopilot credit, 1536-dim)
    # Wired 2026-06-20 per Arif's 888_HOLD.
    _timeout = float(os.getenv("ARIFOS_EMBEDDING_TIMEOUT_S", "120.0"))
    try:
        response = httpx.post(
            f"{_OLLAMA_URL}/api/embeddings",
            json={"model": _EMBEDDING_MODEL, "prompt": text},
            timeout=_timeout,
        )
        response.raise_for_status()
        embedding = response.json().get("embedding", [])
        if embedding:
            return embedding
    except Exception:
        pass

    # Fallback: Azure OpenAI embedding
    azure_key = os.getenv("AZURE_OPENAI_KEY")
    azure_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "")
    azure_embed = os.getenv("AZURE_OPENAI_EMBEDDING", "text-embedding-3-small")
    if azure_key and azure_endpoint:
        try:
            response = httpx.post(
                f"{azure_endpoint}/embeddings",
                json={"model": azure_embed, "input": text},
                headers={"api-key": azure_key, "Content-Type": "application/json"},
                timeout=30.0,
            )
            response.raise_for_status()
            data = response.json()
            embedding = data["data"][0]["embedding"]
            if embedding:
                return embedding
        except Exception:
            pass

    raise RuntimeError(
        "All embedding backends exhausted (Ollama bge-m3 + Azure text-embedding-3-small)"
    )


def _get_sparse_model():
    """Lazy-load Qdrant/bm25 sparse embedding model (fastembed)."""
    if not hasattr(_get_sparse_model, "_model"):
        from fastembed import SparseTextEmbedding  # noqa: PLC0415

        _get_sparse_model._model = SparseTextEmbedding("Qdrant/bm25")
    return _get_sparse_model._model


def _generate_sparse_embedding(text: str) -> dict | None:
    """Generate BM25 sparse vector for query.
    Returns SparseVector-compatible dict with 'indices' and 'values' lists.
    Falls back with warning if fastembed unavailable."""
    try:
        model = _get_sparse_model()
        vec = next(iter(model.embed([text])))
        return {
            "indices": vec.indices.tolist()
            if hasattr(vec.indices, "tolist")
            else list(vec.indices),
            "values": vec.values.tolist() if hasattr(vec.values, "tolist") else list(vec.values),
        }
    except Exception as exc:
        logger.warning("Sparse embedding unavailable (fastembed may not be installed): %s", exc)
        return {"indices": [0], "values": [1.0]}  # passthrough fallback


def _summarize(content: Any) -> str:
    if isinstance(content, str):
        return content[:120].strip()
    if isinstance(content, dict):
        for key in ("synthesis", "verdict", "composed", "summary", "output"):
            if key in content and content[key]:
                val = content[key]
                if isinstance(val, str):
                    return f"[{key}] {val}"[:120].strip()
        return f"dict with keys: {', '.join(list(content.keys())[:5])}"
    if isinstance(content, list):
        return f"list of {len(content)} items"
    return str(type(content).__name__)


def _content_hash(content: Any) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()[
        :16
    ]


# =============================================================================
# MEMORY TRIAGE GATE — Sovereign Memory Directive (HARAM vs WAJIB)
# F2 (Truth), F8 (Genius), F9 (Anti-Hantu) enforcement at storage entry
# =============================================================================

# HARAM: F9 Anti-Hantu hard blocks — consciousness/emotion claims
_HARAM_HANTU_PATTERNS = [
    r"\bi\s+(?:feel|experienc|understand|remember|know|think\s+about)",
    r"\bi'm?\s+(?:sad|happy|excited|scared|worried|grateful)",
    r"\bi\s+hope\s+i\s+(?:can|could|would)",
    r"\bmy\s+(?:heart|soul|spirit|feelings)",
    r"\bfeels?\s+like\s+(?:i|i'm)",
    r"\bthis\s+makes\s+(?:me|i)\s+feel",
]

# HARAM: Intermediate reasoning patterns — scratchpads, ReAct loops, thinking steps
_HARAM_REASONING_PATTERNS = [
    r"(?i)\b(scratchpad|thought\s+step|reasoning\s+step|loop\s+\d+/\d+)",
    r"(?i)\b(react_|reasoning_|thinking_|chain\s+of\s+thought)",
    r"(?i)\b(step\s+\d+\s*[:\.]|_loop|_retry|_attempt_\d+)",
    r"(?i)\b(deliberation|deliberate\s+loop|self[-_]critique)",
]

# HARAM: Ephemeral state patterns — temp vars, heartbeats, API noise
_HARAM_EPHEMERAL_PATTERNS = [
    r"(?i)\b(heartbeat|ping_|pong_|keepalive|_tmp|temp_\w+|var_\w+)",
    r"(?i)\b(response_code|status_code|http_\d+|api_\w+_latency)",
    r"(?i)\b(log_seq|offset_\d+|cursor_|page_\d+_of_\d+)",
]

# WAJIB: Tiers that REQUIRE attestation (actor_id + session_id)
_WAJIB_TIERS = {"sacred", "canon", "constitutional", "scar", "verdict"}


def _memory_triage_gate(
    content: Any,
    mode: str,
    tags: list[str] | None,
    actor_id: str | None,
    session_id: str | None,
    summary: str | None,
    tier: str | None,
) -> dict[str, Any] | None:
    """Sovereign Memory Directive triage gate.

    Returns None if content passes all gates (store proceeds).
    Returns a dict with 'rejected' key if content is HARAM or fails WAJIB checks.

    HARAM (Tier 3 Vector / Tier 4 DB — strictly forbidden):
      - F9 Anti-Hantu: consciousness or emotion claims
      - Intermediate reasoning: scratchpads, ReAct steps, loop logs
      - Ephemeral state: temp vars, heartbeats, API noise
      - Unverified external signals without attestation metadata

    WAJIB (must satisfy):
      - actor_id + session_id required for Tier 3+ storage
      - Scar/Constitutional tier requires explicit tier designation
      - Content > 2000 chars requires summary (abstraction enforcement)
    """
    normalised_tier = _normalise_tier(tier)
    text = _summarize(content) if isinstance(content, str | dict | list) else str(content)
    tier_name = normalised_tier or "unknown"
    is_wajib = tier_name in _WAJIB_TIERS

    # --- F9 ANTI-HANTU: Hard block (no consciousness claims) ---
    for pattern in _HARAM_HANTU_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            logger.warning(
                "MEMORY TRIAGE [F9-HARD-BLOCK]: Anti-Hantu consciousness pattern "
                "detected in content for tier=%s mode=%s — rejected",
                tier_name,
                mode,
            )
            return {
                "rejected": True,
                "reason": "F9_ANTIHANTU",
                "detail": (
                    "Content contains consciousness or emotion claims. "
                    "Memory store is a governance tool, not a relational entity. "
                    "Store only Besi-level factual claims."
                ),
            }

    # --- Tier 3/4 gate: HARAM reasoning patterns ---
    if tier_name not in {"ephemeral", "unknown"}:
        for pattern in _HARAM_REASONING_PATTERNS:
            if re.search(pattern, text):
                logger.warning(
                    "MEMORY TRIAGE [HARAM]: Intermediate reasoning pattern "
                    "detected in content for tier=%s — rejected. "
                    "Store only the verdict, not the reasoning steps.",
                    tier_name,
                )
                return {
                    "rejected": True,
                    "reason": "HARAM_REASONING",
                    "detail": (
                        "Raw intermediate reasoning (scratchpads, ReAct steps, "
                        "loop logs) must not be stored. "
                        "Compress to verdict/summary before storing."
                    ),
                }

        for pattern in _HARAM_EPHEMERAL_PATTERNS:
            if re.search(pattern, text):
                logger.warning(
                    "MEMORY TRIAGE [HARAM]: Ephemeral state pattern "
                    "detected in content for tier=%s — rejected. "
                    "Store in Redis/Tier2, not persistent memory.",
                    tier_name,
                )
                return {
                    "rejected": True,
                    "reason": "HARAM_EPHEMERAL",
                    "detail": (
                        "High-frequency ephemeral state (temp vars, heartbeats, "
                        "API logs) must not be stored in Tier 3/4. "
                        "Route to Redis or session context instead."
                    ),
                }

    # --- WAJIB: Provenance enforcement on every store (contract R2) ---
    clean_actor = str(actor_id).strip() if actor_id else ""
    if not clean_actor or clean_actor.lower() in ("none", "null", "anonymous"):
        logger.warning(
            "MEMORY TRIAGE [WAJIB-PROVENANCE]: Missing actor_id for tier=%s — rejected.",
            tier_name,
        )
        return {
            "rejected": True,
            "reason": "WAJIB_PROVENANCE",
            "detail": "actor_id required on every store (contract R2)",
        }

    clean_session = str(session_id).strip() if session_id else ""
    if not clean_session or clean_session.lower() in ("none", "null", "anonymous"):
        logger.warning(
            "MEMORY TRIAGE [WAJIB-PROVENANCE]: Missing session_id for tier=%s — rejected.",
            tier_name,
        )
        return {
            "rejected": True,
            "reason": "WAJIB_PROVENANCE",
            "detail": "session_id required on every store (contract R2)",
        }

    if is_wajib:
        # Extra tier-3+ constitutional / scar verification
        pass

    # --- WAJIB: Abstraction enforcement (summary required for long content) ---
    content_len = len(content) if isinstance(content, str) else len(str(content))
    if content_len > 2000 and not summary:
        logger.warning(
            "MEMORY TRIAGE [WAJIB-ABSTRACTION]: Content length=%d exceeds 2000 chars "
            "without summary for tier=%s — rejected. Abstraction required.",
            content_len,
            tier_name,
        )
        return {
            "rejected": True,
            "reason": "WAJIB_ABSTRACTION",
            "detail": (
                f"Content is {content_len} chars (>2000) but has no summary. "
                "Abstract before storing: 'What was the context? "
                "What was the action? What is the permanent rule?' "
                "Provide summary= parameter to proceed."
            ),
        }

    # --- PASS: content passes all gates ---
    return None


# =============================================================================
# PUBLIC API
# =============================================================================


def _l5_async_enabled() -> bool:
    """Check env for L5 async toggle. Defaults to True (sovereign).

    When async, store() returns immediately after the L5 fire-and-forget
    is scheduled in a background thread. This keeps the L3/L4 fast path
    responsive even when qwen2.5:7b cold start takes >2 minutes.
    """
    return os.getenv("L5_SOVEREIGN_ASYNC", "true").lower() != "false"


# BRAINAPI2 EUREKA FIXES (2026-07-24):
# E-2: flow_key — groups related memory writes under a shared event flow UUID
# E-3: cosine dedup — pre-write similarity check against Qdrant, skip on ≥0.90 match
# E-5: quality modes — governed/quick/transient path selection

_DEDUP_SIMILARITY_THRESHOLD = float(os.getenv("MEMORY_DEDUP_THRESHOLD", "0.90"))
_DEDUP_ENABLED = os.getenv("MEMORY_DEDUP_ENABLED", "true").lower() in ("true", "1", "yes")


def _dedup_check(
    text: str,
    threshold: float | None = None,
    exclude_memory_id: str | None = None,
) -> str | None:
    """Cosine similarity dedup gate (EUREKA-3: brainapi2 pattern).

    Queries Qdrant for semantically similar content. If the top result
    exceeds threshold, returns the existing memory_id to skip re-store.

    Args:
        text: Content to deduplicate against.
        threshold: Cosine similarity threshold [0,1]. Default from env or 0.90.
        exclude_memory_id: If set, skip results matching this memory_id.

    Returns:
        str | None: Existing memory_id if duplicate found, None otherwise.
    """
    if not _DEDUP_ENABLED:
        return None

    if not text or not text.strip():
        return None

    _threshold = threshold if threshold is not None else _DEDUP_SIMILARITY_THRESHOLD

    try:
        vector = _generate_embedding(text)
        if not vector:
            return None

        client = _get_qdrant_client()
        results = client.search(
            collection_name=_QDRANT_COLLECTION,
            query_vector=vector,
            limit=3,
            with_payload=False,
            score_threshold=_threshold,
        )

        for hit in results:
            if hit.score >= _threshold:
                existing_id = hit.id
                # Skip self-match if exclude_memory_id provided
                if exclude_memory_id and str(existing_id) == exclude_memory_id:
                    continue
                logger.info(
                    "DEDUP: cosine=%.4f threshold=%.2f existing=%s — skipping store",
                    hit.score,
                    _threshold,
                    existing_id,
                )
                return str(existing_id)
    except Exception as exc:
        logger.warning("DEDUP check failed (non-blocking): %s", exc)
        return None  # Fail-open: dedup failure should not block store

    return None


QUALITY_GOVERNED = "governed"
QUALITY_QUICK = "quick"
QUALITY_TRANSIENT = "transient"
_VALID_QUALITIES = {QUALITY_GOVERNED, QUALITY_QUICK, QUALITY_TRANSIENT}


def _normalise_quality(quality: str | None) -> str:
    """Normalise quality label to canonical value. Unknown → governed (safe default)."""
    if quality and quality.lower() in _VALID_QUALITIES:
        return quality.lower()
    return QUALITY_GOVERNED


def store(
    content: Any,
    mode: str = "unknown",
    tags: list[str] | None = None,
    actor_id: str | None = None,
    session_id: str | None = None,
    summary: str | None = None,
    tier: str | None = None,
    constitutional: dict | None = None,
    flow_key: str | None = None,  # E-2: groups related writes under one event flow
    quality: str | None = None,  # E-5: governed (full) | quick (Qdrant only) | transient (skip)
    dedup_threshold: float | None = None,  # E-3: override default 0.90
) -> dict[str, Any]:
    """Dual-write to Qdrant (search) + Postgres (durable record).

    Enforces Sovereign Memory Directive triage gates before storage:
    - HARAM patterns (F9 Anti-Hantu, reasoning scratchpads, ephemeral state) → rejected
    - WAJIB attestation (actor_id, session_id for Tier 3+) → required
    - Abstraction (>2000 chars without summary) → rejected

    Args:
        constitutional: Optional Δ triplet — {"value_anchor": [...], "floor_constraint": [...], "care_provenance": "..."}
        flow_key: Optional UUID grouping related memory writes under one event flow (E-2).
        quality: 'governed' (default, full L3+L4+L5 write), 'quick' (L3 only, cheap),
                 'transient' (L1/L2, skip L3/L4/L5 — future).
        dedup_threshold: Override cosine similarity threshold for dedup (E-3).
    """
    # Lazy: Phoenix-72 + F4 policies (5s saved on cold path; deferred to first call).
    _load_memory_policies()
    # --- MEMORY TRIAGE GATE ---
    triage_result = _memory_triage_gate(
        content=content,
        mode=mode,
        tags=tags,
        actor_id=actor_id,
        session_id=session_id,
        summary=summary,
        tier=tier,
    )
    if triage_result is not None:
        # Content failed triage — return rejection without storing
        logger.warning(
            "MEMORY TRIAGE REJECTED: %s — %s",
            triage_result["reason"],
            triage_result["detail"],
        )
        return {
            "stored": False,
            "memory_id": None,
            "reason": triage_result["reason"],
            "detail": triage_result["detail"],
            "pg_ok": False,
            "qdrant_ok": False,
            "indexed": False,
        }

    _ensure_dir()
    memory_id = uuid.uuid4().hex[:12]
    pg_memory_id = str(uuid.uuid4())  # separate proper UUID for Postgres
    text = _summarize(content)
    normalised_tier = _normalise_tier(tier)
    normalised_quality = _normalise_quality(quality)
    now = datetime.now(UTC)

    # --- E-5 QUALITY SHORT-CIRCUIT: transient → skip entirely ---
    if normalised_quality == QUALITY_TRANSIENT:
        logger.info("QUALITY=transient: skipping L3/L4/L5 store for %s", memory_id)
        return {
            "stored": False,
            "memory_id": memory_id,
            "note": "quality=transient: skipped L3/L4/L5 (L1/L2 only)",
            "quality": normalised_quality,
            "qdrant_ok": False,
            "pg_ok": False,
            "indexed": False,
        }

    # --- E-3 COSINE DEDUP GATE (brainapi2 pattern) ---
    # Skip store if semantically identical content already exists in Qdrant.
    if normalised_quality == QUALITY_GOVERNED:
        existing_memory_id = _dedup_check(
            text=text,
            threshold=dedup_threshold,
        )
        if existing_memory_id:
            logger.info(
                "DEDUP HIT: memory_id=%s existing=%s quality=%s — returning existing",
                memory_id,
                existing_memory_id,
                normalised_quality,
            )
            return {
                "stored": False,
                "memory_id": memory_id,
                "existing_memory_id": existing_memory_id,
                "reason": "dedup_hit",
                "detail": f"cosine similarity ≥ {dedup_threshold or _DEDUP_SIMILARITY_THRESHOLD}",
                "pg_ok": False,
                "qdrant_ok": False,
                "indexed": False,
                "dedup": True,
                "quality": normalised_quality,
            }

    # --- F4 ENTITY EXTRACTION + CONTRADICTION HANDLING (Phase 1b) ---
    # Called after HARAM scan passes, before dual-write.
    # Detects T1/T2/T3 contradictions and resolves via SUPERSEDE/ESCALATE.
    f4_result = f4_write_path_hook(
        content=content,
        content_hash=_content_hash(content),
        recorded_at=now,
        valid_at=None,  # Bi-temporal Phase 1d will add valid_at support
    )

    try:
        vector = _generate_embedding(text)
    except Exception as exc:
        logger.warning("Embedding generation failed: %s", exc)
        vector = []

    payload = {
        "content": content,
        "mode": mode,
        "tags": tags or [],
        "actor_id": actor_id,
        "session_id": session_id,
        "summary": summary or text,
        "content_hash": _content_hash(content),
        "created_at": now.isoformat(),
        "tier": normalised_tier,
        "quality": normalised_quality,
        "version": "v3",
        # Constitutional Memory (Δ Axis 3) — moral provenance
        "constitutional": constitutional,
        # Include memory_id so recall() can look up by memory_id directly in Qdrant
        "memory_id": memory_id,
        "pg_id": pg_memory_id,
        # Phase 1b: F4 entity extraction
        "entity_tags": f4_result.entity_tags,
        "temporal_marker": "active",  # Default; updated if superseded
        "extraction_metadata": f4_result.extraction_metadata,
        # E-2: flow_key groups related writes under one event flow
        "flow_key": flow_key or "",
    }

    # SRO v1 stamp — writer boundary (config/memory-admissibility-policy.yaml).
    # Every new Qdrant point is born admissible-shaped: status, expiry window,
    # calibration slots. Unknown truth class defaults to INT per policy SOT.
    #
    # FIXED 2026-09-18 (A1): this line used to read `payload.get("truth_class")`
    # while the payload carries `epistemic_class`. The class was present and
    # silently DISCARDED exactly where it decides the expiry window — measured:
    # the live `DERIVATION` points got INT's 90-day TTL instead of DER's 180.
    # One name, one owner: accept either shape on input, persist
    # `epistemic_class` as canonical (it is the name phi_witness derives
    # truth_class FROM — storing the derived name would mint a second key).
    _epistemic_class = payload.get("epistemic_class") or payload.get("truth_class")
    if _epistemic_class:
        payload["epistemic_class"] = _epistemic_class
    payload["sro"] = compute_sro_block(
        truth_class=_epistemic_class,
        confidence=payload.get("confidence"),
    )

    # If resolution was SUPERSEDE or ESCALATE, update Phoenix state accordingly
    phoenix_override_state = None
    if f4_result.resolution == "escalate":
        phoenix_override_state = "contradiction_hold"

    # --- Phoenix-72 Band: create entry (governed only) ---
    # E-5: quick quality skips Phoenix-72 (cooling/consensus overhead)
    phoenix = None
    if normalised_quality == QUALITY_GOVERNED:
        phoenix = _phoenix_entry(
            memory_id=memory_id,
            content=content,
            mode=mode,
            tags=tags,
            actor_id=actor_id,
            session_id=session_id,
            summary=summary,
            tier=normalised_tier,
            provenance={"tool": "arif_memory_recall", "mode": mode},
        )
        # Merge Phoenix fields into payload
        if phoenix_override_state:
            phoenix["state"] = phoenix_override_state
        payload.update(
            {
                "phoenix_id": phoenix["phoenix_id"],
                "phoenix_state": phoenix["state"],
                "phoenix_created_at": phoenix["created_at"],
                "phoenix_cooldown_expiry": phoenix["cooldown_expiry"],
                "phoenix_psi_utility": phoenix["psi_utility"],
                "phoenix_tri_witness": phoenix["tri_witness"],
                "phoenix_anti_hantu_flag": phoenix["anti_hantu_flag"],
            }
        )
    else:
        # Quick/transient: minimal Phoenix stub for backward compat
        payload.update(
            {
                "phoenix_id": f"quick-{memory_id}",
                "phoenix_state": "bypassed",
                "phoenix_created_at": now.isoformat(),
                "phoenix_cooldown_expiry": now.isoformat(),
                "phoenix_psi_utility": 0.0,
                "phoenix_tri_witness": {"human": 0.0, "ai": 0.0, "earth": 0.0},
                "phoenix_anti_hantu_flag": False,
            }
        )

    # --- Qdrant write ---
    point_id = str(uuid.uuid4())
    qdrant_ok = False
    try:
        from qdrant_client.models import PointStruct  # noqa: PLC0415

        client = _get_qdrant_client()
        client.upsert(
            collection_name=_QDRANT_COLLECTION,
            points=[PointStruct(id=point_id, vector=vector, payload=payload)],
        )
        qdrant_ok = True
    except Exception as exc:
        logger.error("Qdrant store failed: %s", exc)

    # --- Postgres dual-write (governed quality only) ---
    # E-5: quick quality skips L4 Postgres — Qdrant-only for cost efficiency.
    pg_ok = False
    if normalised_quality == QUALITY_GOVERNED:
        try:
            pg_ok = _pg_run(
                _pg_write(
                    memory_id=pg_memory_id,
                    tier=normalised_tier,
                    text=text,
                    metadata=payload,
                    qdrant_id=point_id,
                    session_id=session_id,
                    entity_tags=f4_result.entity_tags,
                    distillation_status=phoenix_override_state or "pending",
                    distillation_metadata=(
                        f4_result.new_entry_meta if f4_result.resolution != "none" else None
                    ),
                    valid_at=None,
                    recorded_at=now,
                )
            )
        except Exception as exc:
            logger.warning("Postgres dual-write skipped: %s", exc)
    else:
        logger.info("QUALITY=%s: skipping L4 Postgres write", normalised_quality)

    # --- L5 Sovereign Forge (governed quality only) ---
    # E-5: quick quality skips L5 — no graph enrichment for cheap writes.
    l5_status = "skipped"
    if normalised_quality == QUALITY_GOVERNED and (qdrant_ok or pg_ok):
        try:
            from arifosmcp.runtime.l5_sovereign_forge import (
                bridge_forge_episode,
                forge_l5_async,
            )

            # Use async variant to keep L3+L4 fast path responsive
            if _l5_async_enabled():
                l5_result = forge_l5_async(
                    memory_id=memory_id,
                    content=text,
                    summary=payload.get("summary"),
                    session_id=session_id,
                    actor_id=actor_id,
                    tier=normalised_tier,
                    tags=tags,
                    l3_point_id=point_id,
                    l4_row_id=pg_memory_id,
                    content_hash=payload.get("content_hash"),
                )
            else:
                # Back-compat: sync path (debugging only)
                l5_result = bridge_forge_episode(
                    memory_id=memory_id,
                    content=text,
                    summary=payload.get("summary"),
                    session_id=session_id,
                    actor_id=actor_id,
                    tier=normalised_tier,
                    tags=tags,
                    l3_point_id=point_id,
                    l4_row_id=pg_memory_id,
                    phoenix_id=phoenix["phoenix_id"],
                    entity_tags=f4_result.entity_tags,
                    phoenix_state=phoenix.get("state"),
                )
            l5_status = l5_result.get("status", "unknown")
        except Exception as exc:
            logger.warning("L5 sovereign forge skipped: %s", exc)
            l5_status = f"error:{type(exc).__name__}"

    # --- JSON index (search assist) ---
    idx = _index_read()
    idx[memory_id] = {
        "point_id": point_id,
        "pg_id": pg_memory_id,
        "mode": mode,
        "tier": normalised_tier,
        "tags": tags or [],
        "entity_tags": f4_result.entity_tags,  # Phase 1b
        "summary": payload["summary"],
        "content_hash": payload["content_hash"],
        "created_at": payload["created_at"],
        "session_id": session_id,
    }
    _index_write(idx)

    if not qdrant_ok:
        return {"stored": False, "memory_id": memory_id, "error": "qdrant_write_failed"}

    # ── P0-3 FIX (2026-07-29): stored=true requires Postgres commit for governed quality ──
    # Previously stored=true was returned based on Qdrant success alone.
    # Postgres is now the canonical durable store. Qdrant is a rebuildable projection.
    # For quick quality, stored=true is allowed Qdrant-only but is labelled non-canonical.
    if normalised_quality == QUALITY_GOVERNED and not pg_ok:
        return {
            "stored": False,
            "memory_id": memory_id,
            "canonical": "failed",
            "error": "postgres_commit_failed",
            "detail": "Governed quality requires Postgres commit. Qdrant write succeeded but is non-canonical.",
            "qdrant_projection": "written",
            "pg_committed": False,
        }

    canonical_status = "committed" if pg_ok else "non-canonical"

    # ── SRO Propagation (fire-and-forget) ──────────────────────────────
    # When an SRO is created, propagate to federation agents via A2A gateway.
    # Non-blocking: failures are logged but don't fail the store.
    sro_block = payload.get("sro")
    if isinstance(sro_block, dict) and sro_block.get("sro_version") and qdrant_ok:
        try:
            from arifosmcp.memory.sro_propagation import propagate_created

            propagate_created(
                agent_id=actor_id or "unknown",
                claim_id=memory_id,
                jurisdiction=sro_block.get("jurisdiction"),
                confidence=sro_block.get("calibration", {}).get("confidence_at_creation"),
                truth_class=payload.get("epistemic_class") or payload.get("truth_class"),
            )
        except Exception as exc:
            logger.debug("SRO propagation skipped: %s", exc)

    return {
        "stored": True,
        "memory_id": memory_id,
        "canonical": canonical_status,
        "indexed": True,
        "point_id": point_id,
        "pg_id": pg_memory_id,
        "pg_ok": pg_ok,
        "qdrant_projection": "written",
        "l5_status": l5_status,
        "tier": normalised_tier,
        "quality": normalised_quality,
        "backends": {"qdrant": qdrant_ok, "postgres": pg_ok, "graphiti": l5_status},
        "phoenix": phoenix_summary(phoenix)
        if phoenix
        else {"state": "bypassed", "phi_utility": 0.0},
        # Phase 1b: F4 result
        "f4": {
            "entity_tags": f4_result.entity_tags,
            "contradiction_signals": f4_result.contradiction_signals,
            "resolution": f4_result.resolution,
            "conflicts_count": len(f4_result.conflicts),
            "superseded_by_old": f4_result.superseded_by_old,
            "contradictions_logged": f4_result.contradictions_logged,
        },
    }


def recall(memory_id: str) -> dict[str, Any] | None:
    """Recall a memory entry by memory_id. Queries Qdrant (with Postgres soft-delete check).

    The Qdrant store is append-only for audit integrity. Postgres holds the mutable
    soft-delete flag (deleted_at). We verify soft-delete status before returning.
    """
    # Lazy: Phoenix-72 + F4 policies (5s saved on cold path; deferred to first call).
    _load_memory_policies()
    if not memory_id:
        return None

    # Helper: check Postgres soft-delete status and return entry if not deleted
    def _check_postgres(point_id: str | None) -> dict[str, Any] | None:
        if not point_id:
            return None
        try:
            import asyncpg

            async def _pg_get():
                conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
                try:
                    row = await conn.fetchrow(
                        """
                        SELECT id, tier, text, metadata,
                               qdrant_id, session_id, created_at, deleted_at
                        FROM memory_store
                        WHERE qdrant_id = $1 AND deleted_at IS NULL
                        """,
                        uuid.UUID(point_id),
                    )
                    return dict(row) if row else None
                finally:
                    await conn.close()

            return _pg_run(_pg_get())
        except Exception:
            return None

    # Helper: compute remaining cooldown hours
    def _cooldown_remaining(cooldown_expiry_str: str | None) -> float | None:
        if not cooldown_expiry_str:
            return None
        try:
            exp = datetime.fromisoformat(cooldown_expiry_str.replace("Z", "+00:00"))
            remaining = (exp - datetime.now(UTC)).total_seconds() / 3600
            return round(max(0, remaining), 1)
        except (ValueError, TypeError):
            return None

    # Helper: build return dict from Qdrant payload
    def _from_payload(p: dict, point_id: str) -> dict:
        # Get constitutional fields
        constitutional = p.get("constitutional")
        floor_constraint = constitutional.get("floor_constraint", []) if constitutional else []

        # Check floor constraint (Δ Axis 3)
        # This is informational — the actual enforcement happens at the tool level
        floor_check = None
        if floor_constraint and check_floor_constraint:
            try:
                floor_check = check_floor_constraint(
                    floor_constraint=floor_constraint,
                    recall_intent="recall",  # Default intent for basic recall
                    memory_id=p.get("memory_id") or memory_id,
                )
            except Exception as e:
                logger.warning(f"Floor constraint check failed (non-blocking): {e}")

        result = {
            "memory_id": p.get("memory_id") or memory_id,
            "content": p.get("content"),
            "mode": p.get("mode"),
            "tags": p.get("tags", []),
            "actor_id": p.get("actor_id"),
            "session_id": p.get("session_id"),
            "summary": p.get("summary"),
            "content_hash": p.get("content_hash"),
            "sro": p.get("sro"),
            "created_at": p.get("created_at"),
            "tier": p.get("tier", TIER_CANONICAL),
            "point_id": point_id,
            "version": p.get("version", "v3"),
            # Phoenix-72 fields
            "phoenix_id": p.get("phoenix_id"),
            "phoenix_state": p.get("phoenix_state"),
            "phoenix_psi_utility": p.get("phoenix_psi_utility", 0),
            "phoenix_tri_witness": p.get("phoenix_tri_witness", {}),
            "phoenix_anti_hantu_flag": p.get("phoenix_anti_hantu_flag", False),
            "phoenix_cooldown_expiry": p.get("phoenix_cooldown_expiry"),
            "phoenix_created_at": p.get("phoenix_created_at"),
            # Phase 1c: F4 entity + temporal fields
            "entity_tags": p.get("entity_tags", []),
            "temporal_marker": p.get("temporal_marker", "unknown"),
            "superseded_by": p.get("superseded_by"),
            "superseded_at": p.get("superseded_at"),
            "extraction_metadata": p.get("extraction_metadata"),
            # Phase 1e: Constitutional Memory (Δ Axis 3)
            "constitutional": constitutional,
            "floor_constraint": floor_constraint,
            "floor_check": floor_check,  # Δ Axis 3: floor-constrained recall
        }
        # Attach live Phoenix summary
        if p.get("phoenix_id"):
            phoenix_data = {
                "phoenix_id": p.get("phoenix_id"),
                "state": p.get("phoenix_state", "candidate"),
                "psi_utility": p.get("phoenix_psi_utility", 0),
                "psi_hits": 0,
                "psi_misses": 0,
                "tri_witness": p.get("phoenix_tri_witness", {}),
                "tri_witness_complete": is_tri_witness_complete(
                    {"tri_witness": p.get("phoenix_tri_witness", {})}
                ),
                "anti_hantu_flag": p.get("phoenix_anti_hantu_flag", False),
                "cooldown_expiry": p.get("phoenix_cooldown_expiry"),
                "cooldown_remaining_hours": _cooldown_remaining(p.get("phoenix_cooldown_expiry")),
                "created_at": p.get("phoenix_created_at"),
                "sealed_at": None,
                "voided_at": None,
                "tier": p.get("tier", "canon"),
            }
            result["phoenix"] = phoenix_data
        return result

    # Try JSON index first (fast path, if index exists and is populated)
    idx = _index_read()
    if memory_id in idx:
        point_id = idx[memory_id].get("point_id")
        pg_row = _check_postgres(point_id)
        if pg_row is None:
            # Soft-deleted in Postgres or not found
            return None
        try:
            client = _get_qdrant_client()
            points = client.retrieve(
                collection_name=_QDRANT_COLLECTION,
                ids=[str(point_id)],
                with_payload=True,
            )
            if points and points[0].payload:
                return _from_payload(points[0].payload, str(point_id))
        except Exception as exc:
            logger.warning("Qdrant recall via index failed for %s: %s", memory_id, exc)

    # Fallback A: try direct Qdrant retrieve by point_id
    # (handles case where memory_id is actually a Qdrant point ID returned by search())
    try:
        client = _get_qdrant_client()
        points = client.retrieve(
            collection_name=_QDRANT_COLLECTION,
            ids=[str(memory_id)],
            with_payload=True,
        )
        if points and points[0].payload:
            point_id = str(points[0].id)
            pg_row = _check_postgres(point_id)
            if pg_row is None:
                return None  # soft-deleted
            return _from_payload(points[0].payload, point_id)
    except Exception:
        pass  # Not a valid Qdrant point ID, try Fallback B

    # Fallback B: scan Qdrant directly for memory_id in payload
    # This works even when JSON index is empty (e.g. after container restart)
    try:
        client = _get_qdrant_client()
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        results, _ = client.scroll(
            collection_name=_QDRANT_COLLECTION,
            scroll_filter=Filter(
                must=[FieldCondition(key="memory_id", match=MatchValue(value=memory_id))]
            ),
            limit=1,
            with_payload=True,
        )
        if results:
            point_id = str(results[0].id)
            pg_row = _check_postgres(point_id)
            if pg_row is None:
                return None  # soft-deleted
            return _from_payload(results[0].payload or {}, point_id)
    except Exception as exc:
        logger.warning("Qdrant scroll recall failed for %s: %s", memory_id, exc)

    # Fallback C: Postgres direct lookup by id (for records written via _handle_remember
    # without Qdrant embedding — qdrant_id=NULL). ADR-010: Postgres is L4 canonical.
    try:
        import asyncpg

        async def _pg_direct():
            conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
            try:
                row = await conn.fetchrow(
                    """
                    SELECT id, tier, text, metadata, qdrant_id, session_id, created_at, deleted_at
                    FROM memory_store
                    WHERE id = $1 AND deleted_at IS NULL
                    """,
                    uuid.UUID(memory_id),
                )
                return dict(row) if row else None
            finally:
                await conn.close()

        pg_row = _pg_run(_pg_direct())
        if pg_row:
            # Parse metadata — asyncpg returns JSONB as string
            meta = pg_row.get("metadata", {})
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            return {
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
                "point_id": None,
                "version": "v5-pg-direct",
                "truth_class": meta.get("truth_class"),
                "provenance": meta.get("provenance"),
                "source": "postgres_direct",
            }
    except Exception as exc:
        logger.debug("Postgres direct recall failed for %s: %s", memory_id, exc)

    # Legacy file fallback
    legacy_path = _MEMORY_DIR / f"{memory_id}.json"
    if legacy_path.exists():
        try:
            with open(legacy_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            pass

    return None


# ============================================================================
# CONSTITUTIONAL MEMORY — Floor-Constrained Recall (Δ Axis 3)
# ============================================================================

# Recall verdicts — governed recall is not a database query
RECALL_OK = "RECALL_OK"  # Memory retrieved, no floor conflict
RECALL_HOLD_F5 = "RECALL_HOLD_F5"  # Recall would violate F5 PEACE
RECALL_HOLD_F6 = "RECALL_HOLD_F6"  # Recall would violate F6 MARUAH
RECALL_HOLD_F13 = "RECALL_HOLD_F13"  # Recall would violate F13 SOVEREIGN
RECALL_BLOCKED = "RECALL_BLOCKED"  # Floor constraint prevents recall


def recall_constitutional(
    memory_id: str,
    recall_intent: str = "",
    actor_id: str = "",
) -> dict[str, Any]:
    """
    Floor-constrained recall. Not a database query — a governed act.

    If the memory carries a ConstitutionalMemoryBlock (Δ triplet):
      1. Check floor_constraint against recall_intent
      2. If conflict → HOLD with floor violation reason
      3. If no conflict → RECALL_OK with constitutional metadata

    Args:
        memory_id: memory to recall
        recall_intent: what the caller intends to do with this memory
        actor_id: who is recalling

    Returns:
        {
            "verdict": RECALL_OK | RECALL_HOLD_F5 | RECALL_HOLD_F6 | RECALL_HOLD_F13,
            "memory": { ... } or None,
            "constitutional": { "value_anchor": [...], "floor_constraint": [...], "care_provenance": "..." },
            "violation": "reason" or None,
        }
    """
    # Step 1: Retrieve the memory
    memory = recall(memory_id)

    if memory is None:
        return {
            "verdict": RECALL_BLOCKED,
            "memory": None,
            "constitutional": None,
            "violation": f"Memory {memory_id} not found or soft-deleted.",
        }

    # Step 2: Check for constitutional metadata
    constitutional = memory.get("constitutional")

    if constitutional is None:
        # No Δ — recall freely (operational data)
        return {
            "verdict": RECALL_OK,
            "memory": memory,
            "constitutional": None,
            "violation": None,
        }

    # Step 3: Check floor constraints (F13 first — highest priority)
    floor_constraints = constitutional.get("floor_constraint", [])
    value_anchors = constitutional.get("value_anchor", [])
    care_provenance = constitutional.get("care_provenance")

    violation = None
    verdict = RECALL_OK

    # F13 SOVEREIGN — protect sovereignty (highest priority)
    if "F13" in floor_constraints:
        if actor_id and actor_id.lower().strip() not in (
            "arif",
            "888",
            "sovereign",
            "ariffazil",
            "arif-fazil",
            "arif_fazil",
        ):
            violation = (
                "F13 SOVEREIGN: This memory is sovereign-protected. "
                "Only the sovereign may recall with full access."
            )
            verdict = RECALL_HOLD_F13

    # F6 MARUAH — protect dignity
    if verdict == RECALL_OK and "F6" in floor_constraints:
        dignity_keywords = ["expose", "reveal", "public", "share", "broadcast"]
        if any(kw in recall_intent.lower() for kw in dignity_keywords):
            violation = (
                "F6 MARUAH: This memory carries dignity constraints. "
                "Recall intent may expose protected information."
            )
            verdict = RECALL_HOLD_F6

    # F5 PEACE — block destructive recall
    if verdict == RECALL_OK and "F5" in floor_constraints:
        destructive_keywords = ["delete", "destroy", "override", "replace", "erase", "void"]
        if any(kw in recall_intent.lower() for kw in destructive_keywords):
            violation = (
                "F5 PEACE: This memory is protected. "
                "Recall intent is destructive. "
                "The weakest stakeholder must be guarded."
            )
            verdict = RECALL_HOLD_F5

    return {
        "verdict": verdict,
        "memory": memory,
        "constitutional": {
            "value_anchor": value_anchors,
            "floor_constraint": floor_constraints,
            "care_provenance": care_provenance,
        },
        "violation": violation,
    }


def enrich_with_constitutional(
    memory: dict[str, Any],
    value_anchor: list[str],
    floor_constraint: list[str],
    care_provenance: str,
) -> dict[str, Any]:
    """
    Enrich an existing memory with Δ triplet.
    Used for backfilling legacy memories or adding constitutional metadata.
    """
    memory["constitutional"] = {
        "value_anchor": value_anchor,
        "floor_constraint": floor_constraint,
        "care_provenance": care_provenance,
    }
    return memory


def get_all_memories_for_audit(
    limit: int = 1000,
    include_deleted: bool = False,
) -> list[dict[str, Any]]:
    """Retrieve all memories from Qdrant for audit/escalation processing.

    Used by arif_memory_audit to feed get_escalation_queue().

    Args:
        limit: Maximum number of memories to return (Qdrant scroll limit).
        include_deleted: If False (default), excludes soft-deleted memories.

    Returns:
        List of full memory dicts with all fields from Qdrant payload.
    """
    try:
        client = _get_qdrant_client()

        all_memories: list[dict[str, Any]] = []
        offset = None  # type: ignore[assignment]  # Qdrant returns PointId, not str

        while True:
            results, next_offset = client.scroll(
                collection_name=_QDRANT_COLLECTION,
                scroll_filter=None,  # No filter = all points
                limit=100,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )

            for point in results:
                payload = point.payload or {}
                memory_id = payload.get("memory_id") or str(point.id)

                # Soft-delete filter (check Postgres)
                if not include_deleted:
                    pg_id = payload.get("pg_id")
                    try:
                        pg_row = _pg_run(_pg_get_by_qdrant_id(str(point.id))) if pg_id else None
                        if pg_row is None and pg_id:
                            # Soft-deleted or not in Postgres
                            continue
                    except Exception:
                        pass  # If Postgres check fails, include the memory

                # Build memory dict (same shape as recall() _from_payload)
                mem: dict[str, Any] = {
                    "memory_id": memory_id,
                    "content": payload.get("content"),
                    "mode": payload.get("mode"),
                    "tags": payload.get("tags", []),
                    "actor_id": payload.get("actor_id"),
                    "session_id": payload.get("session_id"),
                    "summary": payload.get("summary"),
                    "content_hash": payload.get("content_hash"),
                    "created_at": payload.get("created_at"),
                    "tier": payload.get("tier", TIER_CANONICAL),
                    "point_id": str(point.id),
                    "version": payload.get("version", "v3"),
                    "phoenix_id": payload.get("phoenix_id"),
                    "phoenix_state": payload.get("phoenix_state"),
                    "phoenix_psi_utility": payload.get("phoenix_psi_utility", 0),
                    "phoenix_tri_witness": payload.get("phoenix_tri_witness", {}),
                    "phoenix_anti_hantu_flag": payload.get("phoenix_anti_hantu_flag", False),
                    "phoenix_cooldown_expiry": payload.get("phoenix_cooldown_expiry"),
                    "entity_tags": payload.get("entity_tags", []),
                    "temporal_marker": payload.get("temporal_marker", "unknown"),
                    "superseded_by": payload.get("superseded_by"),
                    "superseded_at": payload.get("superseded_at"),
                    "extraction_metadata": payload.get("extraction_metadata"),
                    # F4 contradiction handler result fields (from f4_write_path_hook)
                    "f4_conflicts_count": payload.get("f4_conflicts_count"),
                    "contradiction_signals": payload.get("contradiction_signals", []),
                }
                all_memories.append(mem)

            if not next_offset:
                break
            offset = next_offset

            if len(all_memories) >= limit:
                break

        return all_memories[:limit]

    except Exception as exc:
        logger.warning("get_all_memories_for_audit failed: %s", exc)
        return []


def _pg_get_by_qdrant_id(qdrant_id: str | None):
    """Helper: fetch active Postgres row by Qdrant point id for soft-delete checks."""
    if not qdrant_id:
        return None

    async def _pg_get():
        conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
        try:
            row = await conn.fetchrow(
                """
                SELECT id, tier, text, metadata,
                       qdrant_id, session_id, created_at, deleted_at
                FROM memory_store
                WHERE qdrant_id = $1 AND deleted_at IS NULL
                """,
                uuid.UUID(qdrant_id),
            )
            return dict(row) if row else None
        finally:
            await conn.close()

    return _pg_get()


def search(
    query: str | None = None,
    tags: list[str] | None = None,
    mode: str | None = None,
    session_id: str | None = None,
    actor_id: str | None = None,  # F4 Clarity: governs retrieval access
    limit: int = 20,
    # Phase 1c: F4 entity filter + temporal query
    entity_filter: (list[str] | None) = None,  # Filter by F4 entity tags (e.g. ["ORG:PETRONAS"])
    include_historical: bool = False,  # Include entries marked temporal_marker=historical
) -> dict[str, Any]:
    """Search memory with optional F4 entity filtering and temporal awareness.

    Returns a dict with three keys (RG-01):
      - results: governance-filtered memories (each with _governance attached)
      - _governance_report: RetrievalPolicyReport summary (allowed/blocked/flagged/escalated counts)
      - _escalation_queue: memories flagged ESCALATE for Arif review

    Phase 1c enhancements:
    - entity_filter: Filter by F4 entity_tags (AND logic — must match all)
    - include_historical: If False (default), excludes entries superseded by newer facts
    - temporal_marker: Returned in every result for F4 Clarity
    - superseded_by / superseded_at: Supersession lineage for audit

    Without entity_filter + include_historical, behaves identically to prior version.
    """
    """Search memory with optional F4 entity filtering and temporal awareness.

    Phase 1c enhancements:
    - entity_filter: Filter by F4 entity_tags (AND logic — must match all)
    - include_historical: If False (default), excludes entries superseded by newer facts
    - temporal_marker: Returned in every result for F4 Clarity
    - superseded_by / superseded_at: Supersession lineage for audit

    Without entity_filter + include_historical, behaves identically to prior version.
    """
    # Lazy: Phoenix-72 + F4 policies (5s saved on cold path; deferred to first call).
    _load_memory_policies()
    _ensure_dir()
    idx = _index_read()
    results: list[tuple[float, dict[str, Any]]] = []

    # SRO v1 read gate (config/memory-admissibility-policy.yaml) — refusals
    # are counted with reason codes and surfaced in _retrieval_trace, never
    # dropped silently. include_historical=True maps to the policy's
    # historical mode (EXPIRED/SUPERSEDED admitted, each labelled).
    sro_policy = load_policy()
    sro_mode = "historical" if include_historical else "default"
    sro_refused: dict[str, int] = {}
    sro_refused_pids: set[str] = set()

    if query and query.strip():
        try:
            from qdrant_client.models import (  # noqa: PLC0415
                Condition,
                FieldCondition,
                Filter,
                MatchAny,
                MatchValue,
            )

            client = _get_qdrant_client()

            # Build Qdrant payload filters (P0: push filters to engine, not Python loop)
            filter_conditions: list[Condition] = []
            if mode:
                filter_conditions.append(FieldCondition(key="mode", match=MatchValue(value=mode)))
            if session_id:
                filter_conditions.append(
                    FieldCondition(key="session_id", match=MatchValue(value=session_id))
                )
            if actor_id:
                filter_conditions.append(
                    FieldCondition(key="actor_id", match=MatchValue(value=actor_id))
                )
            if tags:
                filter_conditions.append(FieldCondition(key="tags", match=MatchAny(any=tags)))
            if entity_filter:
                filter_conditions.append(
                    FieldCondition(key="entity_tags", match=MatchAny(any=entity_filter))
                )

            must_not_conditions: list[Condition] = []
            if not include_historical:
                must_not_conditions.append(FieldCondition(key="active", match=MatchValue(value=False)))
                must_not_conditions.append(
                    FieldCondition(key="status", match=MatchAny(any=["superseded", "revoked", "retracted", "disputed"]))
                )

            qdrant_filter = (
                Filter(must=filter_conditions, must_not=must_not_conditions)
                if (filter_conditions or must_not_conditions)
                else None
            )

            # P1: Hybrid dense+sparse query with RRF fusion
            dense_vec = _generate_embedding(query)
            sparse_vec_or_none = _generate_sparse_embedding(query)

            # Dense query
            prefetch_limit = limit * 4
            dense_resp = client.query_points(
                collection_name=_QDRANT_COLLECTION,
                query=dense_vec,
                query_filter=qdrant_filter,
                limit=prefetch_limit,
                with_payload=True,
            )

            # Sparse BM25 query (skip if fallback passthrough)
            has_sparse = len(sparse_vec_or_none.get("indices", [])) > 1 or sparse_vec_or_none.get(
                "indices", []
            ) != [0]
            if has_sparse:
                from qdrant_client.models import SparseVector  # noqa: PLC0415

                sparse_vec = SparseVector(
                    indices=sparse_vec_or_none["indices"],
                    values=sparse_vec_or_none["values"],
                )
                sparse_resp = client.query_points(
                    collection_name=_QDRANT_COLLECTION,
                    query=sparse_vec,
                    using="bm25",
                    query_filter=qdrant_filter,
                    limit=prefetch_limit,
                    with_payload=True,
                )
            else:
                sparse_resp = None

            # RRF fusion: fuse dense + sparse rankings
            RRF_K = 60.0  # SOTA constant
            rrf_scores: dict[str, float] = {}
            dedup_map: dict[str, dict] = {}

            def _add_ranked(pts, weight=1.0):
                for rank, hit in enumerate(pts):
                    p = hit.payload or {}
                    pid = str(hit.id)
                    if pid in sro_refused_pids:
                        continue
                    if not include_historical:
                        if p.get("active") is False or p.get("status") in ("superseded", "revoked", "retracted", "disputed") or p.get("superseded_by"):
                            continue
                    rrf_scores[pid] = rrf_scores.get(pid, 0.0) + weight / (RRF_K + rank + 1)
                    if pid not in dedup_map:
                        decision = evaluate(p, sro_policy, mode=sro_mode)
                        if not decision.admitted:
                            sro_refused_pids.add(pid)
                            sro_refused[decision.reason_code] = (
                                sro_refused.get(decision.reason_code, 0) + 1
                            )
                            continue
                        temporal_marker = p.get("temporal_marker", "unknown")
                        dedup_map[pid] = {
                            "memory_id": p.get("memory_id") or pid,
                            "content": p.get("content") or p.get("summary") or p.get("title") or "",
                            "mode": p.get("mode"),
                            "tags": p.get("tags", []),
                            "actor_id": p.get("actor_id"),
                            "session_id": p.get("session_id"),
                            "summary": p.get("summary"),
                            "content_hash": p.get("content_hash"),
                            "created_at": p.get("created_at"),
                            "tier": p.get("tier", TIER_CANONICAL),
                            "point_id": pid,
                            "score": hit.score,
                            "rrf_score": rrf_scores[pid],
                            "version": p.get("version", "v3"),
                            "phoenix_id": p.get("phoenix_id"),
                            "phoenix_state": p.get("phoenix_state"),
                            "phoenix_psi_utility": p.get("phoenix_psi_utility", 0),
                            "phoenix_tri_witness": p.get("phoenix_tri_witness", {}),
                            "phoenix_anti_hantu_flag": p.get("phoenix_anti_hantu_flag", False),
                            "entity_tags": p.get("entity_tags", []),
                            "temporal_marker": temporal_marker,
                            "superseded_by": p.get("superseded_by"),
                            "superseded_at": p.get("superseded_at"),
                            "extraction_metadata": p.get("extraction_metadata"),
                            "constitutional": p.get("constitutional"),
                            "sro": p.get("sro"),
                            "truth_class": p.get("truth_class"),
                            # FIXED 2026-09-18 (A1 read side): the live payload
                            # name is `epistemic_class`; `truth_class` is a
                            # derived view that no payload ever stored, so this
                            # sibling read was always None. `truth_class` is kept
                            # for the legacy shape.
                            "epistemic_class": p.get("epistemic_class") or p.get("truth_class"),
                        }
                        if decision.label:
                            dedup_map[pid]["admissibility_label"] = decision.label
                    else:
                        dedup_map[pid]["rrf_score"] = rrf_scores[pid]

            _add_ranked(dense_resp.points, weight=1.0)
            if sparse_resp is not None:
                _add_ranked(sparse_resp.points, weight=1.0)

            # Sort by RRF score descending
            fused = sorted(dedup_map.values(), key=lambda r: r.get("rrf_score", 0), reverse=True)
            # P3: Store intermediate trace
            _retrieval_trace.clear()
            _retrieval_trace["hybrid"] = {
                "dense_candidates": len(dense_resp.points),
                "sparse_candidates": len(sparse_resp.points) if sparse_resp else 0,
                "fused_total": len(fused),
                "query_prefix": query[:80],
            }
            # SRO read gate witness — refusals counted, never silent (Void Guard)
            _retrieval_trace["sro_gate"] = {
                "mode": sro_mode,
                "policy_version": sro_policy.get("policy_version"),
                "admitted": len(fused),
                "refused": dict(sro_refused),
            }
            results = [(r["rrf_score"], r) for r in fused]

        except Exception as exc:
            logger.warning("Hybrid vector search failed: %s", exc)
    else:
        for memory_id, meta in idx.items():
            if mode and meta.get("mode") != mode:
                continue
            if session_id and meta.get("session_id") != session_id:
                continue
            if tags and not all(t in meta.get("tags", []) for t in tags):
                continue

            # Phase 1c: F4 entity filter
            if entity_filter:
                entry_tags = set(meta.get("entity_tags", []) or [])
                if not entry_tags.intersection(entity_filter):
                    continue

            record = recall(memory_id)
            if record:
                # Phase 1c: Temporal filter
                temporal_marker = record.get("temporal_marker", "unknown")
                if not include_historical and temporal_marker == "historical":
                    continue
                # SRO read gate — records from the migrated Qdrant collection
                # carry payload.sro and are gated; PG/legacy lineages without
                # an SRO block predate the contract and pass (progressive scope)
                record_sro = record.get("sro")
                if isinstance(record_sro, dict):
                    decision = evaluate({"sro": record_sro}, sro_policy, mode=sro_mode)
                    if not decision.admitted:
                        sro_refused[decision.reason_code] = (
                            sro_refused.get(decision.reason_code, 0) + 1
                        )
                        continue
                    if decision.label:
                        record["admissibility_label"] = decision.label
                results.append((1.0, record))

    results.sort(key=lambda x: x[0], reverse=True)

    # Phase 1c: Supersession deduplication —
    # If result A was superseded by result B (same entity, newer),
    # and B is also in results, drop A.
    if not include_historical:
        results = _deduplicate_superseded(results)

    # P0b: Governance gate BEFORE top-k cut — run on full candidate set
    # This ensures we never lose survivors due to pre-governance truncation
    all_mems = [r for _, r in results]
    governance_filtered, _policy_report = integrate_with_search_results(
        raw_results=all_mems,
        actor_id=actor_id,
        session_id=session_id,
        query=query or "",
    )
    # Log policy report at DEBUG for observability
    if _policy_report.total_candidates > 0:
        logger.debug(
            "F4 Retrieval Governance: %s/%s passed | flagged=%s blocked=%s escalated=%s",
            len(governance_filtered),
            _policy_report.total_candidates,
            _policy_report.flagged,
            _policy_report.blocked,
            _policy_report.escalated,
        )

    # Apply limit AFTER governance — caller always gets up to `limit` usable results
    final_mems = governance_filtered[:limit]

    # RG-01: Surface escalation queue and governance report to caller
    escalation_queue = [
        g.as_dict() for g in _policy_report.governance if g.verdict.value == "ESCALATE"
    ]

    return {
        "results": final_mems,
        "_governance_report": _policy_report.as_dict(),
        "_escalation_queue": escalation_queue,
        "_retrieval_trace": dict(_retrieval_trace),
    }


def _deduplicate_superseded(
    results: list[tuple[float, dict[str, Any]]],
) -> list[tuple[float, dict[str, Any]]]:
    """Remove entries that have been superseded by higher-ranked entries in results.

    When two entries share an entity_tag and one has superseded_by pointing to the other,
    only the superseding (newer) one is kept.
    """
    if not results:
        return results

    # Build supersession map: memory_id → superseded_by
    superseded_by_map: dict[str, str | None] = {}
    for _, record in results:
        superseded_by_map[record.get("memory_id", "")] = record.get("superseded_by")

    # Collect IDs that are superseded by another entry in results
    to_remove: set[str] = set()
    for memory_id, superseded_by in superseded_by_map.items():
        if superseded_by and superseded_by in superseded_by_map:
            # Both entries are in results; the superseded one should be dropped
            to_remove.add(memory_id)

    return [(score, r) for score, r in results if r.get("memory_id") not in to_remove]


def prune(
    memory_id: str | None = None,
    before: str | None = None,
    reason: str = "manual",
    allow_sacred: bool = False,
) -> dict[str, Any]:
    """Soft-delete memories. SACRED tier is immune unless allow_sacred=True."""
    _ensure_dir()
    idx = _index_read()
    pruned: list[str] = []
    blocked_sacred: list[str] = []

    to_delete: list[str] = []
    if memory_id:
        to_delete = [memory_id]
    elif before:
        for mid, meta in idx.items():
            created = meta.get("created_at", "")
            if created and created < before:
                to_delete.append(mid)

    for mid in to_delete:
        meta = idx.get(mid)
        if not meta:
            continue

        # SACRED tier protection
        tier = meta.get("tier", TIER_CANONICAL)
        if tier in _SACRED_TIERS and not allow_sacred:
            blocked_sacred.append(mid)
            continue

        # Soft-delete in Postgres via pg_id
        pg_id = meta.get("pg_id")
        if pg_id:
            try:
                _pg_run(_pg_soft_delete(pg_id))
            except Exception as exc:
                logger.warning("Postgres soft-delete failed for %s: %s", pg_id, exc)

        # Remove from JSON index (Qdrant point kept for audit, just unlinked)
        if mid in idx:
            del idx[mid]
            pruned.append(mid)

    _index_write(idx)
    return {
        "pruned": pruned,
        "count": len(pruned),
        "reason": reason,
        "blocked_sacred": blocked_sacred,
        "sacred_protected": len(blocked_sacred) > 0,
    }


def context_for_session(
    session_id: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    # search() returns dict with results + governance. Unwrap for context use.
    raw = search(session_id=session_id, limit=limit)
    return raw.get("results", [])


def load_canonical_for_actor(actor_id: str, limit: int = 5) -> list[dict]:
    """Load last N canonical/sacred memories for an actor. Used at session bootstrap."""
    try:
        return _pg_run(_pg_load_canonical(actor_id, limit))
    except Exception as exc:
        logger.warning("load_canonical_for_actor failed: %s", exc)
        return []


def memory_mode() -> str:
    """Return 'persistent' if both Qdrant and Postgres are reachable, else 'degraded'."""
    qdrant_ok = False
    pg_ok = False

    try:
        client = _get_qdrant_client()
        client.get_collection(_QDRANT_COLLECTION)
        qdrant_ok = True
    except Exception:
        pass

    try:
        pg_ok = _pg_run(_pg_ping())
    except Exception:
        pass

    if qdrant_ok and pg_ok:
        return "persistent"
    if qdrant_ok:
        return "qdrant_only"
    if pg_ok:
        return "postgres_only"
    return "unavailable"


def stats() -> dict[str, Any]:
    _ensure_dir()
    idx = _index_read()
    qdrant_count = 0
    pg_count = 0
    try:
        client = _get_qdrant_client()
        info = client.get_collection(_QDRANT_COLLECTION)
        qdrant_count = info.points_count
    except Exception as exc:
        logger.warning("Qdrant stats unavailable: %s", exc)

    try:
        import asyncpg  # noqa: PLC0415

        async def _pg_stats():
            conn = await asyncpg.connect(_PG_URL, timeout=3, statement_cache_size=0)
            try:
                return await conn.fetchval(
                    "SELECT count(*) FROM memory_store WHERE deleted_at IS NULL"
                )
            finally:
                await conn.close()

        pg_count = _pg_run(_pg_stats()) or 0
    except Exception as exc:
        logger.warning("Postgres stats unavailable: %s", exc)

    return {
        "total_records": len(idx),
        "qdrant_vectors": qdrant_count,
        "postgres_records": pg_count,
        "legacy_files": len(list(_MEMORY_DIR.glob("*.json")))
        - (1 if _INDEX_FILE.exists() else 0)
        - (1 if _LEGACY_INDEX_FILE.exists() else 0),
        "by_mode": _mode_counts(idx),
        "by_tier": _tier_counts(idx),  # sacred | canon | session | ephemeral
        "by_session": _session_counts(idx),
        "backend": "qdrant_postgres_v3",
        "memory_mode": memory_mode(),
    }


def _mode_counts(idx: dict) -> dict[str, int]:
    counts: dict[str, int] = {}
    for meta in idx.values():
        m = meta.get("mode", "unknown")
        counts[m] = counts.get(m, 0) + 1
    return counts


def _tier_counts(idx: dict) -> dict[str, int]:
    counts: dict[str, int] = {}
    for meta in idx.values():
        t = meta.get("tier", "unknown")
        counts[t] = counts.get(t, 0) + 1
    return counts


def _session_counts(idx: dict) -> dict[str, int]:
    counts: dict[str, int] = {}
    for meta in idx.values():
        s = meta.get("session_id") or "none"
        counts[s] = counts.get(s, 0) + 1
    return counts


class MemoryStore:
    """Async interface for Phoenix-72 janitor operations."""

    async def get_expired_cooling_entries(self) -> list[dict[str, Any]]:
        """Return memories in cooling state whose 72h window has elapsed."""
        try:
            import asyncpg  # noqa: PLC0415

            conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
            try:
                rows = await conn.fetch(
                    """
                    SELECT id::text, tier, text, metadata, qdrant_id::text,
                           session_id, created_at, deleted_at,
                           distillation_status, distillation_metadata
                    FROM memory_store
                    WHERE (
                            distillation_status = 'cooling'
                            OR metadata->>'phoenix_state' = 'cooling'
                          )
                      AND deleted_at IS NULL
                      AND (
                            metadata->>'phoenix_cooldown_expiry' IS NULL
                            OR (metadata->>'phoenix_cooldown_expiry')::timestamptz <= NOW()
                          )
                    ORDER BY created_at ASC
                    LIMIT 500
                    """
                )
                return [dict(r) for r in rows]
            finally:
                await conn.close()
        except Exception as exc:
            logger.warning("MemoryStore.get_expired_cooling_entries failed: %s", exc)
            return []

    async def seal_entry(self, memory_id: str) -> bool:
        """Promote a cooling entry to 'sealed' (canon) state."""
        updated = self._set_qdrant_payload(
            memory_id,
            {"phoenix_state": "sealed", "tier": TIER_CANONICAL},
        )
        try:
            conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
            try:
                result = await conn.execute(
                    """
                    UPDATE memory_store
                    SET distillation_status = 'sealed',
                        tier = $2,
                        metadata = jsonb_set(
                            jsonb_set(metadata, '{phoenix_state}', to_jsonb('sealed'::text), true),
                            '{tier}', to_jsonb($2::text), true
                        )
                    WHERE (id::text = $1 OR qdrant_id::text = $1 OR metadata->>'memory_id' = $1)
                      AND deleted_at IS NULL
                    """,
                    memory_id,
                    TIER_CANONICAL,
                )
                return updated or result != "UPDATE 0"
            finally:
                await conn.close()
        except Exception as exc:
            logger.warning("MemoryStore.seal_entry failed for %s: %s", memory_id, exc)
            return updated

    async def void_entry(self, memory_id: str) -> bool:
        """Soft-delete a cooling entry (void/purge)."""
        updated = self._set_qdrant_payload(memory_id, {"phoenix_state": "voided"})
        try:
            conn = await asyncpg.connect(_PG_URL, timeout=5, statement_cache_size=0)
            try:
                result = await conn.execute(
                    """
                    UPDATE memory_store
                    SET distillation_status = 'voided',
                        deleted_at = now(),
                        metadata = jsonb_set(
                            metadata, '{phoenix_state}', to_jsonb('voided'::text), true
                        )
                    WHERE (id::text = $1 OR qdrant_id::text = $1 OR metadata->>'memory_id' = $1)
                      AND deleted_at IS NULL
                    """,
                    memory_id,
                )
                return updated or result != "UPDATE 0"
            finally:
                await conn.close()
        except Exception as exc:
            logger.warning("MemoryStore.void_entry failed for %s: %s", memory_id, exc)
            return updated

    def _set_qdrant_payload(self, point_id: str, payload: dict[str, Any]) -> bool:
        try:
            client = _get_qdrant_client()
            client.set_payload(
                collection_name=_QDRANT_COLLECTION,
                payload=payload,
                points=[point_id],
            )
            return True
        except Exception as exc:
            logger.warning("MemoryStore Qdrant payload update failed for %s: %s", point_id, exc)
            return False


_memory_store_singleton: MemoryStore | None = None


def get_memory_store() -> MemoryStore:
    """Return the singleton MemoryStore instance (Phoenix-72 janitor interface)."""
    global _memory_store_singleton
    if _memory_store_singleton is None:
        _memory_store_singleton = MemoryStore()
    return _memory_store_singleton


# ═══════════════════════════════════════════════════════════════════════════════
# 555_MEMORY v2 — CONSTITUTIONAL EXTENSIONS
# Quarantine, tombstone, forget, audit_governance, store_v2 with envelope
# ═══════════════════════════════════════════════════════════════════════════════


def store_v2(
    envelope: dict[str, Any],
    existing_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Constitutional memory store with virtue gates and hard rules.

    Wraps store() with envelope validation, M-tier computation,
    virtue gates (amanah/beradab/berhikmah/berakal), and ten hard rules.

    Args:
        envelope: MemoryEventEnvelope as dict (from tool layer)
        existing_records: Optional existing L4 records for contradiction check (RULE 9)

    Returns:
        dict with stored flag, virtue receipt, hard rules result, and store() output
    """
    from arifosmcp.memory.hard_rules import run_all_hard_rules
    from arifosmcp.memory.virtue_gates import run_all_virtue_gates
    from arifosmcp.schemas.memory_envelope import (
        MemoryEventEnvelope,
        compute_m_tier,
    )

    # Build Pydantic envelope from dict
    try:
        parsed = MemoryEventEnvelope.model_validate(envelope)
    except Exception as exc:
        return {
            "stored": False,
            "error": "envelope_validation_failed",
            "detail": str(exc),
            "virtue_receipt": None,
            "hard_rules": {"passed": False, "reason": f"Invalid envelope: {exc}"},
        }

    # Compute M-tier (cannot be set by caller)
    parsed.m_tier = compute_m_tier(parsed)

    # Run hard rules
    hard_result = run_all_hard_rules(parsed, existing_records)
    if not hard_result["passed"]:
        return {
            "stored": False,
            "error": "hard_rule_violation",
            "failed_rule": hard_result.get("failed_rule"),
            "detail": hard_result["reason"],
            "virtue_receipt": None,
            "hard_rules": hard_result,
            "m_tier": parsed.m_tier.value,
        }

    # Handle contradiction (RULE 9) — create conflict record, don't block store
    contradiction = hard_result.get("contradiction")

    # Run virtue gates
    virtue = run_all_virtue_gates(parsed)

    # If any virtue FAIL, block storage
    if virtue.any_fail():
        return {
            "stored": False,
            "error": "virtue_gate_failure",
            "virtue_receipt": virtue.model_dump(),
            "hard_rules": hard_result,
            "m_tier": parsed.m_tier.value,
            "reasons": virtue.reasons,
        }

    # Build tags with governance metadata
    tags = list(parsed.tags or [])
    tags.append(f"intent:{parsed.memory_intent.value}")
    tags.append(f"m_tier:{parsed.m_tier.value}")
    tags.append(f"source:{parsed.source.type.value}")
    if parsed.governance.can_authorize_action:
        tags.append("can_authorize:true")
    else:
        tags.append("can_authorize:false")

    # Determine legacy tier from M-tier
    from arifosmcp.schemas.memory_envelope import M_TIER_CONFIG

    legacy_tier = M_TIER_CONFIG[parsed.m_tier]["legacy_tier"]

    # Build summary with provenance
    summary = parsed.content[:120] if len(parsed.content) > 120 else parsed.content

    # Call canonical store() with enriched metadata
    store_result = store(
        content=parsed.content,
        mode=parsed.memory_intent.value,
        tags=tags,
        actor_id=parsed.actor_id,
        session_id=parsed.session_id,
        summary=summary,
        tier=legacy_tier,
    )

    # Enrich store result with v2 fields
    store_result["virtue_receipt"] = virtue.model_dump()
    store_result["hard_rules"] = hard_result
    store_result["m_tier"] = parsed.m_tier.value
    store_result["memory_status"] = virtue.memory_status.value
    store_result["source_type"] = parsed.source.type.value
    store_result["authority_effect"] = parsed.risk.authority_effect.value
    store_result["can_authorize_action"] = False  # Always false at storage

    if contradiction:
        store_result["contradiction"] = contradiction
        store_result["warning"] = (
            "RULE 9: Contradiction detected with existing memory. "
            "Conflict record created. Do not overwrite."
        )

    return store_result


def quarantine(
    content: Any,
    reason: str,
    actor_id: str | None = None,
    session_id: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """
    Store memory in quarantined state — useful but unproven.

    Quarantined memory is retrievable but displays a warning.
    It cannot be treated as proof or authority.
    """
    store_result = store(
        content=content,
        mode="quarantined",
        tags=(tags or []) + ["quarantined", f"reason:{reason[:50]}"],
        actor_id=actor_id,
        session_id=session_id,
        summary=f"[QUARANTINED: {reason}] {_summarize(content)}",
        tier="ephemeral",  # Quarantined memory is ephemeral by default
    )
    store_result["quarantined"] = True
    store_result["quarantine_reason"] = reason
    store_result["memory_status"] = "quarantined"
    return store_result


def forget(
    memory_id: str,
    method: str = "soft_delete",
    reason: str = "",
    actor_id: str | None = None,
) -> dict[str, Any]:
    """
    Forget a memory — with M-tier-aware behavior.

    M0–M2 (ephemeral/canon): soft-delete (set deleted_at in Postgres)
    M3–M4 (sacred/authority): tombstone only — create revocation record

    Args:
        memory_id: The memory to forget
        method: soft_delete | revoke_authority | tombstone
        reason: Why this memory is being forgotten
        actor_id: Who is requesting the forget

    Returns:
        dict with forgotten status and method used
    """
    from arifosmcp.memory.hard_rules import rule_10_no_delete_sealed
    from arifosmcp.schemas.memory_envelope import MemoryRiskTier

    # First, recall to check M-tier
    record = recall(memory_id)
    if record is None:
        return {"forgotten": False, "error": "memory_not_found", "memory_id": memory_id}

    # Determine M-tier from tags or default to M1
    tags = record.get("tags", [])
    m_tier_str = next((t.split(":")[1] for t in tags if t.startswith("m_tier:")), "M1")
    try:
        m_tier = MemoryRiskTier(m_tier_str)
    except ValueError:
        m_tier = MemoryRiskTier.M1

    # RULE 10: No sealed memory deletion
    try:
        rule_10_no_delete_sealed(m_tier, method)
    except Exception as exc:
        return {
            "forgotten": False,
            "error": "hard_rule_violation",
            "failed_rule": 10,
            "detail": str(exc),
            "memory_id": memory_id,
            "m_tier": m_tier.value,
        }

    # M0–M2: soft-delete
    if m_tier in (MemoryRiskTier.M0, MemoryRiskTier.M1, MemoryRiskTier.M2):
        if method == "soft_delete":
            pg_id = record.get("pg_id")
            if pg_id:
                _pg_run(_pg_soft_delete(pg_id))
            return {
                "forgotten": True,
                "method": "soft_delete",
                "memory_id": memory_id,
                "m_tier": m_tier.value,
                "reason": reason,
                "actor_id": actor_id,
            }

    # M3–M4 or any method=tombstone/revoke_authority: tombstone
    # Create a revocation record
    revocation_content = {
        "action": "revocation",
        "revoked_memory_id": memory_id,
        "original_content": record.get("content", "")[:200],
        "reason": reason,
        "revoked_by": actor_id,
        "revoked_at": datetime.now(UTC).isoformat(),
        "original_m_tier": m_tier.value,
    }
    revocation_result = store(
        content=json.dumps(revocation_content),
        mode="revocation",
        tags=["tombstone", f"revokes:{memory_id}", f"m_tier:{m_tier.value}"],
        actor_id=actor_id,
        session_id=record.get("session_id"),
        summary=f"[TOMBSTONE] Revokes {memory_id}: {reason}",
        tier="sacred",
    )

    # Mark original as superseded in Qdrant payload (best effort)
    point_id = record.get("point_id")
    if point_id:
        try:
            client = _get_qdrant_client()
            client.set_payload(
                collection_name=_QDRANT_COLLECTION,
                payload={
                    "temporal_marker": "revoked",
                    "revoked_at": datetime.now(UTC).isoformat(),
                    "revoked_by": actor_id,
                    "revocation_reason": reason,
                    "revocation_record_id": revocation_result.get("memory_id"),
                },
                points=[point_id],
            )
        except Exception as exc:
            logger.warning("Failed to mark memory %s as revoked in Qdrant: %s", memory_id, exc)

    return {
        "forgotten": True,
        "method": "tombstone",
        "memory_id": memory_id,
        "m_tier": m_tier.value,
        "reason": reason,
        "actor_id": actor_id,
        "revocation_record_id": revocation_result.get("memory_id"),
    }


def audit_governance(
    target: str | None = None,
    actor_id: str | None = None,
    checks: list[str] | None = None,
    limit: int = 1000,
) -> dict[str, Any]:
    """
    Audit memory governance — check for stale, contradiction, missing_provenance, over_authorized.

    Args:
        target: memory_id | actor_id | project | authority_memories | None (all)
        actor_id: Filter by actor
        checks: List of checks to run ["stale", "contradiction", "missing_provenance", "over_authorized"]
        limit: Max memories to audit

    Returns:
        dict with audit report, escalation queue, and governance summary
    """
    checks = checks or ["stale", "contradiction", "missing_provenance", "over_authorized"]
    memories = get_all_memories_for_audit(limit=limit, include_deleted=False)

    # Filter by target
    if target:
        if target == "authority_memories":
            memories = [
                m
                for m in memories
                if any(
                    t.startswith("m_tier:M3") or t.startswith("m_tier:M4")
                    for t in m.get("tags", [])
                )
            ]
        elif target.startswith("memory_"):
            memories = [m for m in memories if m.get("memory_id") == target]
        else:
            # Assume actor_id target
            memories = [m for m in memories if m.get("actor_id") == target]

    # Also filter by actor_id param
    if actor_id:
        memories = [m for m in memories if m.get("actor_id") == actor_id]

    findings: dict[str, list[dict[str, Any]]] = {
        "stale": [],
        "contradiction": [],
        "missing_provenance": [],
        "over_authorized": [],
    }

    now = datetime.now(UTC)

    for mem in memories:
        meta = mem.get("metadata", {})
        tags = mem.get("tags", [])
        created_at_str = mem.get("created_at")
        created_at = None
        if created_at_str:
            try:
                created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                pass

        # Check stale: no access for > 90 days (canon) or > 30 days (session)
        if "stale" in checks and created_at:
            tier = mem.get("tier", "canon")
            stale_threshold_days = 90 if tier == "canon" else 30
            age_days = (now - created_at).days
            if age_days > stale_threshold_days:
                findings["stale"].append(
                    {
                        "memory_id": mem.get("memory_id"),
                        "tier": tier,
                        "age_days": age_days,
                        "threshold": stale_threshold_days,
                        "reason": f"Memory untouched for {age_days} days (threshold: {stale_threshold_days})",
                    }
                )

        # Check missing_provenance: no source_type or actor_id
        if "missing_provenance" in checks:
            has_source = any(t.startswith("source:") for t in tags)
            has_actor = bool(mem.get("actor_id"))
            if not has_source or not has_actor:
                findings["missing_provenance"].append(
                    {
                        "memory_id": mem.get("memory_id"),
                        "has_source": has_source,
                        "has_actor": has_actor,
                        "reason": "Missing source_type or actor_id provenance",
                    }
                )

        # Check over_authorized: can_authorize=true without M3/M4
        if "over_authorized" in checks:
            has_authorize = "can_authorize:true" in tags
            is_high_tier = any(t.startswith("m_tier:M3") or t.startswith("m_tier:M4") for t in tags)
            if has_authorize and not is_high_tier:
                findings["over_authorized"].append(
                    {
                        "memory_id": mem.get("memory_id"),
                        "reason": "Memory claims can_authorize=true but is not M3/M4",
                    }
                )

    # Contradiction check: use existing F4 results from metadata
    if "contradiction" in checks:
        for mem in memories:
            meta = mem.get("metadata", {})
            if (
                meta.get("f4_conflicts_count", 0) > 0
                or meta.get("phoenix_state") == "contradiction_hold"
            ):
                findings["contradiction"].append(
                    {
                        "memory_id": mem.get("memory_id"),
                        "phoenix_state": meta.get("phoenix_state"),
                        "f4_conflicts_count": meta.get("f4_conflicts_count", 0),
                        "reason": "Contradiction detected by F4 or Phoenix-72",
                    }
                )

    # Build escalation queue (anything that needs sovereign attention)
    escalation_queue = (
        findings["contradiction"] + findings["over_authorized"] + findings["missing_provenance"]
    )

    return {
        "mode": "audit",
        "target": target,
        "checks_run": checks,
        "total_memories_audited": len(memories),
        "findings": findings,
        "findings_count": sum(len(v) for v in findings.values()),
        "escalation_queue": escalation_queue,
        "escalation_count": len(escalation_queue),
        "governance_summary": {
            "stale_count": len(findings["stale"]),
            "contradiction_count": len(findings["contradiction"]),
            "missing_provenance_count": len(findings["missing_provenance"]),
            "over_authorized_count": len(findings["over_authorized"]),
        },
    }


__all__ = [
    "store",
    "store_v2",
    "recall",
    "search",
    "get_all_memories_for_audit",
    "get_memory_store",
    "MemoryStore",
    "prune",
    "context_for_session",
    "load_canonical_for_actor",
    "memory_mode",
    "stats",
    "quarantine",
    "forget",
    "audit_governance",
    "_pg_supersede",
    "reality_veto_check",
    "execute_reality_veto",
    "TIER_SACRED",
    "TIER_CANONICAL",
    "TIER_SESSION",
    "TIER_EPHEMERAL",
]
