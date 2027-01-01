"""Verify that content-returning reads require a cryptographically verified actor.

Covers the three read surfaces gated by this change:
  arif_memory  — every mode that returns stored content
  arif_report  — inbox / ack / flush / stats
  arifos://bootstrap — federation knowledge-graph context

Contract: a verified actor is a caller presenting a signed ACT (av=true) in the
Authorization header. A session_id merely existing is NOT verification; neither
is an actor_id string in the payload. Those can be typed by anyone.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "arifosmcp"


def _load(name: str, relpath: str):
    spec = importlib.util.spec_from_file_location(name, PKG / relpath)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mem():
    return _load("t_memory_gate", "tools/memory.py")


@pytest.fixture
def res():
    return _load("t_resources_ext", "runtime/fastmcp_ext/resources.py")


# ── arif_memory ────────────────────────────────────────────────────────────

CONTENT_MODES = [
    "recall", "search", "context", "cognitive_recall", "graph_query", "graph_get",
    "cognitive_cross_session", "init_recall", "audit", "contradict_scan",
    "contradict_status", "list", "stats",
]


def _no_token(monkeypatch):
    """Simulate an inbound call with NO Authorization header (anonymous)."""
    monkeypatch.setattr(
        sys.modules["arifosmcp.tools.memory"],
        "_verified_reader",
        lambda: False,
        raising=True,
    )


def test_memory_gate_function_exists(mem):
    assert callable(getattr(mem, "_verified_reader", None))


@pytest.mark.parametrize("mode", CONTENT_MODES)
def test_memory_content_mode_denies_without_verified_actor(mem, monkeypatch, mode):
    _no_token(monkeypatch)
    # A claimed name (even a real one) and a session id must not satisfy the gate.
    out = mem.arif_memory_recall(
        mode=mode, query="x", actor_id="ARIF", session_id="sess-anyone-can-type-this"
    )
    body = out.get("result", out) if isinstance(out, dict) else out
    assert "verified_actor_required" in str(out), f"{mode}: no marker in response"
    results = None
    if isinstance(body, dict):
        results = body.get("results") or (body.get("result") or {}).get("results")
    assert not results, f"{mode}: content leaked without verified actor"


def test_memory_verified_actor_still_reads(mem, monkeypatch):
    """POSITIVE CONTROL — if this fails the patch is wrong, not the test."""
    monkeypatch.setattr(sys.modules["arifosmcp.tools.memory"], "_verified_reader", lambda: True)
    out = mem.arif_memory_recall(mode="recall", query="x", actor_id="verified-agent", session_id="s1")
    assert "verified_actor_required" not in str(out)


# ── arif_report ─────────────────────────────────────────────────────────────

REPORT_READ_MODES = ["inbox", "ack", "flush", "stats"]


@pytest.mark.parametrize("mode", REPORT_READ_MODES)
def test_report_read_mode_denies_without_verified_actor(mode):
    tools = sys.modules.get("t_tools_gate") or _load("t_tools_gate", "runtime/tools.py")
    sys.modules["t_tools_gate"] = tools
    original = tools._caller_verified
    tools._caller_verified = lambda: False
    try:
        out = _run(tools._arif_report(mode=mode, session_id="sess-anyone-can-type-this", actor_id="ARIF"))
    finally:
        tools._caller_verified = original
    assert "verified_actor_required" in str(out), f"{mode}: no marker"
    assert not _extract_list(out), f"{mode}: content leaked"


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def _extract_list(out):
    body = out.get("result", out) if isinstance(out, dict) else out
    for k in ("reports", "items", "entries", "messages", "results", "inbox"):
        if isinstance(body, dict) and body.get(k):
            return body[k]
    return None


# ── arifos://bootstrap ──────────────────────────────────────────────────────

class _FakeMCP:
    def __init__(self):
        self.resources = {}

    def add_resource(self, r):
        self.resources[r.uri] = r

    def resource(self, uri, **kw):
        def deco(fn):
            self.resources[uri] = fn
            return fn

        return deco


def test_bootstrap_denies_without_verified_actor(monkeypatch):
    boot = _load("t_bootstrap", "resources/bootstrap.py")
    # register_bootstrap must be function-backed so a gate can run per request.
    mcp = _FakeMCP()
    boot.register_bootstrap(mcp)
    handler = mcp.resources["arifos://bootstrap"]
    assert callable(handler), "bootstrap must be served by a handler, not a static TextResource"
    sys.modules["arifosmcp.resources.bootstrap"] = boot
    monkeypatch.setattr(boot, "_verified_reader", lambda: False, raising=True)
    out = _run(handler())
    assert "verified_actor_required" in str(out)
    assert "[IDENTITY]" not in str(out) and "ROOTKEY" not in str(out)


def test_bootstrap_verified_actor_still_reads(monkeypatch):
    boot = sys.modules["t_bootstrap"]
    mcp = _FakeMCP()
    boot.register_bootstrap(mcp)
    handler = mcp.resources["arifos://bootstrap"]
    monkeypatch.setattr(boot, "_verified_reader", lambda: True, raising=True)
    out = _run(handler())
    assert "[IDENTITY]" in str(out)


# ── typed names are never verification ──────────────────────────────────────

@pytest.mark.parametrize("claimed", ["ARIF", "arif", "hermes-asi", "Muhammad Arif bin Fazil", "F13"])
def test_claimed_names_do_not_verify(mem, monkeypatch, claimed):
    _no_token(monkeypatch)
    out = mem.arif_memory_recall(mode="recall", query="x", actor_id=claimed, session_id="s")
    assert "verified_actor_required" in str(out)
