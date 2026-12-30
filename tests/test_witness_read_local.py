"""Witness-first vault read + local witness DSN precedence (PATCH-witness-read-2026-10-30)."""

import datetime
import json
import sys
import types

import pytest
from arifosmcp.runtime import tools
from arifosmcp.runtime.vault_postgres import PostgresVaultStore


class _Cur:
    def __init__(self, rows):
        self.rows = rows
        self.sql = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.sql = sql

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows):
        self._cur = _Cur(rows)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self._cur


def _fake_pg(monkeypatch, rows=None, fail=False):
    mod = types.ModuleType("psycopg2")

    def connect(dsn, connect_timeout=3):
        if fail:
            raise RuntimeError("no pg")
        return _Conn(rows or [])

    mod.connect = connect
    monkeypatch.setitem(sys.modules, "psycopg2", mod)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(tools, "_VAULT_LEDGER", [])
    monkeypatch.setattr(tools, "_VAULT_LOADED", False)
    for k in ("ARIFOS_WITNESS_PG_URL", "POSTGRES_URL", "DATABASE_URL"):
        monkeypatch.delenv(k, raising=False)


ROW = ("e1", "SEAL", datetime.datetime(2026, 12, 30, 12, 0), "s1", "a1", {"k": 1})


def test_witness_rows_mapped_to_ledger_shape(monkeypatch):
    monkeypatch.setenv("ARIFOS_WITNESS_PG_URL", "postgresql://x")
    _fake_pg(monkeypatch, rows=[ROW])
    out = tools._vault_events_from_witness()
    assert out == [
        {
            "id": "e1",
            "type": "SEAL",
            "timestamp": "2026-12-30T12:00:00",
            "session_id": "s1",
            "actor_id": "a1",
            "payload": json.dumps({"k": 1}),
        }
    ]


def test_no_dsn_returns_empty(monkeypatch):
    _fake_pg(monkeypatch, rows=[ROW])
    assert tools._vault_events_from_witness() == []


def test_pg_failure_returns_empty(monkeypatch):
    monkeypatch.setenv("ARIFOS_WITNESS_PG_URL", "postgresql://x")
    _fake_pg(monkeypatch, fail=True)
    assert tools._vault_events_from_witness() == []


def test_ensure_loaded_prefers_witness_over_jsonl(monkeypatch, tmp_path):
    legacy = tmp_path / "SEALED_EVENTS_v2.jsonl"
    legacy.write_text(json.dumps({"id": "legacy"}) + "\n")
    monkeypatch.setenv("ARIFOS_VAULT_PATH", str(legacy))
    monkeypatch.setenv("ARIFOS_WITNESS_PG_URL", "postgresql://x")
    _fake_pg(monkeypatch, rows=[ROW])
    tools._ensure_vault_loaded()
    assert [e["id"] for e in tools._VAULT_LEDGER] == ["e1"]


def test_ensure_loaded_falls_back_to_jsonl(monkeypatch, tmp_path):
    legacy = tmp_path / "SEALED_EVENTS_v2.jsonl"
    legacy.write_text(json.dumps({"id": "legacy"}) + "\n")
    monkeypatch.setenv("ARIFOS_VAULT_PATH", str(legacy))
    monkeypatch.setenv("ARIFOS_WITNESS_PG_URL", "postgresql://x")
    _fake_pg(monkeypatch, fail=True)
    tools._ensure_vault_loaded()
    assert [e["id"] for e in tools._VAULT_LEDGER] == ["legacy"]


def test_witness_dsn_precedence(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "cloud")
    assert PostgresVaultStore().dsn == "cloud"
    monkeypatch.setenv("ARIFOS_WITNESS_PG_URL", "local")
    assert PostgresVaultStore().dsn == "local"
    assert PostgresVaultStore(dsn="explicit").dsn == "explicit"
