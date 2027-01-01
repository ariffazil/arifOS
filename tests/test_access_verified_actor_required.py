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
  * ``arifos://vault/head`` — served the live VAULT999 chain tail (up to 4 KB of
    raw outcome/seal records) from plain ``@mcp.resource`` with no credential
    check at all. gated 2027-01-02 with the same verified-actor contract.
  * ``arifos://vault/{vault_type}`` and ``arifos://atlas333/scar/{id}`` — the
    VAULT999 entry reader and the sealed-scar file reader; same class: internal
    ledger files behind a plain ``@mcp.resource``. gated 2027-01-02.
  * arif_memory read modes — OBSERVE-class reads that return the sovereign
    memory substrate. Measured 2027-01-02: the first gate covered only
    recall/inspect/audit/attest, so ``search`` (an alias of ``recall`` inside
    the handler) reached the same substrate unmetered, while get/list/context/
    repo_search/manage were ungated and merely HOLD'd on an unrelated L13
    substrate check that a healthy host would not raise.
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


# ── arifos://vault/head (live VAULT999 chain tail) ──────────────────────────


def _read_vault_head():
    from fastmcp import FastMCP

    from arifosmcp.resources.alignment_gap import register_alignment_gap_resources

    mcp = FastMCP("vault-head-access-probe")
    register_alignment_gap_resources(mcp)
    return mcp


def test_vault_head_without_credential_is_redacted(monkeypatch):
    """No Authorization header → typed refusal, not the live chain tail."""
    _inject_bearer(monkeypatch, None)
    mcp = _read_vault_head()
    out = _run(mcp.read_resource("arifos://vault/head"))
    parsed = json.loads(out.contents[0].content)
    assert parsed.get("reason") == "verified_actor_required", (
        f"unverified caller received vault head: {out.contents[0].content[:300]}"
    )
    assert parsed.get("redacted") is True


def test_vault_head_with_unverified_token_is_redacted(monkeypatch):
    """A token with av=false must not be treated as identity."""
    _inject_bearer(monkeypatch, _mint_unverified())
    mcp = _read_vault_head()
    out = _run(mcp.read_resource("arifos://vault/head"))
    parsed = json.loads(out.contents[0].content)
    assert parsed.get("reason") == "verified_actor_required"


def test_vault_head_with_verified_token_passes_gate(monkeypatch):
    """A verified ACT (av=true, non-OBSERVE) is served the chain head body."""
    _inject_bearer(monkeypatch, _mint_verified())
    mcp = _read_vault_head()
    out = _run(mcp.read_resource("arifos://vault/head"))
    body = out.contents[0].content
    assert "verified_actor_required" not in body, f"gate denied a verified actor: {body[:200]}"


# ── arifos://vault/{vault_type} (audit ledger entries) ──────────────────────


def _read_vault_template():
    from fastmcp import FastMCP

    from arifosmcp.resources.vault999_template import register_vault999_template

    mcp = FastMCP("vault-template-access-probe")
    register_vault999_template(mcp)
    return mcp


def test_vault_template_without_credential_is_redacted(monkeypatch):
    """No Authorization header → typed refusal, not ledger entries."""
    _inject_bearer(monkeypatch, None)
    mcp = _read_vault_template()
    out = _run(mcp.read_resource("arifos://vault/judge?limit=1"))
    parsed = json.loads(out.contents[0].content)
    assert parsed.get("reason") == "verified_actor_required", (
        f"unverified caller received vault entries: {out.contents[0].content[:300]}"
    )
    assert parsed.get("redacted") is True


def test_vault_template_with_verified_token_passes_gate(monkeypatch):
    """A verified ACT (av=true, non-OBSERVE) is not refused by this gate."""
    _inject_bearer(monkeypatch, _mint_verified())
    mcp = _read_vault_template()
    out = _run(mcp.read_resource("arifos://vault/judge?limit=1"))
    body = out.contents[0].content
    assert "verified_actor_required" not in body, f"gate denied a verified actor: {body[:200]}"


# ── arifos://atlas333/scar/{id} (sealed scar files) ─────────────────────────


def _read_atlas333_scar():
    from fastmcp import FastMCP

    from arifosmcp.resources.atlas333 import attach_to_mcp_resource

    mcp = FastMCP("atlas333-scar-access-probe")
    attach_to_mcp_resource(mcp)
    return mcp


def test_atlas333_scar_without_credential_is_redacted(monkeypatch):
    """No Authorization header → typed refusal, not a sealed scar record."""
    _inject_bearer(monkeypatch, None)
    mcp = _read_atlas333_scar()
    out = _run(mcp.read_resource("arifos://atlas333/scar/SCAR-PROBE-0001"))
    parsed = json.loads(out.contents[0].content)
    assert parsed.get("reason") == "verified_actor_required", (
        f"unverified caller received scar record: {out.contents[0].content[:300]}"
    )
    assert parsed.get("redacted") is True


def test_atlas333_scar_with_verified_token_passes_gate(monkeypatch):
    """A verified ACT (av=true, non-OBSERVE) is not refused by this gate."""
    _inject_bearer(monkeypatch, _mint_verified())
    mcp = _read_atlas333_scar()
    out = _run(mcp.read_resource("arifos://atlas333/scar/SCAR-PROBE-0001"))
    body = out.contents[0].content
    assert "verified_actor_required" not in body, f"gate denied a verified actor: {body[:200]}"


# ── arif_memory read modes (sovereign memory substrate) ─────────────────────

GATED_READ_MODES = [
    # v5 native reads
    "recall",
    "inspect",
    "audit",
    "attest",
    "score_prediction",
    "reconcile",
    "federation_query",
    # legacy back-compat reads — these were the 2027-01-02 bypass
    "search",
    "get",
    "list",
    "context",
    "context_restore",
    "recall_constitutional",
    "stats",
    # absorbed repo/wiki index reads
    "repo_search",
    "repo_ingest",
    # multi-loop analysis reads over the substrate
    "agentic",
    "deepnshadow",
    "shadow",
    "instruction_scan",
    "meaning_boundary",
]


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


def test_memory_search_alias_is_gated(monkeypatch):
    """Regression (2027-01-02): `search` is an alias of `recall` inside the
    legacy handler and reached the same substrate *past* the router gate, so an
    unverified caller could search sovereign memory through mode="search" while
    mode="recall" was refused. One substrate → one gate.

    Falsifier: drop `search` from _MEMORY_READ_MODES → this test serves a body.
    """
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, None)
    out = _run(T._arif_memory_v5_router(mode="search", query="probe", session_id=sid))
    assert out.get("verdict") == "HOLD", "search served an unverified caller"
    assert _reason_of(out) == "verified_actor_required", _reason_of(out)


def test_memory_manage_read_subverb_is_gated(monkeypatch):
    """mode='manage' with a read sub-verb reads the KernelState graph."""
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, None)
    out = _run(
        T._arif_memory_v5_router(
            mode="manage", session_id=sid, metadata={"sub_mode": "snapshot"}
        )
    )
    assert _reason_of(out) == "verified_actor_required", (
        f"manage(snapshot) read ungated: verdict={out.get('verdict')} reason={_reason_of(out)}"
    )


def test_memory_manage_forget_keeps_mutation_path(monkeypatch):
    """'forget' is irreversible and must not be silently treated as a read —
    it keeps its own mutation handling, not the verified-actor read gate."""
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    _seed_session(monkeypatch, sid, verified=False)
    _inject_bearer(monkeypatch, None)
    out = _run(
        T._arif_memory_v5_router(
            mode="manage", session_id=sid, metadata={"sub_mode": "forget"}
        )
    )
    assert _reason_of(out) != "verified_actor_required", (
        "forget must not be downgraded to a read gate"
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
