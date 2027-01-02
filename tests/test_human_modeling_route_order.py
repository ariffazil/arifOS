"""Human-modeling intents must route WELL (scope) before HERMES (narrative).

Plan mcp-human-modeling-distill-v0.1, arifOS step 2: these tests are written to
FAIL on main (before-FAIL evidence, Rule B). Step 3/4 make them pass.

Probe (step 1, 2026-12-31): arif_route returns a plan only; it does not run the
stages or pass data between them. So ordering AND the declared hand-off contract
must live in the plan itself.
"""
import pytest

from arifosmcp.mission_router import classify_mission, plan_to_dict

HUMAN_INTENTS = [
    "The director felt ashamed after signing the report",
    "Saya rasa malu",
    "analyse the CEO's shadow and motives",
    "baca maruah dan budi pengarah ini",
    "human modeling of the chairman",
]


def _stages(intent):
    return plan_to_dict(classify_mission(intent))["pipeline"]


def _first(stages, organ):
    return next((s for s in stages if s["organ"] == organ), None)


@pytest.mark.parametrize("intent", HUMAN_INTENTS)
def test_well_scope_stage_exists(intent):
    well = _first(_stages(intent), "WELL")
    assert well is not None, "no WELL stage before narrative"
    assert "well_guard_dignity" in well["tools_hint"]


@pytest.mark.parametrize("intent", HUMAN_INTENTS)
def test_well_runs_before_hermes_not_in_parallel(intent):
    st = _stages(intent)
    well, herm = _first(st, "WELL"), _first(st, "HERMES")
    assert well and herm
    assert well["stage"] < herm["stage"]
    assert herm["can_parallel"] is False, "HERMES must wait for the WELL scope"


@pytest.mark.parametrize("intent", HUMAN_INTENTS)
def test_hermes_declares_well_scope_handoff(intent):
    herm = _first(_stages(intent), "HERMES")
    handoff = (herm or {}).get("inputs_from", {})
    assert handoff.get("well_scope") == "WELL.well_guard_dignity.human_modeling_scope"
    assert handoff.get("source_language_terms") == "WELL.human_modeling_scope.source_language_terms"


def test_non_human_intent_keeps_its_mission():
    """Regression guard: the fix must not pull earth/finance intents into the human lane."""
    plan = classify_mission("check seismic data freshness for the basin")
    assert plan.mission.value == "investigate"
    assert "GEOX" in [s.organ for s in plan.organ_pipeline]
    assert _first(plan_to_dict(plan)["pipeline"], "HERMES") is None
