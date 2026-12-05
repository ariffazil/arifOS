"""Contract tests: retrieval score propagation (bug #2).

888 audit 2026-09-05 — P1: "Repair vector_query score mapping".
Failure-before evidence: evidence/SCORE-FAIL-BEFORE.txt — adapter returned
score=0.0 for every hit while Qdrant actually returned 0.5289/0.8967
(evidence/ ground-truth probe).

Contract (per audit spec #2–#6):
  1. res.score mapped verbatim (float), never replaced by 0.0
  2. missing score → None (fail closed), metadata.score_raw = None
  3. provenance: score_raw, score_metric, collection, embedding_model,
     query_hash, retrieved_at on every hit
  4. ranking preserved (deterministic near/mid/far fixture, monotonic order)
  5. dispatch gate: score>=0.1 admits; None-score candidate NEVER admitted,
     and surfaces reason SCORE_UNAVAILABLE (not silent NO_HITS)
  6. reasons: NO_VECTOR_HITS / NO_HITS_ABOVE_THRESHOLD / SCORE_UNAVAILABLE
     with candidate_count, threshold, top_score_raw
  7. legacy dict content + real score → admitted, coerced, flagged
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _redirect_telemetry(tmp_path, monkeypatch):
    """Test hygiene: dispatch hooks fire record_recall — never pollute prod telemetry."""
    monkeypatch.setenv("ARIFOS_MEMORY_TELEMETRY_PATH", str(tmp_path / "tel.jsonl"))

import arifosmcp.hexagon.memory.constitutional_memory as cm
from arifosmcp.hexagon.memory.constitutional_memory import (
    ConstitutionalMemoryStore,
    MemoryEntry,
)
from arifosmcp.runtime import tools_internal as ti
from arifosmcp.runtime.tools_internal import engineering_memory_dispatch_impl


# ── Deterministic fixture: fake Qdrant client + fake embedding ──────────────


class _FakeQdrantClient:
    def __init__(self, points):
        self._points = points
        self.last_query_vector = None

    def query_points(self, collection_name, query, limit, with_payload=True):
        self.last_query_vector = query
        return SimpleNamespace(points=self._points[:limit])


def _point(pid, score, content):
    return SimpleNamespace(
        id=pid,
        score=score,
        payload={"content": content, "metadata": {"origin": "fixture"}},
    )


FIXTURE = [
    _point("near", 0.91, "alpha document nearest to query"),
    _point("mid", 0.50, "beta document middle relevance"),
    _point("far", 0.05, "gamma document far from query"),
]


@pytest.fixture
def patched_store(monkeypatch):
    monkeypatch.setattr(cm, "_get_qdrant_client", lambda: _FakeQdrantClient(FIXTURE))
    monkeypatch.setattr(cm, "_generate_embedding", lambda text: [0.1] * 8)
    return ConstitutionalMemoryStore()


# ── Adapter unit contract ───────────────────────────────────────────────────


def test_scores_mapped_verbatim_not_zeroed(patched_store):
    entries = asyncio.run(patched_store.vector_query("probe", limit=5))
    scores = [e.score for e in entries]
    assert scores == [0.91, 0.50, 0.05]  # verbatim, ranked as returned
    assert all(s != 0.0 for s in scores)


def test_missing_score_becomes_none_not_zero(monkeypatch):
    pts = [_point("noscore", None, "content without score")]
    monkeypatch.setattr(cm, "_get_qdrant_client", lambda: _FakeQdrantClient(pts))
    monkeypatch.setattr(cm, "_generate_embedding", lambda t: [0.1] * 8)
    store = ConstitutionalMemoryStore()
    entries = asyncio.run(store.vector_query("probe"))
    assert entries[0].score is None
    assert entries[0].metadata["score_raw"] is None


def test_provenance_attached_to_every_hit(patched_store):
    entries = asyncio.run(patched_store.vector_query("probe", limit=3))
    for e in entries:
        m = e.metadata
        assert m["score_metric"] == "cosine"
        assert m["collection"] == "arifos_memory"
        assert isinstance(m["embedding_model"], str) and m["embedding_model"]
        assert len(m["query_hash"]) == 16
        assert "T" in m["retrieved_at"]  # ISO timestamp
        assert m["origin"] == "fixture"  # original payload metadata preserved


def test_ranking_monotonic_with_fixture(patched_store):
    entries = asyncio.run(patched_store.vector_query("probe", limit=3))
    assert [e.id for e in entries] == ["near", "mid", "far"]
    scores = [e.score for e in entries]
    assert scores == sorted(scores, reverse=True)


# ── Dispatch-level gate + reason taxonomy ──────────────────────────────────


class _FakeStore:
    def __init__(self, entries):
        self._entries = entries

    async def initialize_project(self, project_id):
        return True

    async def vector_query(self, query, limit=5, **kwargs):
        return self._entries


def _entry(content, score, metadata=None):
    return MemoryEntry(content=content, id=f"id-{abs(hash(repr(content)[:32]))}", score=score, metadata=metadata or {})


def _recall(monkeypatch, entries, query="probe"):
    monkeypatch.setattr(ti, "_constitutional_memory_store", _FakeStore(entries))
    env = asyncio.run(
        engineering_memory_dispatch_impl(
            mode="query",
            payload={"query": query},
            auth_context=None,
            risk_tier="low",
            dry_run=False,
            ctx=None,
        )
    )
    return getattr(env, "payload", None) or {}


def test_real_scores_now_admitted_found_true(monkeypatch):
    """THE bug-#2 regression: real scores must pass the gate (0.0-era → always found=False)."""
    p = _recall(monkeypatch, [_entry("relevant doc", 0.53), _entry("weak doc", 0.45)])
    assert p.get("found") is True
    assert p.get("count") == 2
    assert p["results"][0]["score"] == 0.53


def test_none_score_never_admitted_and_reason_scores_unavailable(monkeypatch):
    p = _recall(monkeypatch, [_entry("good content, no signal", None)])
    assert p.get("found") is False
    assert p.get("reason") == "SCORE_UNAVAILABLE"
    assert p.get("candidate_count") == 1
    assert p.get("top_score_raw") is None


def test_reason_no_vector_hits_on_empty(monkeypatch):
    p = _recall(monkeypatch, [])
    assert p.get("reason") == "NO_VECTOR_HITS"
    assert p.get("candidate_count") == 0


def test_reason_no_hits_above_threshold(monkeypatch):
    p = _recall(monkeypatch, [_entry("too far", 0.04), _entry("also far", 0.02)])
    assert p.get("reason") == "NO_HITS_ABOVE_THRESHOLD"
    assert p.get("candidate_count") == 2
    assert p.get("threshold") == 0.1
    assert p.get("top_score_raw") == 0.04


def test_legacy_dict_with_real_score_admitted_and_flagged(monkeypatch):
    p = _recall(monkeypatch, [_entry({"status": "VOID", "tool": "x"}, 0.53)])
    assert p.get("found") is True
    r = p["results"][0]
    assert isinstance(r["content"], str)
    assert r.get("content_coerced") is True
    assert r["score"] == 0.53
    assert p.get("content_coerced_count") == 1


def test_mixed_none_and_real_score_admits_only_scored(monkeypatch):
    p = _recall(monkeypatch, [_entry("unscored", None), _entry("scored", 0.6)])
    assert p.get("found") is True
    assert p.get("count") == 1
    assert p["results"][0]["content"] == "scored"


# ── POLICY 2026-09-05 (888): text-schema fallback — 57 dossier points ──────


def _text_point(pid, score, subject, text):
    return SimpleNamespace(
        id=pid,
        score=score,
        payload={"subject": subject, "text": text, "category": "dossier", "ts": "2026-08-11"},
    )


def test_text_schema_point_served_via_fallback(monkeypatch):
    pts = [
        _text_point("d1", 0.62, "Sovereign Decrees", "Full text of sovereign decree number four"),
        _point("c1", 0.40, "ordinary content point"),
    ]
    monkeypatch.setattr(cm, "_get_qdrant_client", lambda: _FakeQdrantClient(pts))
    monkeypatch.setattr(cm, "_generate_embedding", lambda t: [0.1] * 8)
    store = ConstitutionalMemoryStore()
    entries = asyncio.run(store.vector_query("sovereign decree"))
    d = entries[0]
    assert d.metadata["content_source"] == "text_fallback"
    assert "[Sovereign Decrees]" in d.content and "decree number four" in d.content
    assert d.score == 0.62
    assert entries[1].metadata["content_source"] == "content"


def test_text_fallback_survives_dispatch_gate(monkeypatch):
    from arifosmcp.runtime import tools_internal as ti2
    from arifosmcp.hexagon.memory.constitutional_memory import MemoryEntry as ME

    entry = ME(content="[Dossier] sample dossier text", id="d1", score=0.6,
               metadata={"content_source": "text_fallback"})
    monkeypatch.setattr(ti2, "_constitutional_memory_store", _FakeStore([entry]))
    env = asyncio.run(
        engineering_memory_dispatch_impl(
            mode="query", payload={"query": "dossier"},
            auth_context=None, risk_tier="low", dry_run=False, ctx=None,
        )
    )
    p = getattr(env, "payload", None) or {}
    assert p.get("found") is True
    assert p["results"][0]["metadata"]["content_source"] == "text_fallback"


def test_absent_content_and_no_text_yields_empty_not_crash(monkeypatch):
    pts = [SimpleNamespace(id="z", score=0.7, payload={"category": "orphan"})]
    monkeypatch.setattr(cm, "_get_qdrant_client", lambda: _FakeQdrantClient(pts))
    monkeypatch.setattr(cm, "_generate_embedding", lambda t: [0.1] * 8)
    entries = asyncio.run(ConstitutionalMemoryStore().vector_query("q"))
    assert entries[0].content == ""
    assert entries[0].metadata["content_source"] == "content"  # no fallback fired


# ── 2026-12-05 (FI-008, probe report P1): corpus-schema recall ──────────────
# Defect: rag_r0_backfill.py indexes canon/receipt/skill/scar/lesson anchors with
# title/excerpt/path — plus authority_state/tier, stamped later by the 2026-11-28
# authority backfill, not by the indexer — and NO content/text key. 1764 of 2027
# points in arifos_memory. The adapter read only content→text, so every corpus
# hit came back with empty content, was dropped by the admit gate, and topped
# the k=5 list — crowding out readable hits. Recall answered nothing for most
# queries. Contract (extends the 2026-09-05 text-schema fallback):
#   8. a point with excerpt (and title) is served via "excerpt_fallback"
#   9. authority travels with the hit: state visible in content + in metadata
#      (Evidence & Authority Plane, F13 2026-11-28: similarity discovers,
#       authority admits; SUPERSEDED != LIVE, UNKNOWN is never upgraded)
#  10. content > text > excerpt precedence; embedding_model names the embedder
#      that actually ran


def _corpus_point(pid, score, title, excerpt, **extra):
    payload = {
        "title": title,
        "excerpt": excerpt,
        "kind": "canon",
        "path": "/root/AAA/canon/AGENTIC-FLOW-ARCHITECTURE-2026-10-05.md",
        "source": "corpus:canon",
        "tier": "canon",
        "authority_state": "UNKNOWN",
    }
    payload.update(extra)
    return SimpleNamespace(id=pid, score=score, payload=payload)


def _corpus_store(monkeypatch, pts):
    monkeypatch.setattr(cm, "_get_qdrant_client", lambda: _FakeQdrantClient(pts))
    monkeypatch.setattr(cm, "_generate_embedding", lambda t: [0.1] * 8)
    return ConstitutionalMemoryStore()


def test_corpus_excerpt_point_served_via_fallback_with_authority(monkeypatch):
    pts = [
        _corpus_point(
            "c1", 0.62, "AGENTIC FLOW ARCHITECTURE",
            "Status: ACTIVE_CANONICAL — the one spine", authority_state="LIVE",
        )
    ]
    entries = asyncio.run(_corpus_store(monkeypatch, pts).vector_query("agentic flow"))
    e = entries[0]
    assert e.score == 0.62
    assert e.metadata["content_source"] == "excerpt_fallback"
    assert "AGENTIC FLOW ARCHITECTURE" in e.content
    assert "the one spine" in e.content
    assert e.content.startswith("[LIVE")
    assert e.metadata["authority_state"] == "LIVE"
    assert e.metadata["path"] == "/root/AAA/canon/AGENTIC-FLOW-ARCHITECTURE-2026-10-05.md"


def test_superseded_corpus_point_is_labelled_in_content_not_only_metadata(monkeypatch):
    pts = [_corpus_point("c2", 0.55, "OLD CANON", "an old rule", authority_state="SUPERSEDED")]
    e = asyncio.run(_corpus_store(monkeypatch, pts).vector_query("old rule"))[0]
    assert e.content.startswith("[SUPERSEDED")
    assert e.metadata["authority_state"] == "SUPERSEDED"


def test_corpus_point_without_authority_field_is_labelled_unknown(monkeypatch):
    pts = [_corpus_point("c3", 0.50, "NO STATE DOC", "body")]
    del pts[0].payload["authority_state"]
    e = asyncio.run(_corpus_store(monkeypatch, pts).vector_query("body"))[0]
    assert e.content.startswith("[UNKNOWN")  # absent state never reads as live
    assert "authority_state" not in e.metadata  # and is never inferred into the payload


def test_corpus_hit_does_not_repeat_the_h1_title(monkeypatch):
    """rag_r0_backfill opens the excerpt with the document's H1 — the title again.
    The first ~100 chars of a hit are all an agent sees; do not spend them twice."""
    pts = [
        _corpus_point(
            "c4", 0.50, "RECEIPT — M365 DEPLOY EXECUTED",
            "# RECEIPT — M365 DEPLOY EXECUTED + TRIPWIRES · 2026-10-29 Body text here",
        )
    ]
    e = asyncio.run(_corpus_store(monkeypatch, pts).vector_query("m365"))[0]
    assert e.content.count("M365 DEPLOY EXECUTED") == 1
    assert "Body text here" in e.content
    assert e.content.startswith("[UNKNOWN · canon] RECEIPT — M365 DEPLOY EXECUTED\n")


def test_content_and_text_still_win_over_excerpt(monkeypatch):
    pts = [
        _point("has-content", 0.90, "real content"),
        _text_point("has-text", 0.80, "Subject", "text body"),
    ]
    pts[0].payload["excerpt"] = "SHOULD NOT SERVE"
    pts[1].payload["excerpt"] = "SHOULD NOT SERVE EITHER"
    entries = asyncio.run(_corpus_store(monkeypatch, pts).vector_query("q"))
    assert [e.metadata["content_source"] for e in entries] == ["content", "text_fallback"]
    assert all("SHOULD NOT SERVE" not in e.content for e in entries)


def test_corpus_excerpt_survives_dispatch_gate(monkeypatch):
    from arifosmcp.runtime import tools_internal as ti2
    from arifosmcp.hexagon.memory.constitutional_memory import MemoryEntry as ME

    entry = ME(
        content="[UNKNOWN · canon] AGENTIC FLOW ARCHITECTURE\nStatus: ACTIVE_CANONICAL",
        id="c1", score=0.6,
        metadata={"content_source": "excerpt_fallback", "authority_state": "UNKNOWN"},
    )
    monkeypatch.setattr(ti2, "_constitutional_memory_store", _FakeStore([entry]))
    env = asyncio.run(
        engineering_memory_dispatch_impl(
            mode="query", payload={"query": "agentic flow"},
            auth_context=None, risk_tier="low", dry_run=False, ctx=None,
        )
    )
    p = getattr(env, "payload", None) or {}
    assert p.get("found") is True
    assert p["results"][0]["metadata"]["content_source"] == "excerpt_fallback"
    assert p["results"][0]["metadata"]["authority_state"] == "UNKNOWN"


def test_embedding_model_label_is_the_embedder_that_ran(patched_store, monkeypatch):
    """Provenance must name the model _generate_embedding actually sends — not a
    second hardcoded default (it stamped nomic-embed-text while bge-m3 ran)."""
    from arifosmcp.memory import vector_memory_qdrant as vq

    monkeypatch.setattr(vq, "_EMBEDDING_MODEL", "truthful-embed:latest")
    entries = asyncio.run(patched_store.vector_query("probe", limit=1))
    assert entries[0].metadata["embedding_model"] == "truthful-embed:latest"


# ── 2026-12-05 (FI-008): honest not-found reason ───────────────────────────
# Defect: score-passing candidates dropped for EMPTY content were reported as
# NO_HITS_ABOVE_THRESHOLD — a score story that sent auditors to debug the
# threshold. Telemetry 2026-09-04..11-29: 116 of 116 such records had
# top_score >= 0.1; none was actually below the floor. Contract:
#  11. reason names the cause of the best-scored candidate; `dropped` counts
#      every cause; `admit_rule` states the gate; `score_metric` when known


def test_reason_empty_content_when_score_passes_floor(monkeypatch):
    p = _recall(
        monkeypatch,
        [_entry("", 0.60, {"score_metric": "cosine"}), _entry("   ", 0.55)],
    )
    assert p.get("found") is False
    assert p.get("reason") == "EMPTY_CONTENT"
    assert p.get("top_score_raw") == 0.60
    assert p.get("threshold") == 0.1
    assert p.get("dropped") == {"below_floor": 0, "empty_content": 2, "score_unavailable": 0}
    assert p.get("admit_rule") == "score >= 0.1 AND content non-empty"
    assert p.get("score_metric") == "cosine"


def test_dropped_breakdown_counts_every_cause_and_reason_follows_best_scored(monkeypatch):
    p = _recall(monkeypatch, [_entry("", 0.60), _entry("far", 0.04), _entry("unscored", None)])
    assert p.get("reason") == "EMPTY_CONTENT"  # best-scored candidate failed on content
    assert p.get("dropped") == {"below_floor": 1, "empty_content": 1, "score_unavailable": 1}


def test_not_found_payload_reason_precedence_unit():
    from arifosmcp.runtime.tools_internal import _memory_not_found_payload as nf

    assert nf("q", [], "qdrant", "")["reason"] == "NO_VECTOR_HITS"
    assert nf("q", [{"score": None, "content": "x"}], "qdrant", "")["reason"] == "SCORE_UNAVAILABLE"
    assert nf("q", [{"score": 0.6, "content": ""}], "qdrant", "")["reason"] == "EMPTY_CONTENT"
    assert nf("q", [{"score": 0.04, "content": "x"}], "qdrant", "")["reason"] == "NO_HITS_ABOVE_THRESHOLD"
    assert nf("q", [{"score": 0.6, "content": ""}], "qdrant", "")["score_metric"] is None


def test_telemetry_records_the_true_cause(monkeypatch, tmp_path):
    import json

    p = _recall(monkeypatch, [_entry("", 0.60)])
    assert p.get("reason") == "EMPTY_CONTENT"
    lines = (tmp_path / "tel.jsonl").read_text().strip().splitlines()
    last = json.loads(lines[-1])
    assert last["reason"] == "EMPTY_CONTENT"
    assert last["admitted_count"] == 0
    assert last["top_score"] == 0.60
