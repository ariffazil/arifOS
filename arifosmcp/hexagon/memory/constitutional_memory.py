"""
arifosmcp.hexagon.memory.constitutional_memory — Constitutional Memory Store
Production-grade Qdrant-backed memory engine.
DITEMPA BUKAN DIBERI — Forged, Not Given
"""

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

# Import the real Qdrant backend
from arifosmcp.memory import vector_memory_qdrant as _vq
from arifosmcp.memory.vector_memory_qdrant import (
    _QDRANT_COLLECTION,
    _ensure_collection,
    _generate_embedding,
    _get_qdrant_client,
)

logger = logging.getLogger(__name__)

# Corpus anchors (scripts/rag_r0_backfill.py, F13 GO 2026-11-14) carry their text
# in `excerpt` with `title` + `path` — no `content`, no `text`. Same failure class
# as the 2026-09-05 dossier fallback below: measured 2026-12-05, 1764 of 2027
# points in arifos_memory were unreadable, so they came back empty, were dropped
# by the admit gate, and crowded the k=5 list. Payload fields that travel with a
# corpus hit so authority is never stripped from the text it admits (Evidence &
# Authority Plane, F13 2026-11-28).
# Provenance of the authority fields: the indexer does NOT write them. They were
# stamped onto existing points by the 2026-11-28 authority backfill
# (forge_work/retrieval-eval-20261128/backfill.py). A point indexed without them
# renders UNKNOWN here until it is backfilled — never LIVE.
_CORPUS_PROVENANCE_KEYS = (
    "title",
    "kind",
    "path",
    "source",
    "tier",
    "authority_state",
    "authority_evidence",
    "status_token",
    "superseded_at",
)


def _render_corpus_hit(payload: dict[str, Any], excerpt: str) -> str:
    """`[STATE · kind] title\\nexcerpt`.

    The authority state sits in the text, not only in metadata: a reader of
    `content` alone must not mistake SUPERSEDED — or text with no state — for
    what currently governs. An absent state renders UNKNOWN and is never
    upgraded (UNKNOWN != LIVE).
    """
    state = payload.get("authority_state")
    tags = [state.strip().upper() if isinstance(state, str) and state.strip() else "UNKNOWN"]
    kind = payload.get("kind")
    if isinstance(kind, str) and kind.strip():
        tags.append(kind.strip())
    head = "[" + " · ".join(tags) + "]"
    title = payload.get("title")
    title = title.strip() if isinstance(title, str) else ""
    body = excerpt.strip()
    # The indexer opens the excerpt with the document's H1 — the title again.
    flat = body.lstrip("#").lstrip()
    if title and flat.startswith(title):
        body = flat[len(title) :].lstrip(" \t-—·:|") or title
    if title:
        return f"{head} {title}\n{body}"
    return f"{head} {body}"


class MemoryArea(Enum):
    MAIN = "main"
    TASK = "task"
    VAULT = "vault"
    SESSION = "session"

    @classmethod
    def from_string(cls, name: str) -> "MemoryArea":
        try:
            return cls(name.lower())
        except ValueError:
            return cls.MAIN


@dataclass
class MemoryEntry:
    content: str
    id: str | None = None
    area: MemoryArea = MemoryArea.MAIN
    project_id: str = "default"
    source: str = "unknown"
    source_agent: str = "unknown"
    timestamp: datetime | None = None
    authority_state: str = "UNKNOWN"
    # FIX 2026-09-05 (bug #2): score may be None = retrieval signal unavailable.
    # Never coerce None to 0.0 — that fabricates a known-bad signal (F2/F9).
    score: float | None = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        ts_iso = self.timestamp.isoformat() if self.timestamp is not None else None
        return {
            "id": self.id,
            "content": self.content,
            "area": self.area.value,
            "project_id": self.project_id,
            "source": self.source,
            "source_agent": self.source_agent,
            "timestamp": ts_iso,
            "created_at": ts_iso,
            "authority_state": self.authority_state,
            "score": self.score,
            "metadata": self.metadata,
        }


class ConstitutionalMemoryStore:
    """Real Qdrant-backed constitutional memory store."""

    def __init__(self):
        self.initialized = False
        try:
            _ensure_collection()
            self.initialized = True
            logger.info("ConstitutionalMemoryStore initialized with Qdrant.")
        except Exception as exc:
            logger.error(f"Failed to initialize ConstitutionalMemoryStore: {exc}")

    async def initialize_project(self, project_id: str) -> bool:
        return True

    async def store(self, content: str, **kwargs) -> tuple[bool, str | None, str | None]:
        """Store a new memory entry in Qdrant."""
        import uuid

        from qdrant_client.models import PointStruct

        client = _get_qdrant_client()
        vector = _generate_embedding(content)
        memory_id = str(uuid.uuid4())

        payload = {
            "content": content,
            "timestamp": datetime.now().isoformat(),
            "area": kwargs.get("area", "main"),
            "metadata": kwargs.get("metadata", {}),
        }

        client.upsert(
            collection_name=_QDRANT_COLLECTION,
            points=[PointStruct(id=memory_id, vector=vector, payload=payload)],
        )
        return True, memory_id, None

    async def vector_query(self, query: str, limit: int = 5, **kwargs) -> list[MemoryEntry]:
        """Query Qdrant for similar memory entries.

        FIX 2026-09-05 (bug #2, scar_1788553451571 follow-up): map res.score —
        it exists on every query_points hit (verified live: 0.5289/0.8967 etc.)
        and was previously discarded with score=0.0 ("needs mapping" — it
        doesn't). Fail closed: missing score → None, never 0.0. Attach
        retrieval provenance (F2/F3/F4) so downstream policy can audit the
        signal instead of trusting a constant.
        """
        client = _get_qdrant_client()
        vector = _generate_embedding(query)
        query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
        # Name the embedder that actually runs — _generate_embedding sends this
        # exact constant. A second hardcoded default here stamped every hit
        # `nomic-embed-text` while bge-m3 produced the vectors (F2 provenance).
        embedding_model = _vq._EMBEDDING_MODEL

        results = client.query_points(
            collection_name=_QDRANT_COLLECTION, query=vector, limit=limit
        ).points

        entries = []
        for res in results:
            payload = res.payload or {}
            raw_score = getattr(res, "score", None)
            meta = dict(payload.get("metadata", {}) or {})
            # POLICY 2026-09-05 (888 decision): text-schema fallback — 57/99 dossier/canon
            # points carry 'text'/'subject' instead of 'content' and were invisible to
            # recall. Fallback exposes them; provenance records which family served the hit.
            content = payload.get("content")
            content_source = "content"
            if content is None or (isinstance(content, str) and not content.strip()):
                text = payload.get("text")
                if isinstance(text, str) and text.strip():
                    subject = payload.get("subject")
                    content = f"[{subject}] {text}" if isinstance(subject, str) and subject else text
                    content_source = "text_fallback"
            # FIX 2026-12-05 (FI-008): corpus anchors — excerpt schema (see
            # _CORPUS_PROVENANCE_KEYS). Precedence: content > text > excerpt.
            if content is None or (isinstance(content, str) and not content.strip()):
                excerpt = payload.get("excerpt")
                if isinstance(excerpt, str) and excerpt.strip():
                    content = _render_corpus_hit(payload, excerpt)
                    content_source = "excerpt_fallback"
                    for key in _CORPUS_PROVENANCE_KEYS:
                        if key in payload:
                            meta.setdefault(key, payload[key])
            meta["score_raw"] = raw_score
            meta["score_metric"] = "cosine"
            meta["collection"] = _QDRANT_COLLECTION
            meta["embedding_model"] = embedding_model
            meta["query_hash"] = query_hash
            meta["retrieved_at"] = datetime.now(timezone.utc).isoformat()
            meta["content_source"] = content_source
            raw_ts = payload.get("created_at") or payload.get("timestamp") or meta.get("created_at") or meta.get("timestamp")
            parsed_ts: datetime | None = None
            if isinstance(raw_ts, datetime):
                parsed_ts = raw_ts
            elif isinstance(raw_ts, str) and raw_ts.strip():
                try:
                    parsed_ts = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                except ValueError:
                    parsed_ts = None

            resolved_source = str(
                payload.get("source")
                or payload.get("provenance")
                or payload.get("path")
                or meta.get("source")
                or meta.get("path")
                or content_source
                or "unknown"
            )
            resolved_agent = str(
                payload.get("actor_id")
                or payload.get("source_agent")
                or meta.get("actor_id")
                or "unknown"
            )
            tier_val = str(payload.get("tier") or meta.get("tier") or "").lower()
            prov_val = str(payload.get("provenance") or meta.get("provenance") or "").lower()
            resolved_auth = str(
                payload.get("authority_state")
                or payload.get("authority_band")
                or meta.get("authority_state")
                or (
                    "CANON"
                    if tier_val in ("sacred", "canon") or prov_val in ("sealed", "verified")
                    else "EVIDENCE"
                    if (payload.get("path") or payload.get("source") or meta.get("path"))
                    else "UNKNOWN"
                )
            )
            resolved_area = MemoryArea.from_string(str(payload.get("area") or "main"))
            resolved_project = str(payload.get("project_id") or "default")

            entries.append(
                MemoryEntry(
                    content=content if content is not None else "",
                    id=str(res.id),
                    area=resolved_area,
                    project_id=resolved_project,
                    source=resolved_source,
                    source_agent=resolved_agent,
                    timestamp=parsed_ts,
                    authority_state=resolved_auth,
                    score=float(raw_score) if raw_score is not None else None,
                    metadata=meta,
                )
            )
        return entries

    async def recall(self, **kwargs) -> list[MemoryEntry]:
        # Alias for vector_query in this context
        query = kwargs.get("query") or kwargs.get("content")
        if not query:
            return []
        return await self.vector_query(query)

    async def search(self, **kwargs) -> list[MemoryEntry]:
        return await self.recall(**kwargs)

    async def delete(self, memory_id: str, project_id: str = "default") -> bool:
        """Delete a memory by memory_id from Qdrant."""
        from arifosmcp.memory.vector_memory_qdrant import vector_forget
        res = await vector_forget(point_id=memory_id)
        return res.get("ok", False)
