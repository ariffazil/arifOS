"""Stale human self-report is unconfirmed, not contested. No biometric inject.

ZEN-STABILIZE-2026-12-15 condition 4: probe_federation_consensus treated a
WELL self-report older than 4h (freshness_band=EXPIRED, or self_report lane
age > 14400s) as a cross-organ disagreement -> CONTESTED, surfacing as a
biometric nag ("inject biometrics") for staleness alone. WELL F13 ruling W
(2026-11-20): top-level status = organ health; freshness is not sickness.
Stale-but-not-conflicting now maps to state "ALIGNED (human unconfirmed)".
Genuine conflicts (organ degraded, FRAME drift) keep alarming.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from typing import Any

from arifosmcp.core import reality_anchors
from arifosmcp.core.reality_anchors import (
    _CONSENSUS_CACHE,
    probe_federation_consensus,
    well_consensus_view,
)

# Wrong-tree guard: the canonical venv carries an editable install pinned to
# /root/arifOS; a test that imports the wrong tree certifies code it never ran.
_REPO_ROOT = Path(__file__).resolve().parents[1]
assert Path(reality_anchors.__file__).resolve() == (
    _REPO_ROOT / "arifosmcp" / "core" / "reality_anchors.py"
), f"reality_anchors imported from {reality_anchors.__file__}, expected {_REPO_ROOT}"


# ── view-level (pure function over a WELL /health body) ───────────────────────


def test_stale_self_report_lane_is_unconfirmed_not_contested():
    view = well_consensus_view(
        {
            "status": "healthy",
            "freshness_band": "FRESH",
            "human_lanes": {
                "lanes": {
                    "self_report": {
                        "freshness_band": "EXPIRED",
                        "age_seconds": 5 * 3600,
                    }
                }
            },
        }
    )
    assert view["human_unconfirmed"] is True
    assert view["disagreement"] is None


def test_stale_state_json_top_level_expired_is_unconfirmed_not_contested():
    # Primary biometric-nag path: state.json self-report >4h old makes the
    # top-level freshness_band EXPIRED while the organ stays healthy (WELL
    # F13 ruling W) and the self-report lane may still be recent.
    view = well_consensus_view(
        {
            "status": "healthy",
            "freshness_band": "EXPIRED",
            "human_lanes": {
                "lanes": {"self_report": {"freshness_band": "FRESH", "age_seconds": 60}}
            },
        }
    )
    assert view["human_unconfirmed"] is True
    assert view["disagreement"] is None


def test_organ_degraded_still_disagrees_even_when_stale():
    view = well_consensus_view(
        {
            "status": "DEGRADED",
            "freshness_band": "FRESH",
            "human_lanes": {
                "lanes": {"self_report": {"freshness_band": "EXPIRED", "age_seconds": 9 * 3600}}
            },
        }
    )
    assert view["human_unconfirmed"] is False
    assert view["disagreement"] is not None


def test_fresh_self_report_is_aligned():
    view = well_consensus_view(
        {
            "status": "healthy",
            "freshness_band": "FRESH",
            "human_lanes": {
                "lanes": {"self_report": {"freshness_band": "FRESH", "age_seconds": 60}}
            },
        }
    )
    assert view["human_unconfirmed"] is False
    assert view["disagreement"] is None


# ── end-to-end probe (mocked FRAME :18085 + WELL :18083 responses) ───────────


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _urlopen(frame: dict[str, Any], well: dict[str, Any]):
    def _open(url: object, timeout: object = None) -> _Resp:
        return _Resp(well if "18083" in str(url) else frame)

    return _open


def _consensus(
    monkeypatch: Any,
    *,
    frame: dict[str, Any] | None = None,
    well: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _CONSENSUS_CACHE["ts"] = 0.0
    _CONSENSUS_CACHE["value"] = None
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        _urlopen(
            frame or {"overall_verdict": "STABLE", "total_drifts": 0},
            well
            or {
                "status": "healthy",
                "freshness_band": "FRESH",
                "human_lanes": {
                    "lanes": {"self_report": {"freshness_band": "FRESH", "age_seconds": 60}}
                },
            },
        ),
    )
    return probe_federation_consensus("HEALTHY")


def test_probe_stale_self_report_5h_is_aligned_human_unconfirmed(monkeypatch: Any):
    res = _consensus(
        monkeypatch,
        well={
            "status": "healthy",
            "freshness_band": "EXPIRED",
            "human_lanes": {
                "lanes": {"self_report": {"freshness_band": "EXPIRED", "age_seconds": 5 * 3600}}
            },
        },
    )
    assert res["state"] == "ALIGNED (human unconfirmed)"
    assert res["disagreements"] == []
    assert res["well"] == "HEALTHY/EXPIRED"


def test_probe_fresh_self_report_unchanged(monkeypatch: Any):
    res = _consensus(monkeypatch)
    assert res["state"] == "ALIGNED"
    assert res["disagreements"] == []


def test_probe_well_organ_degraded_still_contested(monkeypatch: Any):
    res = _consensus(
        monkeypatch,
        well={
            "status": "DEGRADED",
            "freshness_band": "EXPIRED",
            "human_lanes": {
                "lanes": {"self_report": {"freshness_band": "EXPIRED", "age_seconds": 9 * 3600}}
            },
        },
    )
    assert res["state"] == "CONTESTED"
    assert any("WELL=" in d for d in res["disagreements"])


def test_probe_frame_drift_with_stale_well_still_contested(monkeypatch: Any):
    res = _consensus(
        monkeypatch,
        frame={"overall_verdict": "DRIFTING", "total_drifts": 3},
        well={
            "status": "healthy",
            "freshness_band": "EXPIRED",
            "human_lanes": {
                "lanes": {"self_report": {"freshness_band": "EXPIRED", "age_seconds": 5 * 3600}}
            },
        },
    )
    assert res["state"] == "CONTESTED"
    assert any("FRAME=" in d for d in res["disagreements"])
