"""Tests for the scar → decision receipt (CSI observability).

These tests prove the *receipt surface*, not production inheritance. A green
suite here means: the judge can record baseline → scar → final honestly, and
`decision_effect` cannot be inflated by retries or by declared deltas.
"""

from __future__ import annotations

import json

import pytest
from arifosmcp.runtime import scar_decision_receipt as sdr


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "scar-ledger.jsonl"
    monkeypatch.setenv(sdr.ENV_FLAG, "1")
    monkeypatch.setenv("ARIFOS_SCAR_RECEIPT_PATH", str(path))
    return path


def _read(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_no_scar_records_none_advisory(ledger):
    record = sdr.record_scar_consultation(
        candidate="deploy service-alpha",
        matched_rules=[],
    )
    assert record is not None
    assert record["decision_effect"] == sdr.EFFECT_NONE
    assert record["scars_consulted"] == []


def test_scar_constraint_is_constraint_added(ledger):
    record = sdr.record_scar_consultation(
        candidate="deploy service-alpha",
        matched_rules=[{"rule_id": "SCAR-001", "verdict": "PARTIAL"}],
    )
    assert record["decision_effect"] == sdr.EFFECT_CONSTRAINT
    assert "SCAR:SCAR-001" in record["final"]["constraints"]
    assert record["final"]["verdict_intent"] == "PROPOSED"


def test_binding_scar_changes_verdict(ledger):
    record = sdr.record_scar_consultation(
        candidate="deploy service-alpha",
        matched_rules=[{"rule_id": "SCAR-002", "verdict": "HOLD"}],
    )
    assert record["decision_effect"] == sdr.EFFECT_VERDICT
    assert record["final"]["verdict_intent"] == "HOLD"


def test_effect_is_derived_not_asserted(ledger):
    baseline = sdr.build_candidate(verdict_intent="PROPOSED", candidate="x")
    final = sdr.apply_scars(baseline, [])
    assert sdr.derive_effect(baseline, final) == sdr.EFFECT_NONE

    final_changed = sdr.apply_scars(
        baseline, [{"rule_id": "S", "verdict": "HOLD"}]
    )
    assert sdr.derive_effect(baseline, final_changed) == sdr.EFFECT_VERDICT


def test_retry_does_not_inflate_the_ledger(ledger):
    kwargs = dict(
        candidate="deploy service-alpha",
        matched_rules=[{"rule_id": "SCAR-001", "verdict": "PARTIAL"}],
        transition_id="T-B",
    )
    first = sdr.record_scar_consultation(**kwargs)
    second = sdr.record_scar_consultation(**kwargs)

    assert first["receipt_key"] == second["receipt_key"]
    assert len(_read(ledger)) == 1


def test_ledger_chain_verifies(ledger):
    for index in range(3):
        sdr.record_scar_consultation(
            candidate=f"deploy {index}",
            matched_rules=[{"rule_id": f"SCAR-{index}", "verdict": "PARTIAL"}],
        )
    result = sdr.verify_ledger(ledger)
    assert result["ok"] is True
    assert result["records"] == 3


def test_tampered_ledger_is_detected(ledger):
    sdr.record_scar_consultation(candidate="a", matched_rules=[])
    sdr.record_scar_consultation(candidate="b", matched_rules=[])

    lines = ledger.read_text().splitlines()
    record = json.loads(lines[0])
    record["decision_effect"] = sdr.EFFECT_VERDICT  # tamper
    lines[0] = json.dumps(record)
    ledger.write_text("\n".join(lines) + "\n")

    result = sdr.verify_ledger(ledger)
    assert result["ok"] is False


def test_disabled_flag_emits_nothing(ledger, monkeypatch):
    monkeypatch.setenv(sdr.ENV_FLAG, "0")
    assert sdr.record_scar_consultation(candidate="x", matched_rules=[]) is None
    assert not ledger.exists()


def test_unwritable_path_fails_open(tmp_path, monkeypatch):
    monkeypatch.setenv(sdr.ENV_FLAG, "1")
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    result = sdr.record_scar_consultation(
        candidate="x",
        matched_rules=[],
        path=blocker / "nested" / "ledger.jsonl",
    )
    assert result is None  # never raises


def test_receipt_hash_is_recomputable(ledger):
    record = sdr.record_scar_consultation(
        candidate="x", matched_rules=[{"rule_id": "S", "verdict": "PARTIAL"}]
    )
    recomputed = sdr.canonical_hash(
        {k: v for k, v in record.items() if k != "receipt_hash"}
    )
    assert recomputed == record["receipt_hash"]


def test_string_rules_are_supported(ledger):
    record = sdr.record_scar_consultation(
        candidate="x", matched_rules=["SCAR-legacy-string"]
    )
    assert record["decision_effect"] == sdr.EFFECT_CONSTRAINT
    assert record["scars_consulted"] == ["SCAR-legacy-string"]
