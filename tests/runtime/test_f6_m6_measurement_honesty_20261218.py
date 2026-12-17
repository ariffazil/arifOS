"""F6 measurement honesty — M6 consent-scope meter regressions.

Forged 333-AGI 2026-12-18. Rule-B proof for the F6-measurement repair on
arifOS PR #1152 (head e00742a53).

Three defects this file pins, each RED before the repair:

1. OBSERVE-tier traffic and non-ALLOW decisions were counted as "covered" by
   the scope-to-traffic mapping. The meter then reported PASS/MEASURED while
   no consent scope had been checked for those rows (measured live: 1118 of
   1141 rows never reached scope matching).
2. A ledger read error (absent / malformed / failed read) was never consulted,
   so a partial read could still yield a verdict. The module's own doctrine
   says: "Missing producer, empty ledger, or evaluator error -> UNKNOWN,
   never PASS."
3. `_domains_held_by_unmeasured(truth)` required a positional floor->domain
   map; the caller omitted it, the TypeError was swallowed, and `scoped_holds`
   was published as {} for every reading.
"""

from __future__ import annotations

import json
from pathlib import Path

from arifosmcp.runtime.f6 import meters as m6


def _write_consent(path: Path, scopes: list[dict]) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema": "arifos.f6.consent_ledger.v1",
                "scopes": scopes,
                "events": [],
            }
        ),
        encoding="utf-8",
    )
    return path


_ONE_GRANT = [
    {
        "scope_id": "s1",
        "status": "GRANTED",
        "axes": ["use"],
        "actor": "ALL-AGENTS",
        "organ": "federation",
        "expiry": "none",
    }
]


def _row(action_class: str, decision: str) -> dict:
    return {
        "actor_id": "333-AGI",
        "organ": "aaa",
        "action_class": action_class,
        "decision": decision,
        "required_authority": "",
        "tool": "probe",
    }


def test_m6_observe_only_traffic_never_passes(monkeypatch, tmp_path: Path) -> None:
    """OBSERVE-tier traffic carries no consent scope: it is not coverage."""
    consent = _write_consent(tmp_path / "consent_ledger.json", _ONE_GRANT)
    observe_only = {
        "rows": 3,
        "action_classes": {"OBSERVE": 3},
        "decisions": {"ALLOW": 3},
        "error": None,
        "_rows_internal": [_row("OBSERVE", "ALLOW") for _ in range(3)],
    }
    monkeypatch.setattr(m6, "_act_ledger_today", lambda d=None, keep_rows=False: dict(observe_only))
    real_join = m6._m6_traffic_join
    monkeypatch.setattr(m6, "_m6_traffic_join", lambda *a, **k: real_join(consent_path=consent))
    monkeypatch.setattr(m6, "CONSENT_LEDGER_PATH", consent)

    stats = real_join(consent_path=consent)
    mapping = stats.get("mapping") or {}
    assert mapping.get("covered") == 0, "OBSERVE rows must not count as covered"
    assert mapping.get("applicable") == 0, "OBSERVE rows are not applicable rows"
    assert mapping.get("uncovered_count") == 0

    assessment = m6.evaluate_meter_6_consent_scope()
    assert assessment.result != "PASS", "OBSERVE-only traffic must never yield a consent-scope PASS"
    assert assessment.result == "UNKNOWN"
    assert assessment.measurement != m6.Axis.MEASURED


def test_m6_incomplete_ledger_read_withholds_verdict(monkeypatch, tmp_path: Path) -> None:
    """A partial ledger read has no denominator: withhold, never PASS."""
    consent = _write_consent(tmp_path / "consent_ledger.json", _ONE_GRANT)
    broken = {
        "rows": 1,
        "action_classes": {"EXECUTE_REVERSIBLE": 1},
        "decisions": {"ALLOW": 1},
        "error": "malformed row present",
        "_rows_internal": [_row("EXECUTE_REVERSIBLE", "ALLOW")],
    }
    monkeypatch.setattr(m6, "_act_ledger_today", lambda d=None, keep_rows=False: dict(broken))
    real_join = m6._m6_traffic_join
    monkeypatch.setattr(m6, "_m6_traffic_join", lambda *a, **k: real_join(consent_path=consent))
    monkeypatch.setattr(m6, "CONSENT_LEDGER_PATH", consent)

    stats = real_join(consent_path=consent)
    assert stats.get("ledger_error"), "the ledger read error must be surfaced"
    assert "incomplete" in (stats.get("dependency") or "")
    assert not stats.get("mapping"), "no verdict may be computed from a partial read"

    assessment = m6.evaluate_meter_6_consent_scope()
    assert assessment.result != "PASS", (
        "an incomplete ledger read must never yield a consent-scope PASS"
    )
    assert assessment.result == "UNKNOWN"


def test_m6_grant_matched_rows_are_the_only_covered_rows(monkeypatch, tmp_path: Path) -> None:
    """A grant-matched applicable row IS covered; a non-matching one is uncovered."""
    mixed = {
        "rows": 3,
        "action_classes": {"OBSERVE": 2, "EXECUTE_REVERSIBLE": 1},
        "decisions": {"ALLOW": 3},
        "error": None,
        "_rows_internal": [
            _row("OBSERVE", "ALLOW"),
            _row("OBSERVE", "ALLOW"),
            _row("EXECUTE_REVERSIBLE", "ALLOW"),
        ],
    }
    monkeypatch.setattr(m6, "_act_ledger_today", lambda d=None, keep_rows=False: dict(mixed))

    matching = _write_consent(tmp_path / "consent_match.json", _ONE_GRANT)
    stats = m6._m6_traffic_join(consent_path=matching)
    mapping = stats.get("mapping") or {}
    assert mapping.get("applicable") == 1, "only the executable row is applicable"
    assert mapping.get("covered") == 1, "a grant-matched applicable row is covered"
    assert mapping.get("uncovered_count") == 0

    other = dict(_ONE_GRANT[0])
    other["organ"] = "geox"
    other["actor"] = "someone-else"
    non_matching = _write_consent(tmp_path / "consent_other.json", [other])
    stats = m6._m6_traffic_join(consent_path=non_matching)
    mapping = stats.get("mapping") or {}
    assert mapping.get("applicable") == 1
    assert mapping.get("covered") == 0, "a non-matching grant covers nothing"
    assert mapping.get("uncovered_count") == 1


def test_domains_held_by_unmeasured_defaults_to_canonical_map() -> None:
    """The helper must not require the map to be passed (it was swallowed)."""
    from arifosmcp.runtime.admission_domain_scope import (
        FloorTruth,
        _domains_held_by_unmeasured,
    )

    truth = FloorTruth(
        status="partial",
        floor_passed=None,
        measurement="unmeasured",
        floors_pass=0,
        floors_total=13,
        floors_failing=(),
        floors_unmeasured=("F6",),
    )
    held = _domains_held_by_unmeasured(truth)
    assert held, "scoped holds must not be silently empty"
    assert any("F6" in floors for floors in held.values())
