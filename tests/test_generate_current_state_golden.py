"""Golden test: the wording of the generated README block and the floors badge must not drift silently.

Why it exists: 'floors 12/13 measured pass' was once read as '12 pass'. The kernel counts a floor as
passing when it is neither failing nor unmeasured, but only some floors carry a producer PASS label;
the rest are judged from a measured value. MEASURED is not PASS, so the generator prints both.
"""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "generate_current_state.py"
spec = importlib.util.spec_from_file_location("generate_current_state", SCRIPT)
assert spec is not None and spec.loader is not None
gcs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gcs)


def _state(provenance, failing=(), unmeasured=("F6",), floors_pass=12):
    return {
        "generated_at": "2026-12-13T00:00:00Z",
        "self_measurement": {
            "status": "degraded",
            "probe": "http://127.0.0.1:8088/health @2026-12-13T00:00:00Z",
            "floors_pass": floors_pass,
            "floors_target": 13,
            "floors_failing": list(failing),
            "floors_unmeasured": list(unmeasured),
            "floors_provenance": provenance,
            "vault999": "stale",
            "release_id": "arifos-test",
            "source_commit": "abc1234",
            "drift": False,
            "tools_exposed": 9,
            "registry_size": 63,
        },
        "independent_audit": gcs.AUDIT_SNAPSHOT,
    }


PROVENANCE = {
    **{f"F{n}": f"floor_producer:PASS:probe_{n}@t" for n in (2, 5, 7, 8, 10, 11, 12, 13)},
    "F1": "arifflow_probe:quotient=1.03;floor=0.5;constellation=PARTIAL_WIRING@t",
    "F3": "floor_producer:MEASURED:witness_coherence=0.84@t",
    "F4": "windowed_ds_measured:value=0.0@t",
    "F9": "floor_producer:MEASURED:shadow_audit:rules=11:shadows=0@t",
    "F6": "floor_producer:UNMEASURED:unmeasured_default@t",
}


def test_split_pass_separates_labelled_from_measured_only():
    labelled, measured_only = gcs.split_pass(_state(PROVENANCE)["self_measurement"])
    assert labelled == 8
    assert measured_only == ["F1", "F3", "F4", "F9"]


def test_block_never_prints_bare_measured_pass():
    block = gcs.render_block(_state(PROVENANCE))
    assert "measured pass" not in block
    assert (
        "floors **12 counted pass (8 labelled PASS by their producer; "
        "4 judged from a measured value: F1, F3, F4, F9) · 0 failing · 1 unmeasured (F6) (of 13)**"
    ) in block


def test_floors_badge_wording_is_pinned():
    badges = gcs.build_badges(_state(PROVENANCE))
    msg = badges["floors.json"]["message"]
    assert msg.startswith("self 12 counted pass (8 labelled)/0 fail/1 unmeasured of 13")
    assert "audit 2 pass/4 fail/7 unmeasured" in msg


def test_failing_floor_is_not_counted_as_labelled_pass():
    prov = dict(PROVENANCE)
    prov["F2"] = "floor_producer:FAIL:floor_provenance_coverage@t"
    labelled, measured_only = gcs.split_pass(_state(prov, failing=("F2",), floors_pass=11)["self_measurement"])
    assert labelled == 7
    assert "F2" not in measured_only


def test_instrument_table_names_instruments_and_pins_stated_limits():
    block = gcs.render_block(_state(PROVENANCE))
    assert "| Floor | State now (self-measured) | Independent audit 2026-10-11 | Instrument (from live provenance) | What it is stated not to show |" in block
    assert "| F11 | PASS (producer label) | fail | `probe_11` |" in block  # self PASS and audit fail sit on one row
    assert "| F5 | PASS (producer label) | not itemised as a failure | `probe_5` |" in block
    assert "verification_scope" in block and "authority_scope" in block and "degenerate_window" in block
    assert "| F6 | unmeasured |" in block
    assert "A dash means the instrument states no limit, not that it has none." in block


def test_instrument_name_strips_values_and_timestamps():
    assert gcs.instrument_name("floor_producer:PASS:receipt_ledger@2026-12-13T07:44:24Z") == "receipt_ledger"
    assert gcs.instrument_name("floor_producer:MEASURED:witness_coherence=0.84@t") == "witness_coherence"
    assert gcs.instrument_name("arifflow_probe:quotient=1.03;floor=0.5@t") == "arifflow_probe"
    assert gcs.instrument_name("floor_producer:UNMEASURED:unmeasured_default:f6_partially_measured@t") == "unmeasured_default"


def test_zero_variance_window_is_labelled_not_hidden():
    prov = dict(PROVENANCE)
    prov["F4"] = "windowed_ds_measured:value=0.0|normalized:0.80(measured-zero,calibrated-rule)@t"
    block = gcs.render_block(_state(prov))
    assert "| F4 | pass from measured value (zero-variance window) |" in block


def test_block_does_not_call_the_build_aligned():
    block = gcs.render_block(_state(PROVENANCE))
    assert "aligned" not in block
    assert "kernel build-vs-source `matches`" in block
    assert "the repo HEAD can be ahead" in block
