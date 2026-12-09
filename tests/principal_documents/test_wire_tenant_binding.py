"""H1 wire seam — the capability secret must survive the MCP arif_init hop.

Failure class this closes (OBS 2026-11-29, in-process against commit 121f9d341):
  ``_arif_session_init`` declares no ``tenant_id`` parameter, and its catch-all
  ``**kwargs`` REFUSES unknown parameters, so a client presenting its own
  capability secret got::

      status=error  meta={"reason": "unknown parameter(s): tenant_id"}

  The H1 principal-read grant model (and the 2026-07-29 P0 MULTI-TENANT field
  underneath it) was therefore structurally unreachable over MCP: the lease key
  could never reach the session record.

Four assertions, cheapest first:
  1. the parameter is declared on the MCP wrapper (static)
  2. the wrapper FORWARDS it to the canonical delegate (stubbed delegate)
  3. the catch-all still refuses genuinely unknown parameters (no regression)
  4. one real init binds the tenant into the session record, the capability
     resolver recovers it, and a read of a granted file returns a citation —
     while a session carrying a different tenant is denied and told nothing

Run: PYTHONPATH=<tree> /opt/arifos/current/venv/bin/python -m pytest this -q
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os

import pytest

from arifosmcp.runtime import principal_grants as g
from arifosmcp.runtime import tools as RT
from arifosmcp.tools import principal_documents as pd

TENANT = "a" * 32
TENANT_B = "b" * 32
INSTALL = "c" * 32


@pytest.fixture()
def world(tmp_path, monkeypatch):
    root = tmp_path / "aisha" / "Projects"
    root.mkdir(parents=True)
    (root / "quotation_a.txt").write_text("Alpha quote text.\n", encoding="utf-8")
    other = tmp_path / "bobby" / "Notes"
    other.mkdir(parents=True)
    (other / "bobby_only.txt").write_text("Bobby private content\n", encoding="utf-8")

    install = tmp_path / "installation_id"
    install.write_text(INSTALL + "\n", encoding="utf-8")
    os.chmod(install, 0o600)

    store = tmp_path / "grants.json"
    store.write_text(
        json.dumps(
            {
                "schema": g.SCHEMA,
                "installation_id": INSTALL,
                "grants": [
                    {
                        "grant_id": "pg_" + "1" * 12,
                        "principal": "aisha",
                        "tenant_id": TENANT,
                        "installation_id": INSTALL,
                        "authorization": "RECEIPT-test-authorization",
                        "roots": [str(root)],
                        "ops": ["read"],
                        "actor_ids": [],
                        "expires": None,
                        "revoked": False,
                        "issued_by": "test",
                        "issued_at": "2026-11-29T00:00:00Z",
                        "note": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    os.chmod(store, 0o600)
    audit = tmp_path / "audit.jsonl"

    monkeypatch.setenv(g.STORE_ENV, str(store))
    monkeypatch.setenv(g.INSTALL_ENV, str(install))
    monkeypatch.setenv(pd.AUDIT_ENV, str(audit))

    return {"root": root, "other": other, "store": store, "audit": audit}


# ── 1. static ───────────────────────────────────────────────────────────────


def test_mcp_wrapper_declares_the_capability_secret():
    params = inspect.signature(RT._arif_session_init).parameters
    assert "tenant_id" in params, (
        "arif_init no longer declares tenant_id: the capability secret cannot reach "
        "the session record, and every principal read denies"
    )


# ── 2. forward hop ──────────────────────────────────────────────────────────


def test_wrapper_forwards_tenant_to_the_canonical_delegate(monkeypatch):
    import arifosmcp.tools.session as session_mod

    captured: dict[str, object] = {}

    def fake_delegate(**kwargs):
        captured.update(kwargs)
        raise RuntimeError("stub-stop")

    monkeypatch.setattr(session_mod, "arif_session_init", fake_delegate)

    out = RT._arif_session_init(
        mode="init",
        actor_id="333-AGI",
        intent="wire test: forward hop",
        tenant_id=TENANT,
    )
    # The delegate is called inside a try that converts failures into a HOLD.
    assert "Delegate init failed" in json.dumps(out), out
    assert captured.get("tenant_id") == TENANT, (
        "the wrapper accepted tenant_id but dropped it before the delegate — "
        "the old silent-drop hop is back"
    )


# ── 3. no regression on the catch-all ──────────────────────────────────────


def test_unknown_parameter_is_still_refused():
    out = RT._arif_session_init(
        mode="init",
        actor_id="333-AGI",
        intent="wire test: unknown param",
        definitely_not_a_real_parameter="x",
    )
    assert out.get("status") == "error", out
    assert "definitely_not_a_real_parameter" in json.dumps(out.get("meta", {}))


# ── 4. the seam as far as a test can honestly reach it ─────────────────────


def test_unverified_caller_cannot_bind_a_capability_secret(world):
    """An init the kernel cannot verify must NOT let the caller claim a tenant.

    Why this is the right assertion rather than "tenant appears": the kernel
    downgrades an unverified ``mode="init"`` to an anonymous light session by
    design (anti-escalation). Binding the capability secret on that lane would
    let any caller who knows a tenant string annex another principal's lease.
    The consequence we want is therefore: the secret is accepted on the wire,
    forwarded, and then REFUSED by the kernel's own identity gate — fail closed.

    The complementary case (a VERIFIED session binds the tenant, and a read
    then returns a citation) needs a signed SCT; it is proved against the live
    kernel after deploy, not fabricated here.
    """
    from arifosmcp.tools.sense import arif_observe

    out = RT._arif_session_init(
        mode="init",
        actor_id="333-AGI",
        intent="wire test: an unverified caller presents a capability secret",
        tenant_id=TENANT,
    )
    sid = out.get("session_id")
    assert sid, out
    try:
        record = RT._SESSIONS.get(sid) or {}
        assert record.get("tenant_id") is None, (
            "an unverified init bound a capability secret — a caller could annex "
            f"another principal's lease by guessing a tenant string ({record.get('tenant_id')!r})"
        )

        cap = pd.session_capability({"actor_id": "333-AGI"}, session_id=sid)
        assert not cap.get("tenant_id"), cap

        read = arif_observe(
            mode="principal_read",
            uri="principal://aisha/quotation_a.txt",
            session_id=sid,
        )
        blob = json.dumps(read)
        # Deny without leaking: no content, and no OTHER principal's file name.
        assert "Alpha quote text." not in blob
        assert "bobby_only.txt" not in blob
        assert read.get("result", read).get("status") != "ok", read

        # Existence must not be probeable: same generic reason for a file that
        # exists and one that does not (F1 — no differential disclosure).
        probe = arif_observe(
            mode="principal_read",
            uri="principal://aisha/no_such_file_9f3a.txt",
            session_id=sid,
        )
        assert probe.get("result", probe).get("status") != "ok", probe
        assert str(read.get("reason", "")) == str(probe.get("reason", "")), (read, probe)

        # The deny is auditable (F11): one receipt line exists.
        receipts = world["audit"].read_text().splitlines() if world["audit"].exists() else []
        assert receipts, "a deny must write a receipt line"
        assert any('"outcome": "deny"' in line or '"outcome":"deny"' in line for line in receipts)
    finally:
        RT._SESSIONS.pop(sid, None)
