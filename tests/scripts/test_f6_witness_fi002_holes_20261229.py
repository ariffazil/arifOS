"""Regression tests for every adversarial hole reported by FI-002 (2026-12-29).

Written BEFORE fixing abd0c7637 (BEFORE-FAIL / AFTER-PASS proof):
  1. missing actor_authentication -> UNWITNESSED
  2. missing act_type -> UNWITNESSED
  3. missing / malformed / unequal subject_hash, outcome_witness_hash, report_sha256 -> UNWITNESSED
  4. missing executed_by, executor_class == AGENT, or non-null agent_harness -> UNWITNESSED
  5. missing/invalid auth method or verification_status, or cross-actor verified_claims -> UNWITNESSED
  6. missing or tampered source_record_hash -> UNWITNESSED
  7. future timestamp (year 2999 or +1h) -> UNWITNESSED
  8. cross-actor verified session (agy session used for --actor arif) -> rejected
  9. cross-actor signed act_v2 token (claims.actor != expected_actor) -> rejected
 10. agent-executed --confirm (CLAUDECODE=1 / --executed-by agent:foo) -> refused (rc=2),
     and build_witness_row never produces human_witness=True under agent executor
 11. acceptance with arbitrary hashes not matching report_sha256 -> refused (rc=2)
 12. legacy row hw2-20261228T232433Z-4b5b9f2d (copied shape, missing executed_by &
     verification_status) -> UNWITNESSED under hardened _witness_status
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arifosmcp.runtime.f6 import meters as f6_meters  # noqa: E402

CLI = ROOT / "scripts" / "f6_witness_review.py"
_spec = importlib.util.spec_from_file_location("f6_witness_review_fi002", CLI)
mod = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(mod)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _seal_row(row: dict) -> dict:
    clean = {k: v for k, v in row.items() if k != "source_record_hash"}
    digest = hashlib.sha256(
        json.dumps(clean, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    clean["source_record_hash"] = digest
    return clean


def _hardened_valid_row(**overrides) -> dict:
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
        "statement": "saya semak enam meter dan terima laporan ini",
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
    }
    row.update(overrides)
    return _seal_row(row)


def _write(path: Path, row: dict) -> Path:
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return path


def _fake_bundle(tag: str = "fi002") -> dict:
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
                "result_reason": "ok",
            }
            for i in range(1, 7)
        ],
    }
    return {"report": report, "report_sha256": mod._canonical_report_sha256(report)}


def _clear_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _seed_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sid: str, actor_id: str) -> None:
    sdir = tmp_path / "sessions"
    sdir.mkdir(exist_ok=True)
    (sdir / f"{actor_id}-session.json").write_text(
        json.dumps({"session_id": sid, "actor_id": actor_id, "actor_verified": True}),
        encoding="utf-8",
    )
    rt = tmp_path / "runtime_sessions.json"
    rt.write_text(json.dumps({"sessions": {}}), encoding="utf-8")
    monkeypatch.setenv("ARIFOS_SESSION_DIRS", str(sdir))
    monkeypatch.setenv("ARIFOS_RUNTIME_SESSIONS", str(rt))


# ── Reader (_witness_status) mandatory-field holes ──────────────────────────
def test_01_missing_actor_authentication_fails(tmp_path: Path):
    row = _hardened_valid_row()
    row.pop("actor_authentication")
    row = _seal_row(row)
    assert f6_meters._witness_status(_write(tmp_path / "hw.jsonl", row))[0] == "UNWITNESSED"


def test_02_missing_act_type_fails(tmp_path: Path):
    row = _hardened_valid_row()
    row.pop("act_type")
    row = _seal_row(row)
    assert f6_meters._witness_status(_write(tmp_path / "hw.jsonl", row))[0] == "UNWITNESSED"


def test_03_missing_or_unequal_hashes_fail(tmp_path: Path):
    # missing subject_hash
    r1 = _hardened_valid_row()
    r1.pop("subject_hash")
    assert f6_meters._witness_status(_write(tmp_path / "r1.jsonl", _seal_row(r1)))[0] == "UNWITNESSED"

    # malformed report_sha256
    r2 = _hardened_valid_row(report_sha256="not-a-hash")
    assert f6_meters._witness_status(_write(tmp_path / "r2.jsonl", r2))[0] == "UNWITNESSED"

    # unequal hashes
    r3 = _hardened_valid_row(outcome_witness_hash="b" * 64)
    assert f6_meters._witness_status(_write(tmp_path / "r3.jsonl", r3))[0] == "UNWITNESSED"


def test_04_missing_or_agent_executed_by_fails(tmp_path: Path):
    # missing executed_by
    r1 = _hardened_valid_row()
    r1.pop("executed_by")
    assert f6_meters._witness_status(_write(tmp_path / "r1.jsonl", _seal_row(r1)))[0] == "UNWITNESSED"

    # executor_class == AGENT
    r2 = _hardened_valid_row(
        executed_by={
            "executor_id": "agent:agy",
            "executor_class": "AGENT",
            "agent_harness": "agy",
        }
    )
    assert f6_meters._witness_status(_write(tmp_path / "r2.jsonl", r2))[0] == "UNWITNESSED"

    # non-null agent_harness even with HUMAN_TTY
    r3 = _hardened_valid_row(
        executed_by={
            "executor_id": "os:arif",
            "executor_class": "HUMAN_TTY",
            "agent_harness": "claude-code",
        }
    )
    assert f6_meters._witness_status(_write(tmp_path / "r3.jsonl", r3))[0] == "UNWITNESSED"


def test_05_auth_method_status_and_actor_claims_required(tmp_path: Path):
    # missing verification_status
    auth_no_status = dict(_hardened_valid_row()["actor_authentication"])
    auth_no_status.pop("verification_status")
    r1 = _hardened_valid_row(actor_authentication=auth_no_status)
    assert f6_meters._witness_status(_write(tmp_path / "r1.jsonl", r1))[0] == "UNWITNESSED"

    # cross-actor session_actor_id mismatch
    auth_other = dict(_hardened_valid_row()["actor_authentication"])
    auth_other["verified_claims"] = {
        "session_id": "SEAL-1122334455667788",
        "session_actor_id": "agy",
        "actor_verified": True,
    }
    r2 = _hardened_valid_row(actor_authentication=auth_other)
    assert f6_meters._witness_status(_write(tmp_path / "r2.jsonl", r2))[0] == "UNWITNESSED"


def test_06_missing_or_tampered_source_record_hash_fails(tmp_path: Path):
    r1 = _hardened_valid_row()
    r1.pop("source_record_hash")
    assert f6_meters._witness_status(_write(tmp_path / "r1.jsonl", r1))[0] == "UNWITNESSED"

    r2 = _hardened_valid_row()
    r2["statement"] = "tampered after hashing"
    assert f6_meters._witness_status(_write(tmp_path / "r2.jsonl", r2))[0] == "UNWITNESSED"


def test_07_future_timestamp_fails(tmp_path: Path):
    r_2999 = _hardened_valid_row(at="2999-01-01T00:00:00+00:00", expires_at=None)
    assert f6_meters._witness_status(_write(tmp_path / "r2999.jsonl", r_2999))[0] == "UNWITNESSED"

    future_1h = (_now_utc() + timedelta(hours=1)).isoformat(timespec="seconds")
    r_1h = _hardened_valid_row(at=future_1h, expires_at=None)
    assert f6_meters._witness_status(_write(tmp_path / "r1h.jsonl", r_1h))[0] == "UNWITNESSED"


# ── Writer (f6_witness_review.py) cross-actor, agent, and hash holes ────────
def test_08_cross_actor_session_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _clear_agent_env(monkeypatch)
    _seed_session(tmp_path, monkeypatch, "SEAL-2233445566778899", actor_id="agy")
    ok, reason, _ = mod.verify_auth_evidence(
        "authenticated_session",
        "session:SEAL-2233445566778899",
        expected_actor="arif",
    )
    assert ok is False
    assert "MISMATCH" in reason

    bundle = _fake_bundle("xactor")
    h = bundle["report_sha256"]
    row = mod.build_witness_row(
        act_type="acceptance",
        statement="cubaan guna sesi agy",
        actor="arif",
        subject_id=f"f6_meter_report:{h[:8]}",
        subject_hash=h,
        outcome_witness_id=f"f6_meter_report:{h[:8]}",
        outcome_witness_hash=h,
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-2233445566778899",
        report=bundle["report"],
        report_sha256=h,
    )
    assert row["human_witness"] is False
    assert row["actor_authentication"]["authenticated"] is False


def test_09_cross_actor_signed_act_v2_rejected(monkeypatch: pytest.MonkeyPatch):
    import arifosmcp.runtime.act_token as act_token_mod

    monkeypatch.setattr(
        act_token_mod,
        "verify_act",
        lambda token, **kw: {
            "av": True,
            "actor": "other-agent",
            "sid": "SEAL-1111222233334444",
            "kid": "k1",
        },
    )
    ok, reason, _ = mod.verify_auth_evidence(
        "authenticated_signed",
        "act_v2.aaa.bbb",
        expected_actor="arif",
    )
    assert ok is False
    assert "MISMATCH" in reason


def test_10_agent_executor_confirm_refused_and_never_qualifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_agent_env(monkeypatch)
    _seed_session(tmp_path, monkeypatch, "SEAL-3344556677889900", actor_id="arif")
    monkeypatch.setenv("CLAUDECODE", "1")
    ledger = tmp_path / "hw.jsonl"
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    bundle = _fake_bundle("agent")
    h = bundle["report_sha256"]

    rc = mod.confirm(
        "saya terima bagi pihak arif",
        "arif",
        act_type="acceptance",
        subject_id=f"f6_meter_report:{h[:8]}",
        subject_hash=h,
        outcome_witness_id=f"f6_meter_report:{h[:8]}",
        outcome_witness_hash=h,
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-3344556677889900",
        report_bundle=bundle,
    )
    assert rc == 2
    assert not ledger.exists()

    row = mod.build_witness_row(
        act_type="acceptance",
        statement="saya terima bagi pihak arif",
        actor="arif",
        subject_id=f"f6_meter_report:{h[:8]}",
        subject_hash=h,
        outcome_witness_id=f"f6_meter_report:{h[:8]}",
        outcome_witness_hash=h,
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-3344556677889900",
        report=bundle["report"],
        report_sha256=h,
    )
    assert row["human_witness"] is False
    assert row["provenance"]["qualification"] == "NOT_QUALIFIED:AGENT_EXECUTOR_DISQUALIFIED"


def test_11_acceptance_with_mismatched_hashes_without_bind_flag_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _clear_agent_env(monkeypatch)
    _seed_session(tmp_path, monkeypatch, "SEAL-4455667788990011", actor_id="arif")
    ledger = tmp_path / "hw.jsonl"
    monkeypatch.setenv("ARIFOS_HUMAN_WITNESS", str(ledger))
    bundle = _fake_bundle("hashcheck")
    wrong = "f" * 64

    rc = mod.confirm(
        "hash salah",
        "arif",
        act_type="acceptance",
        subject_id="f6_meter_report:wrong",
        subject_hash=wrong,
        outcome_witness_id="f6_meter_report:wrong",
        outcome_witness_hash=wrong,
        auth_method="authenticated_session",
        auth_evidence="session:SEAL-4455667788990011",
        report_bundle=bundle,
        bind_report_as_outcome=False,
    )
    assert rc == 2
    assert not ledger.exists()


def test_12_legacy_hw2_20261228_row_fails_hardened_reader(tmp_path: Path):
    """Exact shape of live hw2-20261228T232433Z-4b5b9f2d lacks executed_by & verification_status."""
    legacy_row = {
        "schema_version": "human_witness.v2",
        "record_id": "hw2-20261228T232433Z-4b5b9f2d",
        "recorded_at": _now_utc().isoformat(timespec="seconds"),
        "effective_at": _now_utc().isoformat(timespec="seconds"),
        "at": _now_utc().isoformat(timespec="seconds"),
        "event": "f6_meter_review",
        "actor_id": "arif",
        "actor_class": "HUMAN",
        "actor_authentication": {
            "method": "authenticated_session",
            "evidence": "F13 in-session directive, agy/FI-009 session SEAL-cc0aad1c6f54419d @ 2026-12-29T07:24+08:00",
            "authenticated": True,
        },
        "act_type": "acceptance",
        "subject_type": "f6_meter_report",
        "subject_id": "f6_meter_report:d6983344",
        "subject_hash": "d698334448b0d4e3694f55a3c17e492b546301dcf6441dd7f355d44e1bc389a4",
        "outcome_witness_id": "f6_meter_report:d6983344",
        "outcome_witness_hash": "d698334448b0d4e3694f55a3c17e492b546301dcf6441dd7f355d44e1bc389a4",
        "decision": "ACCEPT",
        "statement": "aku ARIF FAZIL, manusia bermaruah",
        "test": False,
        "expires_at": None,
        "human_witness": True,
        "report_sha256": "d698334448b0d4e3694f55a3c17e492b546301dcf6441dd7f355d44e1bc389a4",
    }
    legacy_row = _seal_row(legacy_row)
    assert (
        f6_meters._witness_status(_write(tmp_path / "legacy.jsonl", legacy_row))[0]
        == "UNWITNESSED"
    )
