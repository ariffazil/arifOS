"""F6 human-witness hardening regression suite (2026-12-29).

Pins all 6 requirements from the external audit:
  1. `_witness_status` only accepts human_witness=True, decision=ACCEPT,
     not test, authenticated (when present), and unexpired.
  2. Frozen report snapshots bind the exact displayed hash during confirm;
     mismatched or tampered hashes are refused with nothing written.
  3. Executor metadata (`executed_by`) is recorded separately from `actor_id`.
  4. `auth_evidence` is verified against real session records, Ed25519 ACT
     tokens, or live TTY — free text is rejected.
  5. Interactive zero-flag/zero-quote flow (`interactive()` / `f6_witness.py`).
  6. Mandatory negative tests: REJECT, DEFER, fake auth, and wrong hash all
     fail to become PASS / REVIEWED.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arifosmcp.runtime.f6 import meters as f6_meters  # noqa: E402

CLI = ROOT / "scripts" / "f6_witness_review.py"
INTERACTIVE_CLI = ROOT / "scripts" / "f6_witness.py"

_spec = importlib.util.spec_from_file_location("f6_witness_review_harden", CLI)
mod = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(mod)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _valid_row(**overrides) -> dict:
    now = _now_utc()
    h = "a" * 64
    row = {
        "schema_version": "human_witness.v2",
        "at": now.isoformat(timespec="seconds"),
        "actor_id": "arif",
        "actor_class": "HUMAN",
        "human_witness": True,
        "decision": "ACCEPT",
        "act_type": "acceptance",
        "test": False,
        "expires_at": (now + timedelta(days=7)).isoformat(timespec="seconds"),
        "subject_id": f"f6_meter_report:{h[:8]}",
        "subject_hash": h,
        "outcome_witness_id": f"f6_meter_report:{h[:8]}",
        "outcome_witness_hash": h,
        "report_sha256": h,
        "actor_authentication": {
            "method": "authenticated_session",
            "evidence": "session:SEAL-1122334455667788",
            "authenticated": True,
            "verification_status": "VERIFIED_SESSION",
            "verified_claims": {
                "session_id": "SEAL-1122334455667788",
                "session_actor_id": "arif",
                "actor_verified": True,
            },
        },
        "executed_by": {
            "executor_id": "os:arif",
            "executor_class": "HUMAN_TTY",
            "os_user": "arif",
            "uid": 1000,
            "interactive_tty": True,
            "tty": "/dev/pts/1",
            "ssh_session": True,
            "agent_harness": None,
            "pid": 1234,
        },
        "statement": "saya semak dan terima 6 meter",
    }
    row.update(overrides)
    clean = {k: v for k, v in row.items() if k != "source_record_hash"}
    clean["source_record_hash"] = hashlib.sha256(
        json.dumps(clean, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return clean


def _write_ledger(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _fake_report_bundle(tag: str = "r1") -> dict:
    report = {
        "schema": "arifos.f6.meters.v1",
        "generated_at": "2026-12-29T00:00:00+00:00",
        "f6_overall": "UNPROVEN",
        "f6_floor_status": "UNMEASURED",
        "witness_states": ["UNWITNESSED"],
        "tag": tag,
        "meters": [
            {
                "meter_id": f"M{i}_test",
                "result": "PASS",
                "measurement": "MEASURED",
                "witness": "UNWITNESSED",
                "result_reason": f"ok-{tag}",
            }
            for i in range(1, 7)
        ],
    }
    return {"report": report, "report_sha256": mod._canonical_report_sha256(report)}


def _setup_session_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str = "SEAL-aabbccddeeff0011", *, verified: bool = True, expired: bool = False) -> Path:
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
        monkeypatch.delenv(key, raising=False)
    sdir = tmp_path / "sessions"
    sdir.mkdir(exist_ok=True)
    rec: dict = {
        "session_id": sid,
        "actor_id": "arif",
        "actor_verified": verified,
    }
    if expired:
        rec["expires_at"] = (_now_utc() - timedelta(hours=1)).isoformat(timespec="seconds")
    (sdir / "arif-session.json").write_text(json.dumps(rec), encoding="utf-8")
    rt = tmp_path / "runtime_sessions.json"
    rt.write_text(json.dumps({"sessions": {}}), encoding="utf-8")
    monkeypatch.setenv("ARIFOS_SESSION_DIRS", str(sdir))
    monkeypatch.setenv("ARIFOS_RUNTIME_SESSIONS", str(rt))
    return rt


# ── Requirement 1 & 6: _witness_status fail-closed checks ───────────────────
def test_witness_status_rejects_reject_after_accept(tmp_path: Path):
    ledger = _write_ledger(
        tmp_path / "hw.jsonl",
        [_valid_row(), _valid_row(decision="REJECT", act_type="rejection", human_witness=False)],
    )
    status, reason = f6_meters._witness_status(ledger)
    assert status == "UNWITNESSED"
    assert "human_witness" in reason or "REJECT" in reason

    # Even if someone forged human_witness=True on a REJECT row, decision blocks it.
    ledger2 = _write_ledger(
        tmp_path / "hw2.jsonl",
        [_valid_row(), _valid_row(decision="REJECT", act_type="rejection", human_witness=True)],
    )
    status2, reason2 = f6_meters._witness_status(ledger2)
    assert status2 == "UNWITNESSED"
    assert "REJECT" in reason2


def test_witness_status_rejects_defer_after_accept(tmp_path: Path):
    ledger = _write_ledger(
        tmp_path / "hw.jsonl",
        [_valid_row(), _valid_row(decision="DEFER", act_type="deferral", human_witness=True)],
    )
    status, reason = f6_meters._witness_status(ledger)
    assert status == "UNWITNESSED"
    assert "DEFER" in reason


def test_witness_status_rejects_test_record(tmp_path: Path):
    ledger = _write_ledger(tmp_path / "hw.jsonl", [_valid_row(test=True)])
    status, reason = f6_meters._witness_status(ledger)
    assert status == "UNWITNESSED"
    assert "test" in reason.lower()


def test_witness_status_rejects_note_and_unauthenticated_rows(tmp_path: Path):
    ledger_note = _write_ledger(
        tmp_path / "note.jsonl",
        [_valid_row(decision="NOTE", act_type="statement", human_witness=False)],
    )
    assert f6_meters._witness_status(ledger_note)[0] == "UNWITNESSED"

    ledger_unauth = _write_ledger(
        tmp_path / "unauth.jsonl",
        [_valid_row(actor_authentication={"method": "authenticated_session", "authenticated": False})],
    )
    assert f6_meters._witness_status(ledger_unauth)[0] == "UNWITNESSED"


def test_witness_status_respects_expires_at(tmp_path: Path):
    expired = _write_ledger(
        tmp_path / "exp.jsonl",
        [_valid_row(expires_at=(_now_utc() - timedelta(minutes=5)).isoformat(timespec="seconds"))],
    )
    status, reason = f6_meters._witness_status(expired)
    assert status == "STALE"
    assert "expired" in reason.lower()

    fresh = _write_ledger(tmp_path / "ok.jsonl", [_valid_row()])
    assert f6_meters._witness_status(fresh)[0] == "REVIEWED"


def test_evaluate_all_is_not_pass_after_reject_row(tmp_path: Path):
    ledger = _write_ledger(
        tmp_path / "hw.jsonl",
        [_valid_row(), _valid_row(decision="REJECT", act_type="rejection", human_witness=False)],
    )
    out = f6_meters.evaluate_all(witness_path=ledger)
    assert out["f6_floor_status"] != "PASS"
    assert "REVIEWED" not in out["witness_states"]


# ── Requirement 2 & 6: frozen report hash binding ───────────────────────────
def test_frozen_report_binds_exact_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0011")
    snap = tmp_path / "frozen.json"
    bundle = _fake_report_bundle("exact")
    mod.write_report_snapshot(bundle, snap)
    loaded = mod.load_report_snapshot(snap)
    assert loaded["report_sha256"] == bundle["report_sha256"]

    ledger = tmp_path / "hw.jsonl"
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    rc = mod.confirm(
        "saya terima laporan ini",
        "arif",
        act_type="acceptance",
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-aabbccddeeff0011",
        report_bundle=loaded,
        expected_report_hash=bundle["report_sha256"],
        bind_report_as_outcome=True,
    )
    assert rc == 0
    row = json.loads(ledger.read_text().splitlines()[-1])
    assert row["subject_hash"] == row["outcome_witness_hash"] == row["report_sha256"] == bundle["report_sha256"]


def test_mismatched_expected_report_hash_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0011")
    bundle = _fake_report_bundle("one")
    ledger = tmp_path / "hw.jsonl"
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    rc = mod.confirm(
        "saya terima",
        "arif",
        act_type="acceptance",
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-aabbccddeeff0011",
        report_bundle=bundle,
        expected_report_hash="0" * 64,
        bind_report_as_outcome=True,
    )
    assert rc == 2
    assert not ledger.exists()


def test_mismatched_subject_hash_with_bind_outcome_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0011")
    bundle = _fake_report_bundle("two")
    ledger = tmp_path / "hw.jsonl"
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    rc = mod.confirm(
        "saya terima",
        "arif",
        act_type="acceptance",
        subject_hash="f" * 64,
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-aabbccddeeff0011",
        report_bundle=bundle,
        bind_report_as_outcome=True,
    )
    assert rc == 2
    assert not ledger.exists()


def test_tampered_frozen_snapshot_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    snap = tmp_path / "tampered.json"
    bundle = _fake_report_bundle("clean")
    mod.write_report_snapshot(bundle, snap)
    data = json.loads(snap.read_text(encoding="utf-8"))
    data["report"]["tag"] = "tampered"
    snap.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(mod.WitnessBindingError, match="FROZEN_REPORT_HASH_MISMATCH"):
        mod.load_report_snapshot(snap)

    ledger = tmp_path / "hw.jsonl"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["ARIFOS_HUMAN_WITNESS"] = str(ledger)
    p = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--confirm",
            "--act-type",
            "acceptance",
            "--report-file",
            str(snap),
            "--bind-report-as-outcome",
            "--statement",
            "saya terima",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert p.returncode == 2
    assert "FROZEN_REPORT_HASH_MISMATCH" in p.stderr
    assert not ledger.exists()


# ── Requirement 3: executor recorded separately & agent refused ────────────
def test_executor_recorded_separately_under_agent_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0011")
    monkeypatch.setenv("CLAUDECODE", "1")
    ledger = tmp_path / "hw.jsonl"
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    bundle = _fake_report_bundle("exec")
    h = bundle["report_sha256"]
    rc = mod.confirm(
        "arah atas nama arif",
        "arif",
        act_type="acceptance",
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-aabbccddeeff0011",
        report_bundle=bundle,
        bind_report_as_outcome=True,
    )
    assert rc == 2
    assert not ledger.exists()

    row = mod.build_witness_row(
        act_type="acceptance",
        statement="arah atas nama arif",
        actor="arif",
        subject_id=f"f6_meter_report:{h[:8]}",
        subject_hash=h,
        outcome_witness_id=f"f6_meter_report:{h[:8]}",
        outcome_witness_hash=h,
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-aabbccddeeff0011",
        report=bundle["report"],
        report_sha256=h,
    )
    assert row["actor_id"] == "arif"
    assert row["human_witness"] is False
    assert row["executed_by"]["executor_class"] == "AGENT"
    assert row["executed_by"]["agent_harness"] == "claude-code"
    assert row["provenance"]["delegated_execution"] is True
    assert row["provenance"]["qualification"] == "NOT_QUALIFIED:AGENT_EXECUTOR_DISQUALIFIED"


# ── Requirement 4 & 6: real auth_evidence verification ──────────────────────
def test_fake_auth_rejected_on_production_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0011", verified=False)
    prod = tmp_path / "prod.jsonl"
    monkeypatch.setattr(mod, "WITNESS_PATH", prod)
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(prod))
    bundle = _fake_report_bundle("auth")

    for method, evidence in (
        ("authenticated_session", "apa-apa teks"),
        ("authenticated_session", "SEAL-deadbeef00000000"),
        ("authenticated_session", "session:SEAL-aabbccddeeff0011"),  # actor_verified=False
        ("authenticated_signed", "fake-sig"),
    ):
        rc = mod.confirm(
            "saya terima",
            "arif",
            act_type="acceptance",
            auth_method=method,
            auth_evidence=evidence,
            report_bundle=bundle,
            bind_report_as_outcome=True,
        )
        assert rc == 2, (method, evidence)
    assert not prod.exists()


def test_verified_session_qualifies_and_non_tty_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0011", verified=True)
    ok, status, meta = mod.verify_auth_evidence(
        "authenticated_session", "session:SEAL-aabbccddeeff0011"
    )
    assert ok is True
    assert status == "VERIFIED_SESSION"
    assert meta and meta["session_id"] == "SEAL-aabbccddeeff0011"

    # Expired session fails
    _setup_session_env(tmp_path, monkeypatch, "SEAL-aabbccddeeff0099", verified=True, expired=True)
    ok_exp, status_exp, _ = mod.verify_auth_evidence(
        "authenticated_session", "session:SEAL-aabbccddeeff0099"
    )
    assert ok_exp is False
    assert status_exp == "SESSION_EXPIRED"

    # authenticated_tty rejected when not interactive
    ok_tty, status_tty, _ = mod.verify_auth_evidence(
        "authenticated_tty",
        "tty:/dev/pts/9 user=root",
        tty_info={"interactive_tty": False, "tty": None, "agent_harness": None},
    )
    assert ok_tty is False
    assert status_tty == "TTY_NOT_INTERACTIVE"


# ── Requirement 5: interactive zero-flag / zero-quote flow ──────────────────
def _fake_tty() -> dict:
    return {
        "executor_id": "os:arif",
        "executor_class": "HUMAN_TTY",
        "os_user": "arif",
        "uid": 1000,
        "interactive_tty": True,
        "tty": "/dev/pts/99",
        "tty_verified": True,
        "ssh_session": True,
        "agent_harness": None,
        "pid": 12345,
    }


def test_interactive_accept_cancel_reject_defer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ledger = tmp_path / "prod_hw.jsonl"
    monkeypatch.setattr(mod, "WITNESS_PATH", ledger)
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    bundle = _fake_report_bundle("interactive")

    # Empty input cancels and writes nothing
    assert (
        mod.interactive(input_fn=lambda _p: "   ", report_bundle=bundle, tty_info_override=_fake_tty())
        == 0
    )
    assert not ledger.exists()

    # Accept binds exact frozen hash & qualifies
    assert (
        mod.interactive(
            input_fn=lambda _p: "aku dah semak 6 meter ini, terima",
            report_bundle=bundle,
            tty_info_override=_fake_tty(),
        )
        == 0
    )
    row = json.loads(ledger.read_text().splitlines()[-1])
    assert row["human_witness"] is True
    assert row["decision"] == "ACCEPT"
    assert row["executed_by"]["executor_class"] == "HUMAN_TTY"
    assert row["subject_hash"] == row["outcome_witness_hash"] == bundle["report_sha256"]
    assert f6_meters._witness_status(ledger)[0] == "REVIEWED"

    # REJECT flips witness status to UNWITNESSED
    assert (
        mod.interactive(
            input_fn=lambda _p: "REJECT: M1 tak jelas",
            report_bundle=bundle,
            tty_info_override=_fake_tty(),
        )
        == 0
    )
    row_rej = json.loads(ledger.read_text().splitlines()[-1])
    assert row_rej["decision"] == "REJECT"
    assert row_rej["human_witness"] is False
    assert f6_meters._witness_status(ledger)[0] == "UNWITNESSED"

    # DEFER flips witness status to UNWITNESSED
    assert (
        mod.interactive(
            input_fn=lambda _p: "DEFER: tunggu esok",
            report_bundle=bundle,
            tty_info_override=_fake_tty(),
        )
        == 0
    )
    row_def = json.loads(ledger.read_text().splitlines()[-1])
    assert row_def["decision"] == "DEFER"
    assert row_def["human_witness"] is False
    assert f6_meters._witness_status(ledger)[0] == "UNWITNESSED"


def test_interactive_refused_without_tty_and_in_agent_env(tmp_path: Path):
    ledger = tmp_path / "hw.jsonl"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["ARIFOS_HUMAN_WITNESS"] = str(ledger)
    p = subprocess.run(
        [sys.executable, str(INTERACTIVE_CLI)],
        input="aku terima\n",
        capture_output=True,
        text=True,
        env=env,
    )
    assert p.returncode == 2
    assert "REFUSED" in p.stderr
    assert not ledger.exists()

    agent_tty = _fake_tty()
    agent_tty["agent_harness"] = "agy"
    assert mod.interactive(input_fn=lambda _p: "terima", tty_info_override=agent_tty) == 2
