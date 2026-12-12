import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from arifosmcp.hexagon.memory.constitutional_memory import (
    ConstitutionalMemoryStore,
    MemoryEntry,
)
from arifosmcp.runtime.tools import _arif_report, _get_affordance_contract


def test_read_only_affordance_contracts_not_irreversible():
    for mode in ("audit", "ledger", "verify", "verify_chain", "dry_run", "status"):
        c = _get_affordance_contract("arif_seal", mode=mode)
        assert c["action_class"] == "OBSERVE"
        assert c["irreversible"] is False
        assert c["expected_blast_radius"] == "LOW"

    for mode in ("inbox", "stats"):
        c = _get_affordance_contract("arif_report", mode=mode)
        assert c["action_class"] == "OBSERVE"
        assert c["irreversible"] is False
        assert c["expected_blast_radius"] == "LOW"


def test_arif_seal_audit_no_sacred_write_and_readonly_blast_radius():
    from arifosmcp.tools import vault as vault_mod

    store_calls = []
    with (
        patch("arifosmcp.runtime.session_auth.validate_session", return_value={"valid": True, "actor_id": "tester", "authority": "OBSERVE_ONLY"}),
        patch.object(vault_mod, "_arif_vault_seal", return_value={
            "mode": "audit",
            "status": "OK",
            "chain_ok": True,
            "entry_id": "",
            "created_at": "",
            "note": "read-only audit",
        }),
        patch("arifosmcp.runtime.memory_store.store_v2", side_effect=lambda *a, **kw: store_calls.append(a)),
    ):
        out = asyncio.run(vault_mod.arif_seal(mode="audit", payload="test", actor_id="tester", session_id="s-1"))
    out_dict = out.model_dump() if hasattr(out, "model_dump") else dict(out)
    assert store_calls == [], "audit mode must never auto-index into sacred tier"
    assert out_dict.get("blast_radius") == "L0_READ_ONLY"


def test_arif_report_resolves_bound_session_actor():
    from arifosmcp.runtime import tools as tools_mod

    captured = {}

    def fake_rl_report(**kwargs):
        captured.update(kwargs)
        return {"status": "ok", "report_id": "rep-test", "sender": kwargs.get("server_actor")}

    with (
        patch.object(tools_mod, "_caller_actor", return_value="anonymous"),
        patch.object(tools_mod, "_caller_verified", return_value=False),
        patch.object(tools_mod._SESSIONS, "get", return_value={"actor_id": "fi-009", "actor_verified": False}),
        patch("arifosmcp.runtime.report_lane.report", side_effect=fake_rl_report),
    ):
        res = asyncio.run(_arif_report(mode="report", subject="test", body="hello", session_id="SEAL-test"))
    assert captured.get("server_actor") == "fi-009"
    assert captured.get("verified_actor") is False
    assert res["result"]["sender"] == "fi-009"


def test_memory_entry_preserves_stored_timestamp_and_provenance():
    e_empty = MemoryEntry(content="hello")
    assert e_empty.to_dict()["created_at"] is None
    assert e_empty.to_dict()["authority_state"] == "UNKNOWN"

    fake_point = SimpleNamespace(
        id="pt-1",
        score=0.91,
        payload={
            "content": "Scar record",
            "created_at": "2026-10-01T12:00:00+00:00",
            "source": "vault999_scar",
            "actor_id": "fi-009",
            "tier": "sacred",
            "provenance": "sealed",
        },
    )
    fake_client = SimpleNamespace(
        query_points=lambda **kw: SimpleNamespace(points=[fake_point])
    )
    store = ConstitutionalMemoryStore.__new__(ConstitutionalMemoryStore)
    store.initialized = True
    with (
        patch("arifosmcp.hexagon.memory.constitutional_memory._get_qdrant_client", return_value=fake_client),
        patch("arifosmcp.hexagon.memory.constitutional_memory._generate_embedding", return_value=[0.1, 0.2]),
    ):
        entries = asyncio.run(store.vector_query("scar"))
    assert len(entries) == 1
    d = entries[0].to_dict()
    assert d["created_at"] == "2026-10-01T12:00:00+00:00"
    assert d["source"] == "vault999_scar"
    assert d["source_agent"] == "fi-009"
    assert d["authority_state"] == "CANON"
