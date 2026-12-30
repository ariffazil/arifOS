"""A judgment that did not finish must not come back as a verdict.

Failure this pins: on LATENCY_TIMEOUT the judge said "NO VERDICT RENDERED" and set
HOLD, then the keyword classifier in ``_echo_standing`` overwrote it. A read-only
sentence became SEAL and one containing "deploy" became SABAR / PARTIAL_PROCEED,
with ``epistemic_state: SUPPORTED``.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

import arifosmcp.tools.judge as judge_mod
from arifosmcp.runtime import tools as runtime_tools
from arifosmcp.tools.session import arif_init

READ_ONLY = " Read-only claim check; no mutation is requested."
CANDIDATES = {
    "nonsense": "The Moon is made of green cheese and 2+2=5." + READ_ONLY,
    "plain_read": "Read the health endpoint and report the status.",
    "mentions_deploy": "The deployed commit equals main." + READ_ONLY,
    "prepare": "Prepare a test plan.",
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
    opened = arif_init(mode="light", actor_id="regression-probe", intent="isolated regression")
    data = opened.model_dump() if hasattr(opened, "model_dump") else opened
    return {
        "session_id": _find(data, "session_id"),
        "session_token": _find(data, "session_token"),
        "actor_id": "regression-probe",
    }


@pytest.fixture
def short_budget(monkeypatch):
    """Same code path as production, 100 ms instead of 8 s."""
    klass = judge_mod.JUDGE_DEFAULT_LATENCY_CLASS
    budget = dataclasses.replace(judge_mod.LATENCY_BUDGETS[klass], max_latency_ms=100)
    monkeypatch.setitem(judge_mod.LATENCY_BUDGETS, klass, budget)


def _judge(text, session):
    # The judge writes into the evidence it is given, so every call gets its own.
    return judge_mod.arif_judge(
        candidate=text,
        evidence={"items": [{"fact": "x", "source": "GET http://example/health"}]},
        claim_class="MEASURED",
        **session,
    )


def _verdict(out) -> str:
    return str(getattr(out.verdict, "value", out.verdict))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CANDIDATES))
async def test_timeout_is_a_classified_hold(name, session, short_budget, monkeypatch):
    async def stalls(**_kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(runtime_tools, "_arif_judge_deliberate_tool", stalls)
    out = await _judge(CANDIDATES[name], session)

    assert _verdict(out) == "HOLD"
    assert out.meta["judgment_completed"] is False
    assert out.meta["hold_cause"] == "TIMEOUT"
    assert out.meta["retryable"] is True
    assert out.meta["four_plane"]["epistemic_state"] == "INSUFFICIENT"
    assert any("NO VERDICT RENDERED" in r for r in out.reasons)


@pytest.mark.asyncio
async def test_deadline_reaches_the_deliberation(session, short_budget, monkeypatch):
    """The abandoned work is cancelled, not left running behind the reply."""
    cancelled = asyncio.Event()

    async def stalls(**_kwargs):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(runtime_tools, "_arif_judge_deliberate_tool", stalls)
    await _judge(CANDIDATES["plain_read"], session)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_retry_after_a_timeout_starts_clean(session, monkeypatch):
    healthy = runtime_tools._arif_judge_deliberate_tool
    before = await _judge(CANDIDATES["plain_read"], session)

    async def stalls(**_kwargs):
        await asyncio.sleep(30)

    klass = judge_mod.JUDGE_DEFAULT_LATENCY_CLASS
    full = judge_mod.LATENCY_BUDGETS[klass]
    monkeypatch.setitem(
        judge_mod.LATENCY_BUDGETS, klass, dataclasses.replace(full, max_latency_ms=100)
    )
    monkeypatch.setattr(runtime_tools, "_arif_judge_deliberate_tool", stalls)
    assert _verdict(await _judge(CANDIDATES["plain_read"], session)) == "HOLD"

    monkeypatch.setitem(judge_mod.LATENCY_BUDGETS, klass, full)
    monkeypatch.setattr(runtime_tools, "_arif_judge_deliberate_tool", healthy)
    after = await _judge(CANDIDATES["plain_read"], session)
    assert _verdict(after) == _verdict(before)
    assert "judgment_completed" not in after.meta


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "expected"),
    [("plain_read", "SEAL"), ("mentions_deploy", "SABAR"), ("prepare", "SABAR")],
)
async def test_finished_judgments_are_unchanged(name, expected, session):
    """Characterises b4d5a1e: this fix may only touch judgments that did not finish."""
    out = await _judge(CANDIDATES[name], session)
    assert _verdict(out) == expected
    assert out.meta["within_budget"] is True
