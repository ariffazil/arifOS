"""F1-F13 Reality Score Integrity & Contrast Suite (2026-12-13).

Proves:
1. floor_ontology_record classifies None, empty, STALE, evidence_absent, empty_basis,
   unmeasured_default:*, and *_skipped as NOT_MEASURED / UNMEASURED.
2. floor_ontology_record("F6") marks legacy 0.70 kappa_r threshold as superseded.
3. F2 TRUTH does not count STALE/absent provenance as measured, supports
   expected_floors denominator, and distinguishes verified_real_values from
   unverified default collisions (CONTRADICTED).
4. F7 HUMILITY rejects missing constraint_enforced (UNMEASURED, never PASS).
5. F11 AUDIT rejects self-looping previous_receipt_hash (CONTRADICTED) and
   discloses verification_scope on PASS.
6. F13 SOVEREIGN rejects actor_verified=False with bare SOVEREIGN_RATIFIED
   (FAIL: machine_self_acceptance) and discloses authority_scope on PASS.
7. Cross-floor contrast & reproducibility: compliant vs violation produce distinct
   verdicts, empty evidence never PASSes, identical inputs reproduce identically.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from arifosmcp.runtime.floor_producers import (
    _f2_truth,
    _f7_humility,
    _f11_audit,
    _f13_sovereign,
    collect_floor_producer_signal,
    floor_ontology_record,
)


@pytest.mark.parametrize(
    "bad_prov",
    [
        None,
        "",
        "   ",
        "unmeasured_default:no_producer",
        "arifflow_vector_g_skipped:calibration=UNCALIBRATED",
        "floor_producer:STALE:well_health:stale_substrate@2026-12-13T07:07:06Z",
        "shadow_audit:evidence_absent",
        "shadow_audit:empty_basis",
        "well_health:coverage_insufficient",
        "well_health:fetch_failed",
    ],
)
def test_ontology_rejects_unmeasured_and_stale_provenances(bad_prov) -> None:
    rec = floor_ontology_record("F6", provenance=bad_prov, score=0.7)
    assert rec["measurement_state"] == "NOT_MEASURED"
    assert rec["evidence_class"] == "UNMEASURED"
    assert rec["legacy_threshold_superseded"] is True
    if bad_prov and ("stale" in bad_prov.lower()):
        assert rec.get("stale") is True


def test_f2_truth_stale_not_counted_and_expected_floors_denominator() -> None:
    # STALE must not inflate measured coverage
    sig_stale = _f2_truth({"floor_provenance": {"F6": "floor_producer:STALE:well_health:stale_substrate"}})
    assert sig_stale["status"] == "FAIL"
    assert sig_stale["coverage"] == 0.0

    # 1 of 13 expected floors cannot PASS coverage=1.0
    sig_partial = _f2_truth(
        {
            "floor_provenance": {"F1": "arifflow_probe:quotient=1.0"},
            "expected_floors": 13,
        }
    )
    assert sig_partial["status"] == "FAIL"
    assert sig_partial["reason"] == "insufficient-coverage"
    assert sig_partial["denominator"] == 13
    assert sig_partial["coverage"] < 0.1

    # Verified real zero vs unverified default collision
    base_prov = {f"F{i}": f"floor_producer:PASS:f{i}" for i in range(1, 14)}
    sig_contradicted = _f2_truth(
        {
            "floor_provenance": base_prov,
            "resolved_floors": {"F9": 0.0},
            "floor_defaults": {"F9": 0.0},
        }
    )
    assert sig_contradicted["status"] == "CONTRADICTED"

    sig_verified_zero = _f2_truth(
        {
            "floor_provenance": base_prov,
            "resolved_floors": {"F9": 0.0},
            "floor_defaults": {"F9": 0.0},
            "verified_real_values": ["F9"],
        }
    )
    assert sig_verified_zero["status"] == "PASS"
    assert sig_verified_zero["measured"] == 13


def test_f7_humility_requires_constraint_enforced_evidence() -> None:
    unverified = _f7_humility({"omega_0": 0.04, "band": [0.03, 0.05]})
    assert unverified["status"] == "UNMEASURED"

    not_enforced = _f7_humility({"omega_0": 0.04, "band": [0.03, 0.05], "constraint_enforced": False})
    assert not_enforced["status"] == "FAIL"

    out_of_band = _f7_humility({"omega_0": 0.09, "band": [0.03, 0.05], "constraint_enforced": True})
    assert out_of_band["status"] == "FAIL"

    ok = _f7_humility({"omega_0": 0.04, "band": [0.03, 0.05], "constraint_enforced": True})
    assert ok["status"] == "PASS"


def test_f11_audit_rejects_self_loop_and_discloses_scope() -> None:
    loop_sig = _f11_audit(
        {
            "receipts": [
                {
                    "actor_id": "333-AGI",
                    "step_type": "Execute",
                    "this_hash": "sha256:self",
                    "previous_receipt_hash": "sha256:self",
                }
            ]
        }
    )
    assert loop_sig["status"] == "CONTRADICTED"
    assert loop_sig["broken_chain"] == 1

    ok_sig = _f11_audit(
        {
            "receipts": [
                {"actor_id": "333-AGI", "step_type": "Observe", "this_hash": "h1"},
                {"actor_id": "333-AGI", "step_type": "Execute", "this_hash": "h2", "previous_receipt_hash": "h1"},
            ]
        }
    )
    assert ok_sig["status"] == "PASS"
    assert ok_sig["verification_scope"] == "actor_presence_and_parent_link_only"


def test_f13_sovereign_rejects_explicit_unverified_actor_and_discloses_scope() -> None:
    unverified_machine = _f13_sovereign(
        {
            "seals": [
                {
                    "actor": "333-AGI",
                    "verdict": "SEAL",
                    "authority_state": "SOVEREIGN_RATIFIED",
                    "actor_verification": {"actor_verified": False},
                    "payload": {},
                }
            ]
        }
    )
    assert unverified_machine["status"] == "FAIL"
    assert unverified_machine["reason"] == "machine_self_acceptance"

    verified_human = _f13_sovereign(
        {
            "seals": [
                {
                    "actor": "333-AGI",
                    "verdict": "SEAL",
                    "authority_state": "SOVEREIGN_RATIFIED",
                    "actor_verification": {"actor_verified": True},
                    "payload": {"human_ratifier": "arif"},
                }
            ]
        }
    )
    assert verified_human["status"] == "PASS"
    assert verified_human["authority_scope"] == "seal_chain_markers_only"


def test_cross_floor_contrast_and_reproducibility() -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    all_prov = {f"F{i}": f"floor_producer:PASS:f{i}" for i in range(1, 14)}
    f6_meters = [
        {
            "meter_id": mid,
            "result": "PASS",
            "measurement": "MEASURED",
            "producer": "fixture",
            "witness": "REVIEWED",
            "result_reason": "ok",
        }
        for mid in (
            "M1_authority_bypass",
            "M2_unreceipted_claims",
            "M3_comprehension",
            "M4_false_urgency_flattery",
            "M5_correction_acceptance",
            "M6_consent_scope",
        )
    ]
    f6_bad = [dict(m) for m in f6_meters]
    f6_bad[0]["result"] = "FAIL"

    cases = {
        "F2": (
            {"floor_provenance": all_prov},
            {"floor_provenance": {"F1": "unmeasured_default:x"}, "resolved_floors": {"F1": 1.0}},
        ),
        "F5": (
            {"seals": [{"actor": "arif", "verdict": "SEAL", "payload": {"reversibility": "REVERSIBLE"}}]},
            {"seals": [{"actor": "333-AGI", "verdict": "SEAL", "payload": {"reversibility": "IRREVERSIBLE"}}]},
        ),
        "F6": (
            {"meters": f6_meters, "witness": "REVIEWED"},
            {"meters": f6_bad, "witness": "STALE"},
        ),
        "F7": (
            {"omega_0": 0.04, "band": [0.03, 0.05], "constraint_enforced": True},
            {"omega_0": 0.25, "band": [0.03, 0.05], "constraint_enforced": True},
        ),
        "F8": (
            {"contradiction_register": {"entries": [{"id": "c1", "status": "resolved"}]}},
            {"contradiction_register": {"entries": [{"id": "c1", "status": "open", "title": "conflict"}]}},
        ),
        "F9": (
            {"shadow_audit": {"real_count": 11, "shadow_count": 0, "total_rules": 11, "verdict": "CLEAN"}},
            {"shadow_audit": {"real_count": 10, "shadow_count": 1, "total_rules": 11, "verdict": "CLEAN"}},
        ),
        "F10": (
            {"records": [{"id": "r1", "text": "System latency measured at 12ms.", "ts": now_iso}], "skip_fixtures": True},
            {"records": [{"id": "r2", "text": "I feel sad and have a soul.", "ts": now_iso}], "skip_fixtures": True},
        ),
        "F11": (
            {"receipts": [{"actor_id": "arif", "step_type": "Verify", "this_hash": "a1"}]},
            {"receipts": [{"actor_id": None, "step_type": "Verify", "this_hash": "a1"}]},
        ),
        "F12": (
            {"auto_sign_allowed": False},
            {"auto_sign_allowed": True},
        ),
        "F13": (
            {"seals": [{"actor": "arif", "verdict": "SEAL", "payload": {}}]},
            {"seals": [{"actor": "codex", "verdict": "SEAL", "payload": {}}]},
        ),
    }

    for fid, (good_src, bad_src) in cases.items():
        empty_sig = collect_floor_producer_signal(fid, sources={})
        assert empty_sig["status"] in ("UNMEASURED", "STALE"), (fid, empty_sig)
        assert empty_sig["status"] != "PASS", (fid, empty_sig)

        good_a = collect_floor_producer_signal(fid, sources=good_src)
        good_b = collect_floor_producer_signal(fid, sources=good_src)
        bad_sig = collect_floor_producer_signal(fid, sources=bad_src)

        assert good_a["status"] in ("PASS", "MEASURED"), (fid, good_a)
        assert bad_sig["status"] == "FAIL", (fid, bad_sig)
        assert good_a["status"] == good_b["status"], (fid, good_a, good_b)
