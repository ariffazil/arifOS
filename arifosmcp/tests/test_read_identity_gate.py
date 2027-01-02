"""Content reads require a cryptographically verified actor.

Surfaces covered:
  arif_memory        — every mode that returns stored content (router-level)
  arif_report        — inbox / ack / flush / stats
  arifos://bootstrap — federation knowledge-graph context

Verified actor == signed ACT (av=true) in the Authorization header. A session_id
that merely exists is NOT verification; neither is an actor_id string in the
payload. Either can be supplied by any caller.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "arifosmcp"


def _load(name: str, relpath: str):
    spec = importlib.util.spec_from_file_location(name, PKG / relpath)
    assert spec and spec.loader, f"cannot load {relpath}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def tools():
    return _load("arifosmcp.runtime.tools", "runtime/tools.py")


@pytest.fixture(scope="module")
def boot():
    return _load("arifosmcp.resources.bootstrap", "resources/bootstrap.py")


# ── proof function ──────────────────────────────────────────────────────────

def test_proof_function_ignores_payload(monkeypatch):
    """No Authorization header -> not verified, regardless of payload fields.
    Outside a request, get_http_headers raises -> False."""
    tools = sys.modules["arifosmcp.runtime.tools"]
    assert tools._caller_verified() is False


def _make_stripping_headers(token: str):
    """Mirror FastMCP 4.x get_http_headers: strip 'authorization' unless requested."""

    def _fake(include_all: bool = False, include: set[str] | None = None):
        inc = {h.lower() for h in (include or ())}
        if include_all or "authorization" in inc:
            return {"authorization": f"Bearer {token}"}
        return {}

    return _fake


def test_proof_function_accepts_signed_token(monkeypatch):
    """A verified ACT in the header passes even with FastMCP default header stripping."""
    tools = sys.modules["arifosmcp.runtime.tools"]
    import arifosmcp.runtime.act_token as act

    monkeypatch.setattr(
        act, "verify_act", lambda token, expected_actor=None, **kw: {"av": True, "actor": "verified-agent"}
    )
    import fastmcp.server.dependencies as deps

    monkeypatch.setattr(deps, "get_http_headers", _make_stripping_headers("act_v1.x.y"))
    assert tools._caller_verified() is True


def test_all_header_readers_request_authorization(monkeypatch, boot):
    """Regression: FastMCP strips 'authorization' unless include={'authorization'} is passed."""
    tools = sys.modules["arifosmcp.runtime.tools"]
    import arifosmcp.runtime.act_token as act
    import fastmcp.server.dependencies as deps

    monkeypatch.setattr(
        act,
        "verify_act",
        lambda token, expected_actor=None, **kw: {"av": True, "actor": "opencode", "actor_id": "opencode"},
    )
    monkeypatch.setattr(deps, "get_http_headers", _make_stripping_headers("act_v2.real.sig"))

    assert tools._caller_verified() is True
    assert tools._caller_actor() == "opencode"
    assert boot._caller_is_verified_actor() is True

    res_mod = _load("arifosmcp.runtime.fastmcp_ext.resources", "runtime/fastmcp_ext/resources.py")
    assert res_mod._request_claims() == {"av": True, "actor": "opencode", "actor_id": "opencode"}


def test_expired_or_bad_token_is_not_verified(monkeypatch):
    tools = sys.modules["arifosmcp.runtime.tools"]
    import arifosmcp.runtime.act_token as act

    monkeypatch.setattr(act, "verify_act", lambda token, expected_actor=None, **kw: None)
    import fastmcp.server.dependencies as deps

    monkeypatch.setattr(deps, "get_http_headers", _make_stripping_headers("act_v1.expired.sig"))
    assert tools._caller_verified() is False


# ── arif_memory ─────────────────────────────────────────────────────────────

MEMORY_READ_MODES = [
    "recall", "inspect", "attest", "federation_query",
    "search", "repo_search", "get", "list", "context", "context_restore", "replay",
    "graph_query", "graph_get", "cognitive_recall", "cognitive_cross_session", "init_recall",
]

CLAIMED_NAMES = ["ARIF", "Muhammad Arif bin Fazil", "hermes-asi", "F13", "anonymous"]


@pytest.mark.parametrize("mode", MEMORY_READ_MODES)
def test_memory_read_denied_without_verified_actor(tools, monkeypatch, mode):
    monkeypatch.setattr(tools, "_caller_verified", lambda: False)
    out = tools._arif_memory_v5_router(
        mode=mode, query="anything", actor_id="ARIF", session_id="sess-anyone-can-type-this"
    )
    out = _run(out) if not isinstance(out, dict) else out
    assert "verified_actor_required" in str(out), f"{mode}: no refusal marker"
    # No stored content may ride along inside the refusal.
    body = out.get("result", out) if isinstance(out, dict) else out
    if isinstance(body, dict):
        assert not body.get("results"), f"{mode}: content leaked inside refusal"


@pytest.mark.parametrize("claimed", CLAIMED_NAMES)
def test_memory_claimed_names_do_not_verify(tools, monkeypatch, claimed):
    monkeypatch.setattr(tools, "_caller_verified", lambda: False)
    out = tools._arif_memory_v5_router(mode="recall", query="x", actor_id=claimed, session_id="s")
    out = _run(out) if not isinstance(out, dict) else out
    assert "verified_actor_required" in str(out)


def test_memory_via_arif_route_still_denied(tools, monkeypatch):
    """Routing through arif_route must not bypass the gate: the router is the
    single entry for arif_memory, whichever tool dispatched to it."""
    monkeypatch.setattr(tools, "_caller_verified", lambda: False)
    out = tools._arif_memory_v5_router(mode="recall", query="x", actor_id="arif_route", session_id="routed")
    out = _run(out) if not isinstance(out, dict) else out
    assert "verified_actor_required" in str(out)


def test_memory_verified_actor_still_reads(tools, monkeypatch):
    """POSITIVE CONTROL. If this fails the patch is wrong, not the test."""
    monkeypatch.setattr(tools, "_caller_verified", lambda: True)
    out = tools._arif_memory_v5_router(mode="recall", query="x", actor_id="verified-agent", session_id="s")
    out = _run(out) if not isinstance(out, dict) else out
    assert "verified_actor_required" not in str(out)


def test_memory_write_modes_not_gated_by_this(tools, monkeypatch):
    """Write modes are governed elsewhere; this gate must not claim them."""
    monkeypatch.setattr(tools, "_caller_verified", lambda: False)
    for m in ("remember", "promote", "revise", "forget"):
        assert m not in tools._MEMORY_CONTENT_READ_MODES


# ── arif_report ─────────────────────────────────────────────────────────────

REPORT_READ_MODES = ["inbox", "ack", "flush", "stats"]


@pytest.mark.parametrize("mode", REPORT_READ_MODES)
def test_report_read_denied_without_verified_actor(tools, monkeypatch, mode):
    monkeypatch.setattr(tools, "_caller_verified", lambda: False)
    monkeypatch.setattr(
        tools, "_require_session", lambda t, s, **kw: ({"actor_id": "ARIF", "session_id": "s"}, None)
    )
    out = _run(tools._arif_report(mode=mode, session_id="sess-anyone-can-type-this", actor_id="ARIF"))
    assert "verified_actor_required" in str(out), f"{mode}: no refusal marker"


def test_report_filing_is_untouched(tools, monkeypatch):
    """Filing (mode=report) must stay open — peer emitters depend on it."""
    monkeypatch.setattr(tools, "_caller_verified", lambda: False)
    monkeypatch.setattr(
        tools,
        "_require_session",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("report must not require session")),
    )
    # Must not raise from _require_session and must not carry the refusal marker.
    try:
        out = _run(tools._arif_report(mode="report", subject="t", body="b", sender="peer"))
    except AssertionError as exc:
        pytest.fail(str(exc))
    assert "verified_actor_required" not in str(out)


# ── arifos://bootstrap ──────────────────────────────────────────────────────

class _FakeMCP:
    def __init__(self):
        self.handlers = {}

    def resource(self, uri, **kw):
        def deco(fn):
            self.handlers[uri] = fn
            return fn

        return deco

    def add_resource(self, r):  # pragma: no cover — the form this patch retires
        raise AssertionError("bootstrap must be function-backed, not a static TextResource")


def test_bootstrap_is_function_backed(boot):
    mcp = _FakeMCP()
    assert boot.register_bootstrap(mcp) == ["arifos://bootstrap"]
    assert callable(mcp.handlers["arifos://bootstrap"])


def test_bootstrap_denied_without_verified_actor(boot, monkeypatch):
    mcp = _FakeMCP()
    boot.register_bootstrap(mcp)
    monkeypatch.setattr(boot, "_caller_is_verified_actor", lambda: False)
    out = _run(mcp.handlers["arifos://bootstrap"]())
    assert "verified_actor_required" in out
    assert "[IDENTITY]" not in out and "ROOTKEY" not in out


def test_bootstrap_verified_actor_still_reads(boot, monkeypatch):
    """POSITIVE CONTROL."""
    mcp = _FakeMCP()
    boot.register_bootstrap(mcp)
    monkeypatch.setattr(boot, "_caller_is_verified_actor", lambda: True)
    out = _run(mcp.handlers["arifos://bootstrap"]())
    assert "[IDENTITY]" in out and "ROOTKEY" in out
