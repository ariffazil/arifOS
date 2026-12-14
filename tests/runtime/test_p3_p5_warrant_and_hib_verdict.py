"""
TDD Suite: Option (c) §5 (/999/verify full-file population & writer posture)
+ P3 (persisted cooling warrant on _seal_c_buffer_proposal)
+ P5/P6 (hib_precheck verdict preservation -> scar_decision_receipt VERDICT_CHANGED
         and Ollama /api/embed + /api/embeddings prompt fallback).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from arifosmcp.intelligence import embeddings
from arifosmcp.runtime import canonical_vault_chain as cvc
from arifosmcp.runtime import phoenix_janitor, scar_decision_receipt
from arifosmcp.runtime.rest_routes import vault_verify
from arifosmcp.tools import hib_gate, memory


def test_option_c_999_verify_exposes_file_population_and_writer_posture(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv("ARIFOS_VAULT_HMAC_KEY", "test-isolated-ephemeral-hmac-key-optc")
    monkeypatch.setenv("ARIFOS_VAULT_SIG_ENFORCE", "1")
    vdir = tmp_path / "vault999"
    vdir.mkdir()

    # 2 valid canonical F004 rows (signed + adjudicated SEAL)
    for i in range(2):
        r = cvc.append_receipt(
            actor_id="arifos",
            session_id=f"s-optc-{i}",
            operation_id=f"op-optc-{i}",
            tool_name="judge",
            verdict="SEAL",
            vault_dir=vdir,
        )
        assert r.ok

    # Append 2 unsigned Node seal_chain.js rows after canonical tail
    chain_p = vdir / cvc.CHAIN_FILENAME
    with open(chain_p, "a", encoding="utf-8") as fh:
        for seq in (148, 149):
            fh.write(
                json.dumps(
                    {
                        "seq": seq,
                        "prev_hash": "sha256:fake",
                        "this_hash": f"sha256:node{seq}",
                        "epoch": "2026-12-13T23:16:02Z",
                        "actor": "qwen-code/FI-003",
                        "verdict": "SESSION_RECEIPT",
                        "actor_source": "self_report",
                        "kernel_verdict": "UNKNOWN",
                        "seal_version": 2,
                        "event_type": "a2a.general",
                        "signature": None,
                    }
                )
                + "\n"
            )

    monkeypatch.setattr(vault_verify, "VAULT_DIR", vdir)
    proof = vault_verify.get_vault_proof()

    assert proof["verification_state"] == "PARTIAL"
    pop = proof["file_population"]
    assert pop["total_lines"] == 4
    assert pop["canonical_f004_entries"] == 2
    assert pop["post_canonical_noncanonical"] == 2
    assert pop["unsigned_rows"] == 2
    assert pop["admissible_signed_adjudicated"] == 2
    assert pop["unadjudicated_or_unsigned"] == 2

    wp = proof["writer_posture"]
    assert wp["mixed_writers_detected"] is True
    assert wp["canonical_admission_policy"] == "signed_and_adjudicated_only"
    assert wp["scope_verified"] == "canonical_f004_only"
    assert any("unadmitted_post_canonical_rows" in r for r in proof["violation_reasons"])


def test_p3_seal_c_proposal_persists_phoenix_cooling_warrant(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(memory, "_SEAL_C_PROPOSAL_DIR", str(tmp_path))
    pid = memory._seal_c_buffer_proposal(
        mode="store",
        actor_id="fi-009",
        session_id="SEAL-test",
        content="Never trust unverified caches",
        query=None,
        tags=["p3", "warrant"],
        tier="canon",
    )
    saved = json.loads((tmp_path / f"{pid}.json").read_text(encoding="utf-8"))
    assert saved["proposal_id"] == pid
    assert saved["phoenix_id"].startswith("phx-")
    assert saved["phoenix_state"] == "candidate"
    # Valid ISO timestamp for cooldown expiry
    datetime.fromisoformat(saved["phoenix_cooldown_expiry"].replace("Z", "+00:00"))
    assert saved["phoenix_psi_utility"] == 0
    assert isinstance(saved["phoenix_tri_witness"], dict)
    assert saved["phoenix_anti_hantu_flag"] is False
    assert saved["phoenix_explicit_veto"] is False
    assert saved["phoenix_position_debt"] == 0

    # Round-trip directly into phoenix_janitor.payload_to_entry()
    entry = phoenix_janitor.payload_to_entry(saved)
    assert entry is not None
    assert entry["phoenix_id"] == saved["phoenix_id"]
    assert entry["state"] == "candidate"
    assert entry["explicit_veto"] is False
    assert entry["position_debt"] == 0


def test_p5_hib_precheck_preserves_verdict_and_changes_scar_decision(monkeypatch):
    class _FakePoints:
        def __init__(self, pts):
            self.points = pts

    class _FakeClient:
        def __init__(self, pts):
            self._pts = pts

        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name="arifos_precedent")])

        def query_points(self, **kwargs):
            return _FakePoints(self._pts)

    pt = SimpleNamespace(
        id="scar-hold-1",
        score=0.98,
        payload={
            "entry_id": "scar-hold-1",
            "payload_summary": "Never bypass F13 sovereign gate",
            "blast_radius": "L2_SYSTEM",
            "verdict": "HOLD",
            "session_id": "sess-0",
            "timestamp": "2026-12-14T00:00:00Z",
        },
    )

    import arifosmcp.intelligence.embeddings as emb_mod

    async def _fake_embed(text: str, *, dim: int = 1024, **kwargs):
        return [0.1] * dim

    monkeypatch.setattr(emb_mod, "embed", _fake_embed)
    monkeypatch.setattr(hib_gate, "_get_qdrant", lambda: _FakeClient([pt]))

    res = hib_gate.hib_precheck("bypass F13 sovereign gate", blast_radius="L2_SYSTEM")
    assert res["block_precedent"] is True
    assert res["matched_rules"][0]["verdict"] == "HOLD"

    baseline = scar_decision_receipt.build_candidate(
        verdict_intent="PROPOSED",
        candidate="bypass F13 sovereign gate",
        blast_radius="L2_SYSTEM",
    )
    post = scar_decision_receipt.apply_scars(baseline, res["matched_rules"])
    effect = scar_decision_receipt.derive_effect(baseline, post)
    assert effect == "VERDICT_CHANGED"
    assert post["verdict_intent"] == "HOLD"
    assert len(post["constraints"]) == 1
    assert post["constraints"][0].startswith("SCAR:")
    assert len(post["scars_consulted"]) == 1

    # Negative control: empty precedent match -> NONE_ADVISORY
    monkeypatch.setattr(hib_gate, "_get_qdrant", lambda: _FakeClient([]))
    res_empty = hib_gate.hib_precheck("benign action", blast_radius="L2_SYSTEM")
    assert res_empty["matched_rules"] == []
    post_empty = scar_decision_receipt.apply_scars(baseline, res_empty["matched_rules"])
    effect_empty = scar_decision_receipt.derive_effect(baseline, post_empty)
    assert effect_empty == "NONE_ADVISORY"
    assert post_empty["verdict_intent"] == "PROPOSED"


def test_p5_embed_ollama_uses_api_embed_and_falls_back_to_prompt(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class _FakeClient:
        def __init__(self, mode: str):
            self.mode = mode

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict):
            calls.append((url, json))
            if self.mode == "modern" and url.endswith("/api/embed"):
                return _FakeResp(200, {"embeddings": [[0.25, 0.75]]})
            if self.mode == "legacy404" and url.endswith("/api/embed"):
                return _FakeResp(404, {})
            if self.mode == "legacy404" and url.endswith("/api/embeddings"):
                return _FakeResp(200, {"embedding": [0.5, 0.5]})
            return _FakeResp(500, {})

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient("modern"))
    vecs = asyncio.run(embeddings.embed_ollama(["hello"], model="qwen3:0.6b"))
    assert vecs == [[0.25, 0.75]]
    assert calls[-1][0].endswith("/api/embed")
    assert calls[-1][1] == {"model": "qwen3:0.6b", "input": "hello"}

    calls.clear()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient("legacy404"))
    vecs_legacy = asyncio.run(embeddings.embed_ollama(["hello"], model="qwen3:0.6b"))
    assert vecs_legacy == [[0.5, 0.5]]
    assert calls[0][0].endswith("/api/embed")
    assert calls[1][0].endswith("/api/embeddings")
    assert calls[1][1] == {"model": "qwen3:0.6b", "prompt": "hello"}
