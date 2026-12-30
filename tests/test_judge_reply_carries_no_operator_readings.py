"""A judge reply goes to whoever called. The operator's own readings must not.

The judge reads the operator's readiness to gate elevated tiers. That reading is
for the gate, not for the caller, so no reply may repeat a value, a field or how
old it is. The gates themselves must keep working exactly as before.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

import arifosmcp.tools.judge as judge_mod

CLAIM = "The deployed commit equals main. Read-only claim check; no mutation is requested."
FIELDS = {
    "well_substrate",
    "well_score",
    "human_ready",
    "coupled_verdict",
    "active_violations",
    "has_telemetry",
    "clarity",
    "clarity_at_receipt",
}


def _find(obj, key):
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for value in obj.values():
            found = _find(value, key)
            if found:
                return found
    return None


def _keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _keys(value)


def _assert_clean(reply, *markers):
    data = reply.model_dump(mode="json") if hasattr(reply, "model_dump") else reply
    text = json.dumps(data, default=str)
    assert [m for m in markers if str(m) in text] == []
    assert FIELDS & set(_keys(data)) == set()
    assert re.search(r"hours old|\bage=\d", text) is None
    return data


@pytest.fixture
def readings(monkeypatch, tmp_path):
    """Give the judge an operator state whose values cannot occur by chance."""
    import arifosmcp.core.constitution_kernel as constitution_kernel
    import arifosmcp.runtime.substrate_health as substrate_health

    monkeypatch.setattr(substrate_health, "degraded_dominance_gate", lambda: (False, "", {}))
    monkeypatch.setattr(constitution_kernel, "_well_os1_covered", lambda _state: (True, []))
    path = tmp_path / "state.json"
    monkeypatch.setattr(judge_mod, "_WELL_STATE_CANDIDATES", [path])
    monkeypatch.setattr(judge_mod, "_WELL_INTERNAL_URLS", [])

    def write(*, score=71.37, clarity=6.73, violated=("MARKER_FLOOR",), hours_old=0):
        stamp = (datetime.now(UTC) - timedelta(hours=hours_old)).isoformat()
        path.write_text(
            json.dumps(
                {
                    "well_score": score,
                    "truth_status": "OPERATOR_REPORTED",
                    "floors_violated": list(violated),
                    "metrics": {"cognitive": {"clarity": clarity}, "sleep": {"last": 5.91}},
                    "timestamp": stamp,
                }
            )
        )
        packet = judge_mod._read_well_substrate()
        assert packet["well_score"] == score and packet["clarity"] == clarity
        return (score, clarity, 5.91, *violated)

    return write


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


def _elevated():
    """The cascade and lease an elevated request needs to reach the operator gate."""
    step = {"effect": "service reload", "affected_party": "service users"}
    return {
        "observation": "live health probe",
        "causal_cascade": {
            "steps": [
                {"step": n, "severity": "LOW", "reversible": True, **step} for n in (1, 2, 3)
            ],
            "recovery_path": "reinstall the previous commit",
            "reversibility": "PARTIAL",
            "omission_consequence": "drift remains",
            "blast_radius": "service",
        },
        "consent_lease": {
            "purpose": "deploy a patch",
            "scope": ["actuate"],
            "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            "revocable": True,
            "revocation_propagation": "ALL_DERIVED",
            "granted_by": "F13",
        },
    }


async def _judge(session, evidence=None, **extra):
    evidence = evidence or {"items": [{"fact": "x", "source": "GET http://example/health"}]}
    return await judge_mod.arif_judge(candidate=CLAIM, evidence=evidence, **session, **extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("hours_old", [0, 61])
async def test_finished_judgment(readings, session, hours_old):
    markers = readings(hours_old=hours_old)
    data = _assert_clean(await _judge(session), *markers)
    assert data["meta"]["llm_consulted"] is False  # it ran to the end, not to an early gate
    assert "well_gate" not in data["meta"]  # the hint alone says how the operator is


@pytest.mark.asyncio
async def test_only_a_verified_agent_is_told_to_ask_arif(readings, session, monkeypatch):
    import arifosmcp.runtime.act_token as act_token

    resolve = act_token.resolve_standing

    def verified(**kwargs):
        standing = resolve(**kwargs)
        standing.actor_verified = True
        return standing

    markers = readings()
    monkeypatch.setattr(act_token, "resolve_standing", verified)
    data = _assert_clean(await _judge(session), *markers)
    assert data["meta"]["well_gate"] == "ARIF confirmation advised. Verdict stands."


@pytest.mark.asyncio
async def test_call_without_a_session(readings):
    markers = readings(hours_old=61)
    _assert_clean(await judge_mod.arif_judge(candidate=CLAIM, evidence={"items": [1]}), *markers)


@pytest.mark.asyncio
async def test_elevated_tier_is_still_held_without_saying_what_was_read(readings, session):
    markers = readings(clarity=3.29)
    reply = await _judge(session, _elevated(), action_tier="sovereign")
    data = _assert_clean(reply, *markers)
    assert data["verdict"] == "HOLD"
    assert data["meta"]["well_gate"] == "SOVEREIGN_BLOCKED"


@pytest.mark.asyncio
async def test_a_receipt_still_passes_the_gate_but_does_not_reveal_the_reading(readings, session):
    markers = readings(clarity=3.29)
    reply = await _judge(
        session, _elevated(), action_tier="sovereign", sovereign_receipt="test receipt"
    )
    data = _assert_clean(reply, *markers)
    assert data["meta"].get("well_gate") != "SOVEREIGN_BLOCKED"
    assert data["meta"]["f13_operator_gate_waiver"]["override"] == "F13_SOVEREIGN_CONFIRMED"


@pytest.mark.asyncio
async def test_a_somatic_block_does_not_carry_the_readings(readings, session, monkeypatch):
    markers = readings()
    critical = judge_mod.SomaticState.CRITICAL
    monkeypatch.setattr(judge_mod, "classify_somatic_state", lambda _sample: critical)
    data = _assert_clean(await _judge(session), *markers)
    assert data["meta"]["somatic_gate"] == "SOMATIC_BLOCKED"
