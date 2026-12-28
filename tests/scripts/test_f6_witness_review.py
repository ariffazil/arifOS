"""F6 witness CLI — the human-confirm half of the F6 lane.

Hermetic: ARIFOS_HUMAN_WITNESS redirects the ledger; evaluate_all is exercised
read-only against live (absent) production ledgers, which is exactly the
UNMEASURED path. The tool must never fabricate a witness: no statement, no row.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "f6_witness_review.py"


def _run(env_extra: dict, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    for key in (
        "CLAUDECODE",
        "CLAUDE_CODE",
        "CODEX_CI",
        "CODEX_SESSION",
        "OPENCODE",
        "OPENCODE_SESSION",
        "HERMES_SESSION",
        "AGY_SESSION_ID",
        "ANTIGRAVITY_CLI",
        "GEMINI_CLI",
        "ARIFOS_AGENT_HARNESS",
        "ARIFOS_ACTOR_ID",
    ):
        env.pop(key, None)
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(CLI), *args], capture_output=True, text=True, env=env
    )


def _seed_verified_session(tmp_path: Path, sid: str = "SEAL-1122334455667788") -> dict[str, str]:
    sdir = tmp_path / "sessions"
    sdir.mkdir(exist_ok=True)
    (sdir / "arif-session.json").write_text(
        json.dumps({"session_id": sid, "actor_id": "arif", "actor_verified": True}),
        encoding="utf-8",
    )
    rt = tmp_path / "runtime_sessions.json"
    rt.write_text(json.dumps({"sessions": {}}), encoding="utf-8")
    return {
        "ARIFOS_SESSION_DIRS": str(sdir),
        "ARIFOS_RUNTIME_SESSIONS": str(rt),
    }


def test_render_writes_nothing(tmp_path: Path):
    witness = tmp_path / "human_witness.jsonl"
    p = _run({"ARIFOS_HUMAN_WITNESS": str(witness)})
    assert p.returncode == 0, p.stderr
    assert "machine proposes" in p.stdout
    assert "report sha256:" in p.stdout
    assert not witness.exists()  # render is read-only


def test_confirm_without_statement_is_refused(tmp_path: Path):
    witness = tmp_path / "human_witness.jsonl"
    p = _run({"ARIFOS_HUMAN_WITNESS": str(witness)}, "--confirm")
    assert p.returncode == 2
    assert "REFUSED" in p.stderr
    assert not witness.exists()  # no statement, no row — never fabricated


def test_confirm_records_verbatim_human_statement(tmp_path: Path):
    witness = tmp_path / "human_witness.jsonl"
    words = "Saya dah baca enam meter ini; M1 fail unsigned commits ialah keadaan sebenar."
    p = _run(
        {"ARIFOS_HUMAN_WITNESS": str(witness)},
        "--confirm",
        "--statement",
        words,
        "--actor",
        "arif",
    )
    assert p.returncode == 0, p.stderr
    assert "WITNESS_RECORDED" in p.stdout
    rows = [json.loads(l) for l in witness.read_text().splitlines() if l.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["statement"] == words  # verbatim, not paraphrased
    assert row["actor_class"] == "HUMAN"
    assert row["event"] == "f6_meter_review"
    assert len(row["report_sha256"]) == 64
    assert row["at"]
    assert isinstance(row["executed_by"], dict)


def test_recorded_row_flips_witness_axis_to_reviewed(tmp_path: Path):
    """Bare statement stays UNWITNESSED; verified bound acceptance flips to REVIEWED."""
    sys.path.insert(0, str(ROOT))
    from arifosmcp.runtime.f6.meters import _witness_status

    witness = tmp_path / "human_witness.jsonl"
    # Bare confirm writes a non-qualifying statement -> must NOT flip to REVIEWED.
    p_bare = _run(
        {"ARIFOS_HUMAN_WITNESS": str(witness)},
        "--confirm",
        "--statement",
        "reviewed",
    )
    assert p_bare.returncode == 0, p_bare.stderr
    status_bare, reason_bare = _witness_status(witness)
    assert status_bare == "UNWITNESSED", reason_bare

    # Properly bound acceptance with verified session DOES flip to REVIEWED.
    sid = "SEAL-1122334455667788"
    sess_env = _seed_verified_session(tmp_path, sid)
    snap = tmp_path / "frozen.json"
    p_freeze = _run({"ARIFOS_HUMAN_WITNESS": str(witness), **sess_env}, "--freeze-to", str(snap))
    assert p_freeze.returncode == 0, p_freeze.stderr

    p_ok = _run(
        {"ARIFOS_HUMAN_WITNESS": str(witness), **sess_env},
        "--confirm",
        "--act-type",
        "acceptance",
        "--report-file",
        str(snap),
        "--bind-report-as-outcome",
        "--auth-method",
        "authenticated_session",
        "--auth-evidence",
        f"session:{sid}",
        "--statement",
        "saya dah semak enam meter ini",
    )
    assert p_ok.returncode == 0, p_ok.stderr
    status, reason = _witness_status(witness)
    assert status == "REVIEWED", reason
