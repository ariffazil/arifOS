"""arif_route(mode="status") — organ state with no intent (F13 2026-12-11).

A status probe is a read, not a route. Before this, the input contract
demanded an intent for every arif_route call, so mode=status without one was
refused with MISSING_REQUIRED_INPUT.

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

import json

from arifosmcp.runtime.input_contract import enforce
from arifosmcp.tools.kernel_canonical import arif_route


def test_contract_lets_status_through_without_intent():
    assert enforce("arif_route", {"mode": "status"}) is None
    assert enforce("arif_route", {"mode": "status", "intent": "site health"}) is None


def test_contract_still_demands_an_intent_for_a_route():
    assert enforce("arif_route", {}) is not None
    assert enforce("arif_route", {"mode": "route"}) is not None
    assert enforce("arif_route", {"mode": "route", "intent": "x"}) is None


def test_status_answers_with_no_intent():
    res = arif_route(mode="status", actor_id="kimi-code/FI-008")
    assert res["status"] == "OK"
    result = res["result"]
    assert result["mode"] == "status"
    assert result["liveness"] == "MEASURED"
    assert result["organs_total"] == len(result["organs"]) >= 1
    for entry in result["organs"].values():
        assert entry["alive"] in (True, False, None)
        assert entry["detail"]
        assert isinstance(entry["port"], int)


def test_status_never_reports_an_unreachable_port_as_alive():
    res = arif_route(mode="status", actor_id="kimi-code/FI-008")
    for entry in res["result"]["organs"].values():
        if entry["detail"].startswith("unreachable"):
            assert entry["alive"] is False


def test_status_scopes_to_one_registered_organ():
    res = arif_route(mode="status", organ="arifos", actor_id="kimi-code/FI-008")
    assert res["status"] == "OK"
    assert list(res["result"]["organs"]) == ["arifos"]


def test_status_rejects_an_unregistered_organ():
    res = arif_route(mode="status", organ="no-such-organ", actor_id="kimi-code/FI-008")
    assert res["status"] == "HOLD"
    assert "UNKNOWN_ORGAN" in json.dumps(res)


def test_route_mode_still_classifies_an_intent():
    res = arif_route(intent="interpret this seismic section", actor_id="kimi-code/FI-008")
    assert res["status"] == "OK"
    assert "organs" not in res["result"]
    assert res["result"]["organ"]
