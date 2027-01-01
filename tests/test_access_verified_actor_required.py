"""
tests/test_access_verified_actor_required.py — internal data needs a verified actor.

Failure class (F11 AUDIT, measured 2027-01-02):
The public MCP surface (mcp.arif-fazil.com) serves the kernel's internal
reading surfaces — canonical resources, the memory substrate, the peer report
lane — to any caller who can reach the wire. A session_id is a handle, not an
identity: `arif_init(mode="light")` binds a session with actor.verified=False,
and typing a name into `actor_id` proves nothing. Three surfaces were measured
serving real payloads to an unverified caller:

  * resources declaring ``requires_actor_verified: true`` in their own header
    (only arifos://bootstrap is named in the mission; the class is the point)
  * arif_memory read modes (recall/inspect/audit/attest) — OBSERVE-class reads
    that return the sovereign memory substrate
  * arif_report(mode="inbox") — the peer report lane

Contract locked here: without a cryptographically verified ACT
(``Authorization: Bearer <token>`` where the token has ``av=true`` and a
non-OBSERVE authority band), each of these returns a typed refusal carrying
``reason == "verified_actor_required"`` and an empty-data payload. With a
verified ACT the same call returns substance. Writing a name into ``actor_id``
must not be enough — that is the exploitable gap this file pins.

Falsifier: remove the gate from any surface → the matching no-credential test
dies (real payload served instead of a refusal).

NOT covered here (owned by other lanes): README, llms.txt, server cards,
tools_sot.yaml.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from arifosmcp.runtime import tools as T
from arifosmcp.runtime.act_token import mint_act

# Test-only identity. Never Arif's identity, never a live seat id.
FIXTURE_ACTOR = "test-actor-fixture"
FIXTURE_SID = "test-session-fixture"


def _run(coro):
    return asyncio.run(coro)


def _mint_verified(sid: str = FIXTURE_SID) -> str:
    """Mint a test-only verified ACT (av=true, non-OBSERVE band)."""
    token, _claims = mint_act(sid=sid, actor=FIXTURE_ACTOR, auth="LIMITED_MUTATE", av=True)
    return token


def _mint_unverified(sid: str = FIXTURE_SID) -> str:
    """A token that verifies as a token but asserts NO verified actor."""
    token, _claims = mint_act(sid=sid, actor=FIXTURE_ACTOR, auth="OBSERVE_ONLY", av=False)
    return token


class _StubSessionStore(dict):
    """dict-like stand-in carrying the delete() _require_session touches."""

    def delete(self, key):  # noqa: D102 — test double
        self.pop(key, None)


def _seed_session(monkeypatch, session_id: str, *, verified: bool = False) -> None:
    """Bind a kernel session. verified=False models a plain light init."""
    created = datetime.now(timezone.utc).isoformat()
    sess: dict = {"created_at": created, "actor_id": FIXTURE_ACTOR}
    if verified:
        sess["actor_verified"] = True
        sess["identity_verified"] = True
    monkeypatch.setattr(T, "_SESSIONS", _StubSessionStore({session_id: sess}))


def _inject_bearer(monkeypatch, token: str | None) -> None:
    """Point fastmcp's header dependency at a fixed Authorization header."""

    def _headers():
        return {"authorization": f"Bearer {token}"} if token else {}

    import fastmcp.server.dependencies as deps

    monkeypatch.setattr(deps, "get_http_headers", _headers, raising=False)


def _reason_of(resp) -> str:
    if not isinstance(resp, dict):
        return ""
    meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
    result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    return str(resp.get("reason") or meta.get("reason") or result.get("reason") or "")


def _has_substance(resp) -> bool:
    if not isinstance(resp, dict):
        return False
    result = resp.get("result")
    if isinstance(result, dict):
        return bool(result)
    facts = resp.get("facts")
    return bool(facts) if isinstance(facts, list) else bool(result)


# ── arifos://bootstrap (canonical resource, header requires_actor_verified) ──


def _read_bootstrap():
    from fastmcp import FastMCP

    from arifosmcp.resources.bootstrap import register_bootstrap

    mcp = FastMCP("bootstrap-access-probe")
    register_bootstrap(mcp)
    return mcp


def test_bootstrap_without_credential_is_redacted(monkeypatch):
    """No Authorization header → typed refusal, not the federation body."""
    _inject_bearer(monkeypatch, None)
    mcp = _read_bootstrap()
    out = _run(mcp.read_resource("arifos://bootstrap"))
    body = out.contents[0].content
    parsed = json.loads(body)
    assert parsed.get("reason") == "verified_actor_required", (
        f"unverified caller received bootstrap body: {body[:300]}"
    )
    assert parsed.get("redacted") is True


def test_bootstrap_with_unverified_token_is_redacted(monkeypatch):
    """A token with av=false must not be treated as identity."""
    _inject_bearer(monkeypatch, _mint_unverified())
    mcp = _read_bootstrap()
    out = _run(mcp.read_resource("arifos://bootstrap"))
    parsed = json.loads(out.contents[0].content)
    assert parsed.get("reason") == "verified_actor_required"


def test_bootstrap_with_verified_token_serves_body(monkeypatch):
    """A verified ACT (av=true, non-OBSERVE) receives the real body."""
    _inject_bearer(monkeypatch, _mint_verified())
    mcp = _read_bootstrap()
    out = _run(mcp.read_resource("arifos://bootstrap"))
    body = out.contents[0].content
    assert "verified_actor_required" not in body, f"gate denied a verified actor: {body[:200]}"
    assert len(body) > 1000, "verified caller received a suspiciously thin body"


# ── arif_memory read modes (sovereign memory substrate) ─────────────────────

GATED_READ_MODES = ["recall", "inspect", "audit", "attest"]


@pytest.mark.parametrize("mode", GATED_READ_MODES)
def test_memory_read_mode_unverified_session_is_refused(monkeypatch, mode):
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, None)
    out = _run(T._arif_memory_v5_router(mode=mode, query="probe", session_id=sid))
    assert out.get("verdict") == "HOLD", f"mode={mode} served an unverified caller"
    assert out.get("effective_verdict") == "HOLD"
    assert _reason_of(out) == "verified_actor_required", (
        f"mode={mode} refused for the wrong reason: {_reason_of(out)}"
    )
    assert _has_substance(out), "refusal must carry a structured payload, never empty"


@pytest.mark.parametrize("mode", GATED_READ_MODES)
def test_memory_read_mode_verified_act_passes_gate(monkeypatch, mode):
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, _mint_verified(sid))
    out = _run(T._arif_memory_v5_router(mode=mode, query="probe", session_id=sid))
    assert _reason_of(out) != "verified_actor_required", (
        f"mode={mode} was refused despite a verified ACT"
    )


def test_memory_recall_name_in_actor_id_is_not_identity(monkeypatch):
    """Typing a name into actor_id must never satisfy the gate."""
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, None)
    out = _run(
        T._arif_memory_v5_router(
            mode="recall", query="probe", session_id=sid, actor_id=FIXTURE_ACTOR
        )
    )
    assert out.get("verdict") == "HOLD"
    assert _reason_of(out) == "verified_actor_required"


# ── arif_report(mode="inbox") (peer report lane) ────────────────────────────


def test_report_inbox_unverified_session_is_refused(monkeypatch):
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, None)
    out = _run(T._arif_report(mode="inbox", session_id=sid))
    assert out.get("verdict") == "HOLD", "inbox served an unverified caller"
    assert _reason_of(out) == "verified_actor_required", _reason_of(out)
    assert "reports" not in out and "results" not in out, "no rows may leak"


def test_report_inbox_verified_act_passes_gate(monkeypatch):
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, _mint_verified(sid))
    out = _run(T._arif_report(mode="inbox", session_id=sid))
    assert _reason_of(out) != "verified_actor_required"


def test_report_filing_stays_open(monkeypatch):
    """mode=report is peer coordination and must not gain an identity gate."""
    _inject_bearer(monkeypatch, None)
    out = _run(
        T._arif_report(
            mode="report",
            sender="pytest:peer",
            kind="fyi",
            subject="filing stays open",
            body="gate probe — dry run",
            dry_run=True,
        )
    )
    assert out.get("status") != "HOLD", "filing must stay open for peer emitters"
    assert _reason_of(out) != "verified_actor_required"
