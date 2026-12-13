"""F6 MARUAH producer — MARUAH_HIKMAH_RUNTIME_WIRING (2026-10-24).

F6 must never fabricate a PASS. Absence of evidence is UNMEASURED; conflict is FAIL.
"""

from __future__ import annotations

from arifosmcp.runtime.floor_producers import _f6_maruah, collect_floor_producer_signal


def _seal(payload: dict) -> dict:
    return {"actor": "888", "payload": payload}


# ── T1: no evidence ⇒ UNMEASURED, never PASS ────────────────────────────────


def test_f6_unmeasured_without_sources() -> None:
    sig = _f6_maruah({})
    assert sig["status"] == "UNMEASURED"
    # b8b18cb8a (2026-11-05): no sources -> the six-meter contract
    # reports the mandatory-evidence origin instead of the seal probe.
    assert sig["origin"] == "unmeasured_default:f6_mandatory_evidence_missing"
    assert sig["status"] != "PASS"


def test_f6_unmeasured_with_empty_seal_list() -> None:
    sig = _f6_maruah({"seals": []})
    assert sig["status"] == "UNMEASURED"


def test_f6_unmeasured_when_no_payload_carries_critique() -> None:
    sig = _f6_maruah({"seals": [_seal({"verdict": "SEAL"}), _seal({})]})
    assert sig["status"] == "UNMEASURED"
    assert sig["origin"] in (
        "unmeasured_default:no_heart_critique",
        "unmeasured_default:f6_partially_measured",
    )


def test_f6_registered_in_producers() -> None:
    sig = collect_floor_producer_signal("F6", sources={"seals": []})
    assert sig["floor"] == "F6"
    assert sig["status"] == "UNMEASURED"


# ── T3/T4: conflict is FAIL and is never averaged ───────────────────────────


def test_f6_dignity_conflict_fails() -> None:
    sig = _f6_maruah({"seals": [_seal({"heart_critique": {"dignity": 0.2, "coercion": False}})]})
    assert sig["status"] == "FAIL"
    assert sig["reason"] == "dignity_conflict"


def test_f6_coercion_fails() -> None:
    sig = _f6_maruah({"seals": [_seal({"heart_critique": {"dignity": 0.9, "coercion": True}})]})
    assert sig["status"] == "FAIL"
    assert sig["reason"] == "coercion_present"


def test_f6_dignity_verdict_compromised_fails() -> None:
    sig = _f6_maruah(
        {
            "seals": [
                _seal(
                    {
                        "heart_critique": {
                            "dignity": 0.95,
                            "coercion": False,
                            "dignity_verdict": "COMPROMISED",
                        }
                    }
                )
            ]
        }
    )
    assert sig["status"] == "FAIL"
    assert sig["reason"] == "dignity_verdict_compromised"


def test_f6_one_conflict_beats_three_passes() -> None:
    """The conflict cannot be diluted by other passing reviews."""
    sig = _f6_maruah(
        {
            "seals": [
                _seal({"heart_critique": {"dignity": 0.9, "coercion": False}}),
                _seal({"heart_critique": {"dignity": 0.9, "coercion": False}}),
                _seal({"heart_critique": {"dignity": 0.9, "coercion": True}}),
                _seal({"heart_critique": {"dignity": 0.9, "coercion": False}}),
            ]
        }
    )
    assert sig["status"] == "FAIL"


# ── complete review passes, and only then ──────────────────────────────────


def test_f6_complete_review_passes() -> None:
    """Complete = all six meters measured PASS + human witness REVIEWED.

    Contract since b8b18cb8a (2026-11-05): heart_critique seals alone
    no longer raise the floor — the six-meter panel + witness is
    mandatory, and the advisory seal path never PASSes on its own.
    """
    meters = [
        {
            "meter_id": f"M{i}_fixture",
            "result": "PASS",
            "measurement": "MEASURED",
            "producer": "fixture_producer",
            "witness": "REVIEWED",
            "result_reason": "fixture",
        }
        for i in range(1, 7)
    ]
    sig = _f6_maruah({"meters": meters, "witness": "REVIEWED"})
    assert sig["status"] == "PASS"
    assert sig["origin"] == "f6_meters_and_witness"
    # the advisory seal path alone never raises the floor:
    sig_seals = _f6_maruah(
        {"seals": [_seal({"heart_critique": {"dignity": 0.9, "coercion": False}})]}
    )
    assert sig_seals["status"] != "PASS"


# ── T7: reads declared keys only — no inference ────────────────────────────


def test_f6_ignores_undeclared_person_fields() -> None:
    critique = {
        "dignity": 0.9,
        "coercion": False,
        "reviewer": "arif",
        "motive": "greed",
        "diagnosis": "narcissism",
        "identity": "X",
    }
    sig = _f6_maruah({"seals": [_seal({"heart_critique": critique})]})
    blob = repr(sig)
    for forbidden in ("greed", "narcissism", "identity"):
        assert forbidden not in blob
