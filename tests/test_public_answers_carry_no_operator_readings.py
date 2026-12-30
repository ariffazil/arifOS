"""`arifos://reality/state` is readable without a login. The operator's readings must not be.

Method: ask the same question under two opposite made-up states. A different answer
depends on the operator, even when it repeats no reading. The honest labels that F13
ordered on 2026-10-14 (test mock, stale) must survive.
"""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastmcp import Client, FastMCP

import arifosmcp.resources.reality_state as record
import arifosmcp.tools.forge as forge_mod
import arifosmcp.tools.judge as judge_mod

URI = "arifos://reality/state"


def _state(good: bool, *, hours_old: float = 0, **extra) -> dict:
    stamp = (datetime.now(UTC) - timedelta(hours=hours_old)).isoformat()
    word = "MARKGOOD" if good else "MARKBAD"
    return {
        "timestamp": stamp,
        "environment": "PROD",
        "freshness": "FRESH",
        "truth_status": "OPERATOR_VERBAL",
        "well_score": 93.71 if good else 21.93,
        "floors_violated": [] if good else ["W1_SLEEP", "W5_COGNITIVE_ENTROPY"],
        "metrics": {
            "cognitive": {"clarity": 9.41 if good else 2.31},
            "sleep": {"last_night_hours": 8.23 if good else 3.13},
        },
        "human_checkin": {"note": word},
        "a_field_well_adds_later": word,
        **extra,
    }


@pytest.fixture
def read_human_layer(monkeypatch, tmp_path):
    """Read the record the way any client does and return its human layer."""
    path = tmp_path / "state.json"
    monkeypatch.setattr(
        record,
        "_probe_biological",
        functools.partial(record._probe_biological, candidates=[str(path)]),
    )
    server = FastMCP("test")
    record.register_reality_state(server)

    async def read() -> str:
        async with Client(server) as client:
            return "".join(part.text for part in await client.read_resource(URI))

    def go(state: dict) -> dict:
        path.write_text(json.dumps(state), encoding="utf-8")
        text = asyncio.run(read())
        assert "MARKGOOD" not in text and "MARKBAD" not in text
        layer = json.loads(text)["layers"]["biological"]
        layer.pop("timestamp")
        return layer

    return go


def test_the_record_is_the_same_whatever_state_the_operator_is_in(read_human_layer):
    rested, exhausted = read_human_layer(_state(True)), read_human_layer(_state(False))
    assert rested == exhausted
    assert set(rested["well_state"]["data"]) == {"environment", "freshness"}
    assert rested["well_state"]["epistemic"] == "OBSERVED"
    assert rested["well_state"]["readings"].startswith("WITHHELD")
    assert rested["degraded"] is False


def test_the_readings_are_really_there_to_withhold(read_human_layer, tmp_path):
    """Control: without this, an empty state file would pass the test above."""
    read_human_layer(_state(False))
    inside = record._probe_biological()["well_state"]["data"]
    assert inside["well_score"] == 21.93
    assert inside["human_checkin"]["note"] == "MARKBAD"


def test_a_test_mock_is_still_called_a_mock(read_human_layer):
    layer = read_human_layer(_state(True, environment="TEST"))
    assert layer["well_state"]["epistemic"] == "DECLARED_TEST_MOCK"
    assert "mock_warning" in layer["well_state"]
    assert layer["degraded"] is True


def test_an_old_state_is_called_stale_but_not_how_old(read_human_layer):
    layer = read_human_layer(_state(True, hours_old=72))
    assert layer["well_state"]["data_freshness"] == "STALE"
    # WELL's own claim stays next to the kernel's label: two values, both shown.
    assert layer["well_state"]["data"]["freshness"] == "FRESH"
    assert "data_age_hours" not in layer["well_state"]


def test_a_claim_that_is_not_a_plain_label_is_withheld(read_human_layer):
    layer = read_human_layer(_state(True, freshness={"note": "MARKGOOD"}))
    assert set(layer["well_state"]["data"]) == {"environment"}


def test_forge_names_the_operator_gate_not_the_reading(monkeypatch):
    reading = {"clarity": 2.31, "has_telemetry": True, "well_score": 21.93}
    monkeypatch.setattr(judge_mod, "_read_well_substrate", lambda: reading)
    reply = asyncio.run(
        forge_mod.arif_forge(
            mode="query",  # the one mode that is open far enough to reach this gate
            query="x",
            session_id="test",
            actor_id="tester",
            judge_state_hash="0" * 64,
            action_tier="sovereign",
        )
    )
    text = json.dumps(reply.model_dump(mode="json"), default=str)
    assert "SOVEREIGN_BLOCKED" in text and "OPERATOR_GATE" in text
    assert "2.31" not in text and "21.93" not in text and "clarity" not in text
