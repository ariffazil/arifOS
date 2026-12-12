"""Regression test: an UNMEASURED floor (score None) must not raise in _build_trinity_matrix.

Measured 2026-12-13 KVM8: the shipped code coerced the score with float(score),
so F6 (legitimately UNMEASURED -> None) raised TypeError and /api/status returned
HTTP 500 on every call (13 failures in one day, 0 successes).
"""
from __future__ import annotations

import inspect

from arifosmcp.runtime.rest_routes import rest_routes as R


def _matrix_payload(floors):
    return {
        "thermodynamic": {"confidence": 0.5, "entropy_delta": 0.0, "metabolic_stage": 1,
                          "verdict": "DEGRADED", "shadow": 0.0},
        "governance": {},
        "runtime_floors": floors,
        "capability_map": {"capabilities": {}},
        "version": "x", "release_tag": "x", "source_commit": "abc",
    }


def test_trinity_matrix_does_not_coerce_none_floor_with_float():
    src = inspect.getsource(R._build_trinity_matrix)
    assert "not _floor_passes(law_id, float(score))" not in src, (
        "regression: a possibly-None floor score is coerced with float(); "
        "an UNMEASURED floor raises TypeError and /api/status 500s"
    )


def test_floor_passes_with_none_is_false():
    # F13: no missing source may render PASS.
    assert R._floor_passes("F6", None) is False


def test_trinity_matrix_tolerates_none_floor_score():
    matrix = R._build_trinity_matrix(
        _matrix_payload({"F1": 1.0, "F6": None, "F13": 1.0}),
        [{"name": "litellm-federation", "status": "Up 2 minutes (healthy)"}],
        latency_ms=1.0,
    )
    assert isinstance(matrix, dict)
    violated = matrix.get("violated_laws")
    if violated is not None:
        assert "F6" in violated
