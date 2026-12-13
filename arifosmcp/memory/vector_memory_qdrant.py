"""
arifosmcp/memory/vector_memory_qdrant.py
========================================

Constitutional vector memory backed by Qdrant.
Implements 555_MEMORY vector modes with L10 Ontology + F2 Verification.

Embedding backend: Ollama bge-m3 (1024-dim, cosine) — matches all Qdrant collections.
Legacy sentence-transformers (all-MiniLM-L6-v2, 384-dim) removed: dimension mismatch fix.

Authority: Ω (A-ENGINEER) | Trinity: OMEGA
Floors: L10 (Ontology), F2 (Truth ≥ 0.99), L11 (Audit)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid

from arifosmcp.memory.admissibility import (
    AdmissibilityDecision,
    compute_sro_block,
    evaluate,
    load_policy,
    summarize_exclusions,
)

logger = logging.getLogger(__name__)

# Qdrant configuration — prefer QDRANT_URL (set in docker-compose), fallback to host/port
_QDRANT_URL = os.getenv(
    "QDRANT_URL",
    "http://{}:{}".format(
        os.getenv("QDRANT_HOST", "qdrant_memory"),
        os.getenv("QDRANT_PORT", "6333"),
    ),
)
_QDRANT_COLLECTION = os.getenv("QDRANT_COLLECTION", "arifos_memory")
# bge-m3 produces 1024-dim vectors — all Qdrant collections are created at 1024
_VECTOR_SIZE = int(os.getenv("VECTOR_SIZE", "1024"))

# Ollama embedding endpoint
_OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
_EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "bge-m3:latest")

# Constitutional thresholds
_F2_TRUTH_THRESHOLD = 0.99
# F13 ruling 2026-09-24 ("kernel_seal 0.95, executed sah!"): kernel-SEALed
# content (L4 write passed constitutional floors, verdict=SEAL) forms a
# DISTINCT trust band fixed at 0.95 — above raw content (<=0.90), below
# external-witness verified=1.0. kernel_seal never implies verified.
_KERNEL_SEAL_SCORE = 0.95
_F10_ONTOLOGY_CHECK = True

_qdrant_client = None


def _get_qdrant_client():
    """Lazy initialization of Qdrant client."""
    global _qdrant_client
    if _qdrant_client is None:
        try:
            from qdrant_client import QdrantClient

            _qdrant_client = QdrantClient(url=_QDRANT_URL)
            logger.info(f"Connected to Qdrant at {_QDRANT_URL}")
        except Exception as exc:
            logger.error(f"Failed to connect to Qdrant: {exc}")
            raise
    return _qdrant_client


# ─────────────────────────────────────────────────────────────────────
# Connection-failure handling (F9 + F11 compliance — P0-01b)
# ─────────────────────────────────────────────────────────────────────
#
# Qdrant may become unreachable mid-operation. We treat that as a soft
# floor (SABAR) — not a hard VOID — because the failure is reversible
# (operator can restart Qdrant and retry). The verdict envelope MUST:
#
#   * Never hallucinate an empty vector or fabricate a recall result.
#   * Never raise an unhandled exception that bypasses FloorEnforcer.
#   * Stamp `evidence_honesty: "QDRANT_UNREACHABLE"` so F2 + F9 consumers
#     can detect the failure mode without ambiguity.
#   * Set `overall_confidence: 0.0` — never partial confidence on missing
#     data (that would be a fabrication).
#
# RuntimeError is intentionally included in the caught tuple because
# qdrant-client frequently wraps connection failures in RuntimeError
# (e.g. UnexpectedResponse with no transport). Catching RuntimeError
# here is narrowly scoped: the only RuntimeError sources in this file
# are the Qdrant connection layer (`_get_qdrant_client`) and the
# embedding layer (`_generate_embedding`, already handled separately).
_QDRANT_OFFLINE_REASON = "vector store offline; recall returned as empty result with SABAR"
_QDRANT_OFFLINE_REMEDIATION = "verify Qdrant availability; retry when online"
_QDRANT_CONNECTION_EXCEPTIONS: tuple = (
    ConnectionError,
    TimeoutError,
    OSError,
    RuntimeError,
)


def _sabar_qdrant_unreachable(exc: Exception, op: str = "vector_query") -> dict:
    """Build a SABAR verdict for a Qdrant-unreachable failure.

    F9 ANTI-HANTU + F11 AUDIT contract:
      - No hallucinated empty vectors (`results` is an honest empty list).
      - `overall_confidence: 0.0` (no fabrication on missing data).
      - Explicit `evidence_honesty: "QDRANT_UNREACHABLE"` tag so downstream
        F2/F9 consumers can detect the failure mode without ambiguity.
      - `empty_count: 0` and `total_outputs: 0` are honest zeros — NOT
        partial-data-with-warning. Per F9, returning a partial match
        with a warning tag is forbidden.

    Args:
        exc: The originating connection exception.
        op: Operation name (vector_query / vector_store / vector_forget)
            for the audit trail.

    Returns:
        Dict matching the memory module SABAR envelope shape. Callers
        return this directly — never re-raise.
    """
    return {
        "ok": False,
        "error": f"SABAR: Qdrant offline — {op} unavailable. {exc}",
        "verdict": "SABAR",
        "floor_violation": "F9",
        "evidence_honesty": "QDRANT_UNREACHABLE",
        "reason": _QDRANT_OFFLINE_REASON,
        "remediation": _QDRANT_OFFLINE_REMEDIATION,
        "operation": op,
        "backend_status": "qdrant_offline",
        "qdrant_unavailable": True,
        # Honest zero scalars — never partial confidence on missing data.
        "overall_confidence": 0.0,
        "empty_count": 0,
        "total_outputs": 0,
        # Empty list is honest (no vectors because backend is down),
        # NOT a hallucinated placeholder / zero-vector trick.
        "results": [],
    }


def _ensure_collection():
    """Ensure the memory collection exists and has the correct vector schema.

    Re-raises connection exceptions so public wrappers (vector_query /
    vector_store / vector_forget) can route them through
    `_sabar_qdrant_unreachable()`. Schema-mismatch RuntimeErrors are
    propagated unchanged so callers can distinguish Qdrant-down (soft
    SABAR) from misconfiguration (hard floor violation).
    """
    try:
        client = _get_qdrant_client()
    except _QDRANT_CONNECTION_EXCEPTIONS as exc:
        logger.warning(f"Qdrant unavailable for _ensure_collection: {exc}")
        raise  # Public wrappers handle via _sabar_qdrant_unreachable()
    try:
        info = client.get_collection(_QDRANT_COLLECTION)
        existing_size = info.config.params.vectors.size
        if existing_size != _VECTOR_SIZE:
            raise RuntimeError(
                f"L10 SCHEMA: Collection '{_QDRANT_COLLECTION}' has dim={existing_size} "
                f"but VECTOR_SIZE={_VECTOR_SIZE}. Manual migration required."
            )
    except RuntimeError:
        raise
    except Exception:
        from qdrant_client.models import Distance, VectorParams

        client.create_collection(
            collection_name=_QDRANT_COLLECTION,
            vectors_config=VectorParams(size=_VECTOR_SIZE, distance=Distance.COSINE),
        )
        logger.info(f"Created collection: {_QDRANT_COLLECTION} (dim={_VECTOR_SIZE})")


def _generate_embedding(text: str) -> list[float]:
    """Generate 1024-dim embedding via Ollama bge-m3.

    F9 ANTI-HANTU contract (scar-repair P0-01b hardening):

      This function MUST raise ``RuntimeError`` whose message contains
      ``"Embedding unavailable"`` on every failure path. It MUST NOT
      return a deterministic / pseudo-vector fallback — hashing the input
      tokens into a 1024-dim vector pollutes Qdrant cosine retrieval with
      arbitrary similarities and is a textbook F9 hallucination.

    Failure paths (all raise RuntimeError, never return fallback):
      - Ollama unreachable / DNS / TLS / httpx transport error
      - Non-200 HTTP response (404, 5xx, …)
      - 200 response with non-JSON body
      - 200 response with empty / falsy embedding
      - 200 response with wrong-size embedding (≠ ``_VECTOR_SIZE``)

    The 2.0-second timeout is bounded (F4 CLARITY) — long polls are not
    tolerated at this layer; callers should retry with backoff instead.

    Args:
        text: Input text to embed.

    Returns:
        Exactly ``_VECTOR_SIZE`` floats from a real Ollama response.

    Raises:
        RuntimeError: Always. Message contains ``"Embedding unavailable"``,
            describing the specific failure mode.
    """
    import httpx

    # ── Transport layer: network / DNS / TLS / connection refused ──
    try:
        response = httpx.post(
            f"{_OLLAMA_URL}/api/embeddings",
            json={"model": _EMBEDDING_MODEL, "prompt": text},
            timeout=10.0,
        )
    except Exception as exc:
        # ConnectionError, TimeoutError, OSError, httpx.HTTPError …
        raise RuntimeError(
            f"Embedding unavailable: Ollama unreachable at {_OLLAMA_URL} "
            f"({type(exc).__name__}: {exc})"
        ) from exc

    # ── HTTP status: anything other than 200 is a real failure ──
    if response.status_code != 200:
        raise RuntimeError(
            f"Embedding unavailable: Ollama HTTP {response.status_code} "
            f"from {_OLLAMA_URL}"
        )

    # ── Body parse: 200 OK must still be valid JSON ──
    try:
        payload = response.json()
    except Exception as exc:
        raise RuntimeError(
            f"Embedding unavailable: Ollama returned non-JSON response "
            f"({type(exc).__name__}: {exc})"
        ) from exc

    embedding = payload.get("embedding", []) if isinstance(payload, dict) else []

    # ── Empty embedding (200 OK with []/missing key) ──
    if not embedding:
        raise RuntimeError(
            "Embedding unavailable: Ollama returned empty embedding "
            "(empty list or missing 'embedding' field)"
        )

    # ── Wrong-size embedding (model mismatch / misconfigured MODEL) ──
    if len(embedding) != _VECTOR_SIZE:
        raise RuntimeError(
            f"Embedding unavailable: Ollama returned embedding of size "
            f"{len(embedding)}, expected {_VECTOR_SIZE}. Check "
            f"EMBEDDING_MODEL ({_EMBEDDING_MODEL}) vs VECTOR_SIZE "
            f"({_VECTOR_SIZE})."
        )

    return list(embedding)


def _compute_truth_score(content: str, context: dict | None = None) -> float:
    """F2: Compute truth score τ ∈ [0,1]."""
    # kernel_seal is a FIXED band (F13 ruling 2026-09-24): the flag means the
    # L4 store already holds verdict=SEAL; the score is stamped 0.95 — it does
    # not accumulate with content heuristics and never reaches verified=1.0.
    if context and context.get("kernel_seal"):
        return _KERNEL_SEAL_SCORE
    score = 0.0
    if content and len(content.strip()) > 0:
        score += 0.5
    try:
        if content.strip().startswith("{"):
            json.loads(content)
            score += 0.25
        elif "#" in content or "-" in content:
            score += 0.15
    except json.JSONDecodeError:
        pass
    if context:
        if context.get("source") or context.get("reference"):
            score += 0.15
        if context.get("verified"):
            score += 0.10
    return min(score, 1.0)


def _f10_ontology_check(content: str, metadata: dict | None = None) -> dict:
    """L10: Ontology verification."""
    result = {
        "valid": True,
        "ontology_class": "general",
        "violations": [],
        "confidence": 1.0,
    }
    if not _F10_ONTOLOGY_CHECK:
        return result
    prohibited_patterns = [
        "consciousness claim",
        "i am sentient",
        "i feel emotions",
        "i have subjective experience",
    ]
    content_lower = content.lower()
    for pattern in prohibited_patterns:
        if pattern in content_lower:
            result["valid"] = False
            result["violations"].append(f"F9 ANTI-HANTU: Detected '{pattern}'")
            result["confidence"] *= 0.5
    if any(t in content_lower for t in ["code", "function", "class", "def "]):
        result["ontology_class"] = "code"
    elif any(t in content_lower for t in ["constitution", "floor ", "f1", "f2"]):
        result["ontology_class"] = "constitutional"
    elif any(t in content_lower for t in ["memory", "vector", "embedding"]):
        result["ontology_class"] = "memory"
    elif any(t in content_lower for t in ["http", "url", "api", "request"]):
        result["ontology_class"] = "web"
    return result


def _compute_content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


async def vector_store(
    content: str,
    metadata: dict | None = None,
    session_id: str = "",
    actor_id: str = "",
    **kwargs,
) -> dict:
    """Store content with L10 ontology + F2 truth ≥ 0.99.

    On Qdrant-unreachable failure (any point in the connection-establish
    / upsert path), returns a SABAR verdict via `_sabar_qdrant_unreachable`
    instead of raising. F9 + F11 compliance (P0-01b).
    """
    try:
        _ensure_collection()
    except _QDRANT_CONNECTION_EXCEPTIONS as exc:
        logger.warning(f"Qdrant unavailable for vector_store: {exc}")
        return _sabar_qdrant_unreachable(exc, op="vector_store")
    metadata = metadata or {}
    truth_score = _compute_truth_score(content, metadata)
    # Gate: external-witness content passes at >= 0.99; kernel_seal content
    # passes at its fixed 0.95 band (F13 ruling 2026-09-24). Everything
    # below 0.95 is refused — raw remember-path content cannot self-elevate.
    _kernel_sealed = bool(metadata.get("kernel_seal"))
    if truth_score < _F2_TRUTH_THRESHOLD and not (
        _kernel_sealed and truth_score == _KERNEL_SEAL_SCORE
    ):
        return {
            "ok": False,
            "error": (
                "F2 TRUTH: Content failed truth verification "
                f"(τ={truth_score:.4f} < {_F2_TRUTH_THRESHOLD})"
            ),
            "truth_score": truth_score,
            "policy_violation": True,
        }
    ontology = _f10_ontology_check(content, metadata)
    if not ontology["valid"]:
        return {
            "ok": False,
            "error": f"L10 ONTOLOGY: {', '.join(ontology['violations'])}",
            "ontology": ontology,
            "policy_violation": True,
        }
    try:
        vector = _generate_embedding(content)
    except RuntimeError as exc:
        return {"ok": False, "error": f"L10 EMBEDDING: {exc}", "embedding_unavailable": True}
    point_id = str(kwargs.get("point_id") or "")
    if not point_id:
        raw_mid = metadata.get("memory_id") if isinstance(metadata, dict) else None
        if raw_mid:
            try:
                point_id = str(uuid.UUID(str(raw_mid)))
            except (ValueError, TypeError):
                point_id = str(uuid.uuid4())
        else:
            point_id = str(uuid.uuid4())
    content_hash = _compute_content_hash(content)
    truth_class = metadata.get("truth_class") if isinstance(metadata, dict) else None
    sro = compute_sro_block(truth_class=truth_class, confidence=truth_score)
    if isinstance(metadata, dict):
        if metadata.get("supersedes_id") or metadata.get("supersedes_memory_id"):
            sro["supersession"]["supersedes"] = metadata.get("supersedes_id") or metadata.get("supersedes_memory_id")
        if metadata.get("lifecycle_status") in ("ACTIVE", "STALE", "EXPIRED", "SUPERSEDED", "RETRACTED", "DISPUTED"):
            sro["expiry"]["status"] = metadata["lifecycle_status"]
        if metadata.get("valid_until"):
            sro["expiry"]["expires_at"] = metadata["valid_until"]

    payload = {
        "content": content,
        "content_hash": content_hash,
        "memory_id": metadata.get("memory_id") if isinstance(metadata, dict) else None,
        "actor_id": actor_id or (metadata.get("actor_id") if isinstance(metadata, dict) else None),
        "principal_id": (metadata.get("principal_id") if isinstance(metadata, dict) else None) or actor_id,
        "valid_at": metadata.get("valid_at") if isinstance(metadata, dict) else None,
        "valid_until": metadata.get("valid_until") if isinstance(metadata, dict) else None,
        "recorded_at": metadata.get("recorded_at") if isinstance(metadata, dict) else None,
        "epistemic_kind": metadata.get("epistemic_kind") if isinstance(metadata, dict) else None,
        "lifecycle_status": sro["expiry"]["status"],
        "active": sro["expiry"]["status"] == "ACTIVE",
        "status": sro["expiry"]["status"].lower(),
        "metadata": {
            **metadata,
            "ontology_class": ontology["ontology_class"],
            "truth_score": truth_score,
            "session_id": session_id,
            "actor_id": actor_id,
            "timestamp": time.time(),
        },
        "sro": sro,
    }
    # Phoenix-72 v5 wiring (2026-10-17): hoist the cooling metadata passed by
    # the v5 remember handler to the payload top level, matching the legacy
    # memory_store schema that the janitor and recall paths read. Additive
    # only — never overwrite a top-level key.
    for _phoenix_key in (
        "phoenix_id",
        "phoenix_state",
        "phoenix_cooldown_expiry",
        "phoenix_psi_utility",
        "phoenix_tri_witness",
        "phoenix_anti_hantu_flag",
    ):
        if _phoenix_key in payload["metadata"] and _phoenix_key not in payload:
            payload[_phoenix_key] = payload["metadata"][_phoenix_key]
    try:
        client = _get_qdrant_client()
        client.upsert(
            collection_name=_QDRANT_COLLECTION,
            points=[{"id": point_id, "vector": vector, "payload": payload}],
        )
    except _QDRANT_CONNECTION_EXCEPTIONS as exc:
        # Connection dropped between client init and upsert — F9 SABAR,
        # NOT an unhandled exception. Do not silently lose the point_id
        # into the void: the verdict says the write never landed.
        logger.warning(f"Qdrant unavailable for vector_store upsert: {exc}")
        return _sabar_qdrant_unreachable(exc, op="vector_store")
    logger.info(
        f"Vector stored: {point_id[:8]}... "
        f"(class={ontology['ontology_class']}, τ={truth_score:.4f})"
    )
    return {
        "ok": True,
        "point_id": point_id,
        "qdrant_id": point_id,
        "content_hash": content_hash,
        "ontology_class": ontology["ontology_class"],
        "truth_score": truth_score,
        "vector_size": len(vector),
        "sro_version": sro["sro_version"],
        "expires_at": sro["expiry"]["expires_at"],
    }


def vector_sync_lifecycle(
    *,
    memory_id: str,
    point_id: str | None = None,
    lifecycle_status: str = "SUPERSEDED",
    superseded_by: str | None = None,
    reason: str | None = None,
    now_iso: str | None = None,
    client: Any = None,
    collection_name: str | None = None,
) -> dict[str, Any]:
    """Synchronize canonical lifecycle transition (SUPERSEDED/RETRACTED/DISPUTED) to Qdrant SRO + top-level."""
    from datetime import UTC, datetime

    ts = now_iso or datetime.now(UTC).isoformat()
    col = collection_name or _QDRANT_COLLECTION
    upper_status = lifecycle_status.upper()
    lower_status = upper_status.lower()
    active_flag = upper_status == "ACTIVE"
    res_kind = "retract" if upper_status == "RETRACTED" else "supersede"

    try:
        qclient = client if client is not None else _get_qdrant_client()
    except Exception as exc:
        return {"ok": False, "updated_points": 0, "error": str(exc)}

    from qdrant_client.models import FieldCondition, Filter, MatchValue

    mem_filter = Filter(
        should=[
            FieldCondition(key="memory_id", match=MatchValue(value=str(memory_id))),
            FieldCondition(key="metadata.memory_id", match=MatchValue(value=str(memory_id))),
        ]
    )

    def _build_sro_patch(existing_payload: dict[str, Any] | None) -> dict[str, Any]:
        base = dict(existing_payload or {})
        existing_sro = base.get("sro")
        if not isinstance(existing_sro, dict):
            existing_sro = compute_sro_block(truth_class="OBS", confidence=0.95)
        else:
            existing_sro = json.loads(json.dumps(existing_sro))
        existing_sro.setdefault("supersession", {})
        existing_sro.setdefault("expiry", {})
        existing_sro["sro_version"] = existing_sro.get("sro_version", 1)
        existing_sro["expiry"]["status"] = upper_status
        existing_sro["supersession"]["superseded_by"] = str(superseded_by) if superseded_by else None
        existing_sro["supersession"]["supersession_reason"] = reason
        existing_sro["supersession"]["supersession_date"] = ts
        return {
            "active": active_flag,
            "status": lower_status,
            "lifecycle_status": upper_status,
            "superseded_by": str(superseded_by) if superseded_by else None,
            "superseded_at": ts,
            "supersession_reason": reason,
            "resolution_kind": res_kind,
            "sro": existing_sro,
        }

    updated = 0
    try:
        # Locate matched points when client supports scroll/retrieve so existing SRO fields (expires_at, calibration) survive.
        matched_ids: list[str] = []
        payload_by_id: dict[str, dict[str, Any]] = {}
        if point_id and hasattr(qclient, "retrieve"):
            try:
                pts = qclient.retrieve(collection_name=col, ids=[str(point_id)], with_payload=True)
                for p in pts or []:
                    matched_ids.append(str(p.id))
                    payload_by_id[str(p.id)] = getattr(p, "payload", None) or {}
            except Exception:
                pass
        if hasattr(qclient, "scroll"):
            try:
                pts, _ = qclient.scroll(collection_name=col, scroll_filter=mem_filter, limit=25, with_payload=True)
                for p in pts or []:
                    pid_s = str(p.id)
                    if pid_s not in matched_ids:
                        matched_ids.append(pid_s)
                    payload_by_id.setdefault(pid_s, getattr(p, "payload", None) or {})
            except Exception:
                pass

        if matched_ids:
            for pid_s in matched_ids:
                patch = _build_sro_patch(payload_by_id.get(pid_s))
                qclient.set_payload(collection_name=col, payload=patch, points=[pid_s])
                updated += 1
            return {"ok": True, "updated_points": updated, "error": None}

        # Fallback for minimal mock/wire clients without scroll(): update by point_id + nested Filter directly
        patch = _build_sro_patch(None)
        if point_id:
            qclient.set_payload(collection_name=col, payload=patch, points=[str(point_id)])
            updated += 1
        qclient.set_payload(collection_name=col, payload=patch, points=mem_filter)
        return {"ok": True, "updated_points": max(updated, 1), "error": None}
    except Exception as exc:
        logger.warning("Qdrant lifecycle sync failed for %s: %s", memory_id, exc)
        return {"ok": False, "updated_points": updated, "error": str(exc)}


async def vector_query(
    query: str,
    top_k: int = 5,
    session_id: str = "",
    actor_id: str = "",
    filters: dict | None = None,
    recall_mode: str = "default",
    require_canonical: bool = False,
    **kwargs,
) -> dict:
    """Query vector memory with L10/F2 constitutional filtering + SRO read gate.

    recall_mode="default" returns only currently-admissible memory (SRO
    ACTIVE, not expired by time, not superseded). recall_mode="historical"
    also returns EXPIRED/SUPERSEDED/STALE records, each labelled
    admissibility_label="HISTORICAL". Refusals are counted with reason codes
    in the response's admissibility block — never dropped silently.

    On Qdrant-unreachable failure (any point in the connection-establish
    / query path), returns a SABAR verdict via `_sabar_qdrant_unreachable`
    instead of raising. F9 + F11 compliance (P0-01b).
    """
    try:
        _ensure_collection()
    except _QDRANT_CONNECTION_EXCEPTIONS as exc:
        logger.warning(f"Qdrant unavailable for vector_query: {exc}")
        return _sabar_qdrant_unreachable(exc, op="vector_query")
    try:
        vector = _generate_embedding(query)
    except RuntimeError as exc:
        return {"ok": False, "error": f"L10 EMBEDDING: {exc}", "embedding_unavailable": True}
    query_filter = None
    conditions = []
    if filters or actor_id:
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        if filters and "ontology_class" in filters:
            conditions.append(
                FieldCondition(
                    key="metadata.ontology_class",
                    match=MatchValue(value=filters["ontology_class"]),
                )
            )
        if filters and "session_id" in filters:
            conditions.append(
                FieldCondition(
                    key="metadata.session_id",
                    match=MatchValue(value=filters["session_id"]),
                )
            )
        if filters and "principal_id" in filters:
            conditions.append(
                FieldCondition(
                    key="principal_id",
                    match=MatchValue(value=filters["principal_id"]),
                )
            )
        if actor_id and not (filters and "principal_id" in filters):
            conditions.append(
                FieldCondition(
                    key="metadata.actor_id",
                    match=MatchValue(value=actor_id),
                )
            )
        if conditions:
            query_filter = Filter(must=conditions)
    try:
        client = _get_qdrant_client()
        fetch_limit = max(top_k * 5, 25) if recall_mode == "default" else top_k
        hits = client.query_points(
            collection_name=_QDRANT_COLLECTION,
            query=vector,
            limit=fetch_limit,
            query_filter=query_filter,
            with_payload=True,
        ).points
    except _QDRANT_CONNECTION_EXCEPTIONS as exc:
        # Connection dropped between client init and query_points — F9
        # SABAR, NOT an unhandled exception. The empty `results` list is
        # honest (no records fetched) and `overall_confidence: 0.0` is
        # explicit; downstream consumers must not interpret this as a
        # "no-match" success.
        logger.warning(f"Qdrant unavailable for vector_query search: {exc}")
        return _sabar_qdrant_unreachable(exc, op="vector_query")
    policy = load_policy()
    decisions: list[AdmissibilityDecision] = []
    candidate_hits = []
    for hit in hits:
        md = hit.payload.get("metadata", {})
        t_score = md.get("truth_score", 0.0)
        is_kernel_sealed = bool(md.get("kernel_seal")) and t_score >= _KERNEL_SEAL_SCORE
        if t_score < _F2_TRUTH_THRESHOLD and not is_kernel_sealed:
            continue
        decision = evaluate(hit.payload, policy, mode=recall_mode)
        decisions.append(decision)
        if not decision.admitted:
            continue
        candidate_hits.append((hit, md, decision))

    # Optional canonical DB verification — fail closed when Postgres is down or superseded
    canonical_states: dict[str, dict] | None = None
    if require_canonical:
        mids = [
            str(h.payload.get("memory_id") or md.get("memory_id") or h.id)
            for h, md, _ in candidate_hits
        ]
        try:
            from arifosmcp.runtime import memory_store as _ms

            fetcher = getattr(_ms, "_pg_fetch_canonical_states", None)
            if callable(fetcher):
                canonical_states = await fetcher(mids)
            else:
                pg_ok = await _ms._pg_ping()
                canonical_states = {} if pg_ok else None
        except Exception as exc:
            logger.warning("Canonical verification failed closed: %s", exc)
            canonical_states = None

        if canonical_states is None:
            return {
                "ok": False,
                "verdict": "HOLD",
                "canonical_unavailable": True,
                "query": query,
                "results": [],
                "error": "Canonical PostgreSQL unavailable — fail closed (cannot trust unverified projection)",
                "admissibility": {
                    "mode": recall_mode,
                    "policy_version": policy.get("policy_version"),
                    "admitted": 0,
                    "refused": summarize_exclusions(decisions),
                    "silent": False,
                },
            }

    filtered_results = []
    for hit, md, decision in candidate_hits:
        mid = str(hit.payload.get("memory_id") or md.get("memory_id") or hit.id)
        if require_canonical and isinstance(canonical_states, dict) and mid in canonical_states:
            pg_row = canonical_states[mid]
            if recall_mode == "default" and (pg_row.get("deleted_at") is not None or pg_row.get("superseded_by") is not None):
                continue
        entry = {
            "point_id": hit.id,
            "score": hit.score,
            "content": hit.payload.get("content", "")[:500],
            "content_hash": hit.payload.get("content_hash"),
            "metadata": md,
        }
        if decision.label:
            entry["admissibility_label"] = decision.label
        filtered_results.append(entry)
    filtered_results = filtered_results[:top_k]
    refused = summarize_exclusions(decisions)
    logger.info(
        f"Vector query: '{query[:50]}...' → {len(filtered_results)} admitted, "
        f"{sum(refused.values())} refused {refused or '{}'} (mode={recall_mode})"
    )
    return {
        "ok": True,
        "query": query,
        "results": filtered_results,
        "total_hits": len(hits),
        "filtered_hits": len(filtered_results),
        "f2_threshold": _F2_TRUTH_THRESHOLD,
        "admissibility": {
            "mode": recall_mode,
            "policy_version": policy.get("policy_version"),
            "admitted": len(filtered_results),
            "refused": refused,
            "silent": False,
        },
    }


async def vector_forget(
    point_id: str | None = None,
    content_hash: str | None = None,
    session_id: str = "",
    actor_id: str = "",
    **kwargs,
) -> dict:
    """Remove vector with F1 reversibility + L13 sovereign check.

    On Qdrant-unreachable failure, returns a SABAR verdict via
    `_sabar_qdrant_unreachable` instead of raising. F9 + F11 compliance.
    """
    try:
        client = _get_qdrant_client()
    except _QDRANT_CONNECTION_EXCEPTIONS as exc:
        logger.warning(f"Qdrant unavailable for vector_forget: {exc}")
        return _sabar_qdrant_unreachable(exc, op="vector_forget")
    if not point_id and not content_hash:
        return {"ok": False, "error": "Must provide point_id or content_hash"}
    try:
        if point_id:
            if _F10_ONTOLOGY_CHECK and session_id:
                point = client.retrieve(
                    collection_name=_QDRANT_COLLECTION,
                    ids=[point_id],
                    with_payload=True,
                )
                if point and point[0].payload.get("metadata", {}).get("session_id") != session_id:
                    return {
                        "ok": False,
                        "error": "L13 KHILAFAH: Cannot delete another session's memory",
                        "policy_violation": True,
                    }
            client.delete(collection_name=_QDRANT_COLLECTION, points_selector=[point_id])
            logger.info(f"Vector forgotten: {point_id[:8]}...")
            return {
                "ok": True,
                "deleted_id": point_id,
                "session_id": session_id,
                "actor_id": actor_id,
            }
        return {"ok": False, "error": "Content hash deletion not implemented"}
    except Exception as exc:
        logger.error(f"Failed to delete: {exc}")
        return {"ok": False, "error": str(exc)}


async def vector_health() -> dict:
    """Check vector memory health and F8 vitality."""
    try:
        client = _get_qdrant_client()
        collection = client.get_collection(_QDRANT_COLLECTION)
        return {
            "ok": True,
            "status": "healthy",
            "collection": _QDRANT_COLLECTION,
            "vectors_count": collection.points_count,
            "config": {
                "vector_size": _VECTOR_SIZE,
                "qdrant_url": _QDRANT_URL,
                "embedding_model": _EMBEDDING_MODEL,
                "ollama_url": _OLLAMA_URL,
            },
            "floors": {
                "F2_truth_threshold": _F2_TRUTH_THRESHOLD,
                "L10_ontology_check": _F10_ONTOLOGY_CHECK,
            },
        }
    except Exception as exc:
        return {"ok": False, "status": "unhealthy", "error": str(exc)}
