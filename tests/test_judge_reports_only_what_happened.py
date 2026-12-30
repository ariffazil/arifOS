"""The judge's reply must not describe things that did not happen.

Failures this pins, all seen in live replies on b4d5a1e:
  * ``llm_consulted: true`` with no model call anywhere on the path;
  * an invented human "888_HOLD" that wins every judgment, then counts as one
    witness in the sealed receipt;
  * all ten floors listed as failed when the evaluator failed only L02;
  * ``epistemic_state: SUPPORTED`` with nothing saying it was never checked.
"""

from __future__ import annotations

import json

import pytest

import arifosmcp.tools.judge as judge_mod
from arifosmcp.runtime import llm_client
from arifosmcp.runtime import tools as runtime_tools

CLAIM = "The deployed commit equals main. Read-only claim check; no mutation is requested."


def _evidence():
    return {"items": [{"fact": "x", "source": "GET http://example/health"}]}


def _find(obj, key):
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for value in obj.values():
            found = _find(value, key)
            if found:
                return found
    return None


@pytest.fixture(autouse=True)
def full_path(monkeypatch):
    """Report the substrate and operator gates healthy, as in production.

    Without this the judge stops at those gates on any machine that has no
    federation next to it, and the test never reaches the floors.
    """
    import arifosmcp.core.constitution_kernel as constitution_kernel
    import arifosmcp.runtime.substrate_health as substrate_health

    monkeypatch.setattr(substrate_health, "degraded_dominance_gate", lambda: (False, "", {}))
    monkeypatch.setattr(constitution_kernel, "_well_os1_covered", lambda _state: (True, []))


@pytest.fixture
def session():
    from arifosmcp.tools.session import arif_init

    opened = arif_init(mode="light", actor_id="regression-probe", intent="isolated regression")
    data = opened.model_dump() if hasattr(opened, "model_dump") else opened
    return {
        "session_id": _find(data, "session_id"),
        "session_token": _find(data, "session_token"),
        "actor_id": "regression-probe",
    }


@pytest.mark.asyncio
async def test_no_model_is_called_and_the_reply_says_so(session, monkeypatch):
    called: list[str] = []
    for name in dir(llm_client):
        if name.startswith(("call_", "_call_")) and callable(getattr(llm_client, name)):
            monkeypatch.setattr(llm_client, name, lambda *a, _n=name, **k: called.append(_n))
    out = await judge_mod.arif_judge(candidate=CLAIM, evidence=_evidence(), **session)
    assert called == []
    assert out.meta["llm_consulted"] is False


@pytest.mark.asyncio
async def test_no_human_verdict_is_invented(session):
    out = await judge_mod.arif_judge(candidate=CLAIM, evidence=_evidence(), **session)
    assert out.meta["conflict_resolution"] == {
        "conflict_resolved": False,
        "conflict_resolution": "none",
    }


@pytest.mark.asyncio
async def test_a_sealed_receipt_claims_no_witness(session, monkeypatch):
    import arifosmcp.tools.vault as vault_mod

    minted: list[dict] = []

    class Receipt:
        receipt_id = receipt_hash = "test"

    async def seal(*_args, **_kwargs):
        return {"status": "OK"}

    async def approves(**_kwargs):
        return {"status": "OK", "verdict": "SEAL", "reasons": ["test"], "meta": {}}

    monkeypatch.setattr(runtime_tools, "_arif_judge_deliberate_tool", approves)
    monkeypatch.setattr(vault_mod, "arif_seal", seal)
    monkeypatch.setattr(
        judge_mod, "create_and_seal_receipt", lambda **kw: minted.append(kw) or Receipt()
    )
    await judge_mod.arif_judge(
        candidate="Read the health endpoint and report the status.",
        evidence=_evidence(),
        vault_entry_id="test-entry",
        **session,
    )
    assert [r["witness_count"] for r in minted] == [0]
    assert minted[0]["conflict_resolved"] is False


@pytest.mark.asyncio
async def test_supported_says_it_was_not_checked(session):
    out = await judge_mod.arif_judge(
        candidate="The Moon is made of green cheese. Read-only claim check.",
        evidence=_evidence(),
        claim_class="MEASURED",
        **session,
    )
    plane = out.meta["four_plane"]
    assert plane["epistemic_state"] == "SUPPORTED"  # unchanged: attached, not verified
    assert plane["epistemic_basis"] == "CALLER_SUPPLIED_NOT_COMPARED_WITH_CLAIM"


@pytest.mark.asyncio
async def test_public_reply_lists_only_the_floors_that_failed():
    from arifosmcp.server import mcp

    def payload(reply):
        return getattr(reply, "structured_content", None) or json.loads(reply.content[0].text)

    opened = payload(
        await mcp.call_tool("arif_init", {"mode": "init", "actor_id": "probe", "intent": "t"})
    )
    reply = payload(
        await mcp.call_tool(
            "arif_judge",
            {
                "candidate": CLAIM,
                "evidence": _evidence(),
                "session_id": _find(opened, "session_id"),
                "actor_id": "probe",
                "claim_class": "MEASURED",
            },
        )
    )
    check = reply["constitutional_check"]
    printed = {r[:3] for r in reply["reasons"] if r[:2] in ("L0", "L1")}
    assert len(printed) == 10  # every floor prints a line, passed or not
    assert reply["result"]["violated_laws"] == ["L02", "L03"]
    assert check["failed_floors"] == ["L02", "L03"]
    assert check["floor_passed"] is False
    assert check["hold_required"] is True  # still conservative
