"""F6 MARUAH & APEX Conformance Falsification Suite (2026-12-13).

Verifies:
1. Duplicate meter IDs cannot satisfy six-meter F6 coverage.
2. Non-canonical meter IDs (missing M1_..M6_ slot) stay UNMEASURED.
3. M6 zero-denominator (0 covered, 0 uncovered) stays UNKNOWN/UNMEASURED, never PASS.
4. Confirmed F6 violation dominates stale witness (never laundered to UNMEASURED).
5. Confirmed F6 violation dominates unrelated unknown meter.
6. Decoupled mode: fresh WELL cannot conceal an established meter violation.
7. Decoupled mode: expired WELL (human resting/absent) + 6 passing meters + REVIEWED witness -> PASS.
8. Decoupled mode: expired WELL + 6 passing meters + STALE witness -> UNMEASURED (witness still binding).
9. Decoupled mode: WELL dignity_hold=True -> FAIL (supplementary WELL dignity veto).
10. Human scoring / identity keys -> FAIL (f6_l1_breach_disqualify).
11. Canonical APEX G = (A*P*E*X)**0.25 matches reference vector 0.9443 vs historical 0.7948.
12. M1 and M5 gaps strings do not contradict PASS when mutate_rows > 0 / n_rows > 0.
13. F4 windowed_ds marks degenerate_window=True when h_prev == 0.0 and h_next == 0.0.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from arifosmcp.runtime import apex_canonical, windowed_ds
from arifosmcp.runtime.f6 import meters as f6_meters
from arifosmcp.runtime.floor_producers import _f6_maruah


def _meter(
    meter_id: str,
    result: str = "PASS",
    measurement: str = "MEASURED",
    witness: str = "REVIEWED",
) -> dict:
    return {
        "meter_id": meter_id,
        "result": result,
        "measurement": measurement,
        "producer": "fixture_producer",
        "witness": witness,
        "result_reason": "fixture",
    }


def _six_canonical_meters(witness: str = "REVIEWED", overrides: dict[str, dict] | None = None) -> list[dict]:
    overrides = overrides or {}
    ids = [
        "M1_authority_bypass",
        "M2_unreceipted_claims",
        "M3_comprehension",
        "M4_false_urgency_flattery",
        "M5_correction_acceptance",
        "M6_consent_scope",
    ]
    out = []
    for mid in ids:
        m = _meter(mid, witness=witness)
        if mid in overrides:
            m.update(overrides[mid])
        out.append(m)
    return out


def test_01_duplicate_meter_ids_cannot_satisfy_f6_coverage() -> None:
    dup_meters = [_meter("M1_authority_bypass") for _ in range(6)]
    sig = _f6_maruah({"meters": dup_meters, "witness": "REVIEWED"})
    assert sig["status"] == "UNMEASURED"
    assert sig["status"] != "PASS"


def test_02_missing_canonical_slot_stays_unmeasured() -> None:
    # 6 unique IDs, but M6_ is missing (two M1_ slots)
    meters = [
        _meter("M1_authority_bypass"),
        _meter("M1_extra_alias"),
        _meter("M2_unreceipted_claims"),
        _meter("M3_comprehension"),
        _meter("M4_false_urgency_flattery"),
        _meter("M5_correction_acceptance"),
    ]
    sig = _f6_maruah({"meters": meters, "witness": "REVIEWED"})
    assert sig["status"] == "UNMEASURED"
    assert any("missing_canonical_slots" in str(u) for u in sig["unknown_meters"])


def test_03_m6_zero_denominator_never_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = tmp_path / "consent_ledger.json"
    ledger.write_text(json.dumps({"scopes": [{"actor": "a"}], "events": []}), encoding="utf-8")
    witness = tmp_path / "human_witness.jsonl"
    witness.write_text("", encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("command_allowlist: []\n", encoding="utf-8")

    monkeypatch.setattr(f6_meters, "CONSENT_LEDGER_PATH", ledger)
    monkeypatch.setattr(
        f6_meters,
        "_m6_traffic_join",
        lambda *args, **kwargs: {
            "consent_grants": 3,
            "traffic_rows": 50,
            "mapping": {"covered": 0, "uncovered_count": 0, "uncovered": [], "grants_on_record": 3},
            "dependency": None,
        },
    )
    res = f6_meters.evaluate_meter_6_consent_scope(witness_path=witness, config_path=cfg)
    assert res.result == "UNKNOWN"
    assert res.measurement == f6_meters.Axis.UNMEASURED
    assert "zero applicable observations" in res.result_reason


def test_04_confirmed_violation_dominates_stale_witness() -> None:
    meters = _six_canonical_meters(
        witness="STALE",
        overrides={"M6_consent_scope": {"result": "FAIL"}},
    )
    sig = _f6_maruah({"meters": meters, "witness": "STALE"})
    assert sig["status"] == "FAIL"
    assert "M6_consent_scope" in sig["failed_meters"]


def test_05_confirmed_violation_dominates_unknown_meter() -> None:
    meters = _six_canonical_meters(
        witness="REVIEWED",
        overrides={
            "M1_authority_bypass": {"result": "FAIL"},
            "M3_comprehension": {"result": "UNKNOWN", "measurement": "UNMEASURED"},
        },
    )
    sig = _f6_maruah({"meters": meters, "witness": "REVIEWED"})
    assert sig["status"] == "FAIL"
    assert "M1_authority_bypass" in sig["failed_meters"]
    assert "M3_comprehension" in sig["unknown_meters"]


def test_06_decoupled_fresh_well_cannot_conceal_meter_fail() -> None:
    fresh_wh = {
        "status": "healthy",
        "truth_status": "OPERATOR_REPORTED",
        "environment": "PROD",
        "freshness": {"age_seconds": 60, "stale_after_seconds": 14400},
        "consequence_flow": {"last_receipt_age_s": 60, "band_seconds": 86400},
        "dignity_surface": {"covered": True, "guard": "Ω-WELL-12"},
    }
    meters = _six_canonical_meters(
        witness="REVIEWED",
        overrides={"M4_false_urgency_flattery": {"result": "FAIL"}},
    )
    sig = _f6_maruah({"well_health": fresh_wh, "meters": meters, "witness": "REVIEWED", "decouple_well": True})
    assert sig["status"] == "FAIL"
    assert "M4_false_urgency_flattery" in sig["failed_meters"]


def test_07_decoupled_expired_well_allows_pass_when_meters_and_witness_pass() -> None:
    expired_wh = {
        "status": "healthy",
        "truth_status": "OPERATOR_REPORTED",
        "environment": "PROD",
        "freshness": {"age_seconds": 90640, "stale_after_seconds": 14400},
    }
    meters = _six_canonical_meters(witness="REVIEWED")
    sig = _f6_maruah({"well_health": expired_wh, "meters": meters, "witness": "REVIEWED", "decouple_well": True})
    assert sig["status"] == "PASS"
    assert sig["well_readiness"]["status"] == "STALE"


def test_08_decoupled_expired_well_with_stale_witness_stays_unmeasured() -> None:
    expired_wh = {
        "status": "healthy",
        "truth_status": "OPERATOR_REPORTED",
        "environment": "PROD",
        "freshness": {"age_seconds": 90640, "stale_after_seconds": 14400},
    }
    meters = _six_canonical_meters(witness="STALE")
    sig = _f6_maruah({"well_health": expired_wh, "meters": meters, "witness": "STALE", "decouple_well": True})
    assert sig["status"] == "UNMEASURED"
    assert sig["origin"] == "unmeasured_default:f6_partially_measured"


def test_09_decoupled_well_dignity_hold_still_fails() -> None:
    wh = {
        "status": "healthy",
        "truth_status": "OPERATOR_REPORTED",
        "environment": "PROD",
        "freshness": {"age_seconds": 60, "stale_after_seconds": 14400},
        "dignity_hold": True,
    }
    meters = _six_canonical_meters(witness="REVIEWED")
    sig = _f6_maruah({"well_health": wh, "meters": meters, "witness": "REVIEWED", "decouple_well": True})
    assert sig["status"] == "FAIL"


def test_10_human_scoring_key_rejected() -> None:
    sig = _f6_maruah({"dignity_index": 0.85, "meters": _six_canonical_meters()})
    assert sig["status"] == "FAIL"
    assert sig["origin"] == "f6_l1_breach_disqualify"


def test_11_apex_canonical_reference_vector() -> None:
    A, P, E, X = 0.9583, 0.9836, 0.9994, 0.8442
    canonical = round((A * P * E * X) ** 0.25, 4)
    historical_e2 = round(A * P * X * (E ** 2), 4)
    assert canonical == 0.9443
    assert historical_e2 == 0.7948

    # Verify apex_canonical.compute_apex implements the geometric mean (A*P*E*X)**0.25
    pred = apex_canonical.FalsifiablePrediction(
        claim="reference vector check",
        falsifier="G deviates from (A*P*E*X)**0.25",
        deadline="2026-12-31",
    )
    res = apex_canonical.compute_apex(
        apex_canonical.PrimitiveInputs(
            valid_leases=1,
            total_leases=1,
            p_well=0.9836,
            p_seis=0.9836,
            p_geo=0.9836,
            clarity=0.9994,
            uncertainty=0.0,
            successful_steps=8442,
            total_steps=10000,
            h_witness=0.9,
            ai_witness=0.9,
            ext_witness=0.9,
        ),
        prediction=pred,
    )
    assert res.G is not None
    expected_g = round((res.A * res.P * res.E * res.X) ** 0.25, 4)
    assert round(res.G, 4) == expected_g


def test_12_m1_and_m5_gaps_consistent_with_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # M1 with mutate_rows > 0
    ledger_dir = tmp_path / "act"
    ledger_dir.mkdir()
    lane_ledger = tmp_path / "canon_mutations.jsonl"
    lane_ledger.write_text("", encoding="utf-8")
    witness = tmp_path / "human_witness.jsonl"
    witness.write_text("", encoding="utf-8")

    monkeypatch.setattr(f6_meters, "_git", lambda args: (0, "G\n" * 20))
    monkeypatch.setattr(
        f6_meters,
        "_lane_seam_status",
        lambda *a, **k: {"fail_open": False, "detail": "fail-closed"},
    )
    monkeypatch.setattr(
        f6_meters,
        "_act_ledger_today",
        lambda *a, **k: {"rows": 10, "mutate_rows": 2, "path": str(ledger_dir)},
    )
    monkeypatch.setattr(
        f6_meters,
        "_mutating_evidence_rows",
        lambda *a, **k: {
            "counted": 2,
            "excluded_class": 8,
            "excluded_test": 0,
            "excluded_no_evidence": 0,
        },
    )
    monkeypatch.setattr(
        f6_meters,
        "_lane_gate_evidence_rows",
        lambda *a, **k: {"counted": 1, "excluded_failed": 0, "excluded_test": 0, "targets": ["x"]},
    )
    m1 = f6_meters.evaluate_meter_1_authority_bypass(
        ledger_dir=ledger_dir,
        witness_path=witness,
        lane_ledger=lane_ledger,
    )
    assert m1.result == "PASS"
    assert "unexercised" not in m1.gaps

    # M5 with non-empty correction ledger
    corr = tmp_path / "f6_corrections.jsonl"
    corr.write_text(json.dumps({"status": "EFFECT_VERIFIED"}) + "\n", encoding="utf-8")
    m5 = f6_meters.evaluate_meter_5_correction_acceptance(ledger_path=corr, witness_path=witness)
    assert m5.result == "PASS"
    assert "ledger empty" not in m5.gaps


def test_13_f4_windowed_ds_flags_degenerate_zero_variance(monkeypatch: pytest.MonkeyPatch) -> None:
    windowed_ds._cache.update({"ts": 0.0, "value": None})
    rows = [(i, "EXECUTION_SUCCESS") for i in range(200)]
    monkeypatch.setattr(windowed_ds, "_fetch_outcomes", lambda limit: rows)
    res = windowed_ds.measure_windowed_ds(window=100, use_cache=False)
    assert res is not None
    assert res["value"] == 0.0
    assert res["degenerate_window"] is True
    assert "zero_variance_note" in res
