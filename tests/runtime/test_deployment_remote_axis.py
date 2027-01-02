"""P1 ENFORCEMENT_REPAIR (2026-12-16): deployment_drift_status must be able to say NO.

Falsifier: with alignment.main_delta.behind_by > 0 the field must NOT be "aligned".

Before the fix the /health payload computed

    "deployment_drift_status": "drift_detected" if runtime_drift_val else "aligned"

from the build/runtime/source axes only and never read the remote-correspondence
witness (github_correspondence_probe.py). A deployed commit 2 commits behind
origin/main still read "aligned".

After the fix: a fresh witness with behind_by > 0 -> drift_detected; a fresh
witness with behind_by == 0 -> aligned; no/stale witness -> unknown (never a
free pass).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from arifosmcp.runtime.rest_routes import rest_routes  # noqa: E402


def _witness(behind_by: int, age_s: int = 0, ahead_by: int = 0) -> dict:
    observed = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    stamp = observed.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema": "github_correspondence/v1",
        "verdict": "DIVERGED" if behind_by else "CORRESPONDING",
        "alignment": {
            "main_delta": {
                "ahead_by": ahead_by,
                "behind_by": behind_by,
                "status": "behind" if behind_by else "identical",
                "total_commits": behind_by + ahead_by,
            }
        },
        "freshness": {"completed_at": stamp, "max_age_s": 86400},
        "observed_at": stamp,
    }


def test_behind_remote_is_drift_detected(tmp_path, monkeypatch):
    """FALSIFIER: behind_by > 0 must never read 'aligned'."""
    path = tmp_path / "github_correspondence.json"
    path.write_text(json.dumps(_witness(behind_by=2)))
    monkeypatch.setattr(rest_routes, "_GITHUB_CORRESPONDENCE_PATHS", (str(path),))

    rc = rest_routes._compute_remote_correspondence()
    assert rc["present"] is True
    assert rc["fresh"] is True
    assert rc["behind_by"] == 2

    status = rest_routes._deployment_drift_status(False, rc)
    assert status != "aligned", "P1 falsifier failed: behind_by>0 still says aligned"
    assert status == "drift_detected"


def test_fresh_zero_delta_is_aligned():
    rc = {"fresh": True, "behind_by": 0, "ahead_by": 0}
    assert rest_routes._deployment_drift_status(False, rc) == "aligned"


def test_stale_witness_is_unknown_not_aligned(tmp_path, monkeypatch):
    path = tmp_path / "github_correspondence.json"
    path.write_text(json.dumps(_witness(behind_by=0, age_s=86400 * 3)))
    monkeypatch.setattr(rest_routes, "_GITHUB_CORRESPONDENCE_PATHS", (str(path),))

    rc = rest_routes._compute_remote_correspondence()
    assert rc["fresh"] is False
    assert rest_routes._deployment_drift_status(False, rc) == "unknown"


def test_absent_witness_is_unknown_not_aligned(tmp_path, monkeypatch):
    monkeypatch.setattr(
        rest_routes,
        "_GITHUB_CORRESPONDENCE_PATHS",
        (str(tmp_path / "missing.json"),),
    )
    rc = rest_routes._compute_remote_correspondence()
    assert rc["present"] is False
    assert rc["fresh"] is False
    assert rest_routes._deployment_drift_status(False, rc) == "unknown"


def test_runtime_drift_still_detected():
    assert (
        rest_routes._deployment_drift_status(True, {"fresh": True, "behind_by": 0})
        == "drift_detected"
    )
