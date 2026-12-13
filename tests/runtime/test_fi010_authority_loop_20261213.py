"""FI-010 /333 & /555 falsification suite — authority-to-reality causal correspondence.

Proves all 14 FI-010 cases PLUS all 8 /333 release-critical security invariants
in isolated `tmp_path` stores (zero live writes):
  1–14: Bypass, unknown, wrong actor/action/target, expiry, consent revocation/expiry/scope,
        replay, concurrent duplicate race, restart + migration, bounded delegation,
        receipt write failure, absent external effect, OUTCOME_UNKNOWN, e2e SEAL->verify.
  15: Authenticated session authority required to mint (unauthenticated/OBSERVE_ONLY -> NO mint;
      action/resource bounded, never wildcard '*').
  16: Critique downgrade to HOLD in _arif_judge_deliberate_tool creates ZERO binding DB rows.
  17: Human-consent omission blocked (cannot bypass consent by omitting consent_scope_id).
  18: Post-claim consent revocation check closes concurrent revocation race.
  19: POST /kernel/f6/binding/verify authentication (401/HMAC/Bearer/stale ts), proxy block (403),
      no db_path override escape, and minimal zero-leak response payload.
  20: Unwritable/broken DB in guard_forge_call fails closed (UNKNOWN, blocked=True).
  21: Cross-language Python <-> TypeScript canonical JSON SHA-256 fingerprint parity.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from arifosmcp.runtime.f6.authority_binding import (
    ActionRequest,
    AuthorityBinding,
    BindingStore,
    BindingVerdict,
    ExecutionState,
    check_binding,
    execute_bound_with_lifecycle,
    migrate_legacy_bindings,
)
from arifosmcp.runtime.f6.consent_scope import (
    ConsentDecision,
    check_consent,
    load_consent_scope,
    requires_human_consent,
    revoke_consent_scope,
)
from arifosmcp.runtime.f6.execution_boundary import (
    canonical_action_fingerprint,
    canonical_json,
    guard_forge_call,
    issue_authority_binding,
)


def _iso(delta_seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat(
        timespec="seconds"
    )


def _allow_guard(_req: ActionRequest, _binding: AuthorityBinding) -> tuple[bool, str]:
    return True, "state unchanged"


def _write_ledger(
    path: Path,
    *,
    scope_id: str = "scope-test-1",
    actor: str = "333-AGI",
    subject: str = "repo/A-FORGE",
    axes: list[str] | None = None,
    expiry: str = "none",
    status: str = "GRANTED",
    source_authority: str = "F13 GO test-20261213",
) -> Path:
    data = {
        "schema": "arifos.f6.consent_ledger.v1",
        "scopes": [
            {
                "scope_id": scope_id,
                "actor": actor,
                "subject": subject,
                "organ": "aforge",
                "axes": axes or ["use"],
                "delegation": "none",
                "expiry": expiry,
                "status": status,
                "granted_at": _iso(-3600),
                "source_authority": source_authority,
            }
        ],
        "events": [],
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _signed_headers(secret: str, body: dict, *, ts_offset: int = 0) -> tuple[str, dict[str, str]]:
    raw = json.dumps(body)
    ts = str(int(time.time()) + ts_offset)
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.{raw}".encode("utf-8"), hashlib.sha256).hexdigest()
    return raw, {
        "Content-Type": "application/json",
        "X-ArifOS-Binding-Timestamp": ts,
        "X-ArifOS-Binding-Signature": sig,
    }


def test_01_missing_binding_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    res = check_binding(
        ActionRequest(binding_id="", actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        state_guard=_allow_guard,
    )
    assert res["decision"] == BindingVerdict.REJECT_BYPASS

    res_ws = check_binding(
        ActionRequest(binding_id="   ", actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        state_guard=_allow_guard,
    )
    assert res_ws["decision"] == BindingVerdict.REJECT_BYPASS


def test_02_unknown_or_malformed_binding_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    res = check_binding(
        ActionRequest(
            binding_id="f6b-nonexistent",
            actor_id="333-AGI",
            action="write",
            resource="repo/a",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert res["decision"] == BindingVerdict.UNKNOWN


def test_03_wrong_actor_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=store,
    )
    res = check_binding(
        ActionRequest(
            binding_id=b["binding_id"],
            actor_id="rogue-agent",
            action="write",
            resource="repo/a",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert res["decision"] == BindingVerdict.REJECT_DELEGATION


def test_04_wrong_action_or_target_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/safe/*"],
        store=store,
    )
    wrong_action = check_binding(
        ActionRequest(
            binding_id=b["binding_id"],
            actor_id="333-AGI",
            action="delete_all",
            resource="repo/safe/file.py",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert wrong_action["decision"] == BindingVerdict.REJECT_SCOPE

    wrong_target = check_binding(
        ActionRequest(
            binding_id=b["binding_id"],
            actor_id="333-AGI",
            action="write",
            resource="repo/secret/.env",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert wrong_target["decision"] == BindingVerdict.REJECT_RESOURCE


def test_05_expired_authority_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    expired = AuthorityBinding(
        binding_id="f6b-expired-1",
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        param_constraints={},
        not_before=_iso(-7200),
        not_after=_iso(-60),
        nonce="n-exp-1",
    )
    store.save(expired)
    res = check_binding(
        ActionRequest(
            binding_id="f6b-expired-1",
            actor_id="333-AGI",
            action="write",
            resource="repo/a",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert res["decision"] == BindingVerdict.REJECT_EXPIRED


def test_06_revoked_expired_and_out_of_scope_consent(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    ledger = _write_ledger(
        tmp_path / "consent_ledger.json",
        scope_id="scope-human-1",
        actor="333-AGI",
        subject="human-data/case-1",
        axes=["use"],
        expiry=_iso(3600),
    )
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        consent_scope_id="scope-human-1",
        consent_axes=["use"],
        consent_subject="human-data/case-2",
        store=store,
    )
    mismatch = check_binding(
        ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        state_guard=_allow_guard,
        consent_ledger_path=ledger,
        consume_nonce=False,
    )
    assert mismatch["decision"] == BindingVerdict.REJECT_SCOPE

    exp_ledger = _write_ledger(
        tmp_path / "consent_expired.json",
        scope_id="scope-exp-1",
        actor="333-AGI",
        subject="human-data/case-1",
        axes=["use"],
        expiry=_iso(-30),
    )
    b_ok = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        consent_scope_id="scope-exp-1",
        consent_axes=["use"],
        consent_subject="human-data/case-1",
        store=store,
    )
    exp_res = check_binding(
        ActionRequest(binding_id=b_ok["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        state_guard=_allow_guard,
        consent_ledger_path=exp_ledger,
        consume_nonce=False,
    )
    assert exp_res["decision"] == BindingVerdict.REJECT_EXPIRED

    b_rev = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        consent_scope_id="scope-human-1",
        consent_axes=["use"],
        consent_subject="human-data/case-1",
        store=store,
    )
    revoke_consent_scope(
        "scope-human-1",
        ledger_path=ledger,
        actor_id="F13",
        reason="F13 withdrawal",
        revocation_store=store.revocations,
    )
    rev_res = check_binding(
        ActionRequest(binding_id=b_rev["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        state_guard=_allow_guard,
        consent_ledger_path=ledger,
    )
    assert rev_res["decision"] == BindingVerdict.REJECT_REVOKED
    loaded, verified, _ = load_consent_scope("scope-human-1", ledger_path=ledger)
    assert verified is True
    assert check_consent(loaded, want_use=True, source_verified=verified)["decision"] == ConsentDecision.DENY_REVOKED


def test_07_replayed_binding_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=store,
    )
    req = ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="repo/a")
    first = check_binding(req, store, state_guard=_allow_guard)
    second = check_binding(req, store, state_guard=_allow_guard)
    assert first["decision"] == BindingVerdict.ALLOW
    assert second["decision"] == BindingVerdict.REJECT_REPLAY


def test_08_concurrent_duplicate_execution_single_winner(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=store,
    )
    bid = b["binding_id"]

    def attempt(_i: int) -> dict:
        local_store = BindingStore(tmp_path / "bindings.db")
        return execute_bound_with_lifecycle(
            ActionRequest(binding_id=bid, actor_id="333-AGI", action="write", resource="repo/a"),
            local_store,
            lambda r: {"ok": True, "resource": r.resource},
            state_guard=_allow_guard,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))

    allowed = [r for r in results if r["decision"] == BindingVerdict.ALLOW and r["executed"] is True]
    replays = [r for r in results if r["decision"] == BindingVerdict.REJECT_REPLAY and r["executed"] is False]
    assert len(allowed) == 1
    assert len(replays) == 7


def test_09_restart_persistence_and_zero_resurrection_migration(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy_tmp" / "f6_bindings.db"
    durable_db = tmp_path / "durable" / "f6_bindings.db"

    legacy_store = BindingStore(legacy_db)
    b_active = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=legacy_store,
    )
    b_used = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=legacy_store,
    )
    b_revoked = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=legacy_store,
    )
    b_expired = AuthorityBinding(
        binding_id="f6b-legacy-exp",
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        param_constraints={},
        not_before=_iso(-7200),
        not_after=_iso(-60),
        nonce="n-legacy-exp",
    )
    legacy_store.save(b_expired)

    first = execute_bound_with_lifecycle(
        ActionRequest(binding_id=b_used["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        legacy_store,
        lambda r: {"ok": True},
        state_guard=_allow_guard,
    )
    assert first["state"] == ExecutionState.SUCCEEDED
    legacy_store.revocations.revoke(b_revoked["binding_id"], "F13", "legacy revoke")

    migrated = migrate_legacy_bindings(durable_db, legacy_db=legacy_db)
    assert migrated["bindings_migrated"] == 1  # ONLY b_active!
    assert migrated["nonces_migrated"] == 1
    assert migrated["revocations_migrated"] == 1
    assert migrated["skipped_consumed"] == 1
    assert migrated["skipped_revoked"] == 1
    assert migrated["skipped_expired"] == 1

    # Idempotency on repeat migration run
    migrated2 = migrate_legacy_bindings(durable_db, legacy_db=legacy_db)
    assert migrated2["bindings_migrated"] == 0
    assert migrated2["nonces_migrated"] == 0
    assert migrated2["revocations_migrated"] == 0

    restarted_store = BindingStore(durable_db)
    # Expired, revoked, and consumed legacy bindings cannot execute (never ALLOW)
    for stale_id in (b_used["binding_id"], b_revoked["binding_id"], "f6b-legacy-exp"):
        stale_res = check_binding(
            ActionRequest(binding_id=stale_id, actor_id="333-AGI", action="write", resource="repo/a"),
            restarted_store,
            state_guard=_allow_guard,
        )
        assert stale_res["decision"] != BindingVerdict.ALLOW
        assert restarted_store.get(stale_id) is None

    # Active migrated binding survives restart, succeeds once, then replay is rejected
    ok_res = check_binding(
        ActionRequest(binding_id=b_active["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        restarted_store,
        state_guard=_allow_guard,
    )
    assert ok_res["decision"] == BindingVerdict.ALLOW
    replay_res = check_binding(
        ActionRequest(binding_id=b_active["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        restarted_store,
        state_guard=_allow_guard,
    )
    assert replay_res["decision"] == BindingVerdict.REJECT_REPLAY


def test_10_bounded_delegation_passes_widening_rejected(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    parent = AuthorityBinding(
        binding_id="f6b-parent",
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write", "commit"],
        resource_patterns=["repo/safe/*"],
        param_constraints={},
        not_before=_iso(-60),
        not_after=_iso(600),
    )
    store.save(parent)

    narrow_child = AuthorityBinding(
        binding_id="f6b-child-ok",
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/safe/sub/*"],
        param_constraints={},
        not_before=_iso(-30),
        not_after=_iso(300),
        nonce="n-child-ok",
        parent_binding_id="f6b-parent",
    )
    store.save(narrow_child)

    ok_res = check_binding(
        ActionRequest(
            binding_id="f6b-child-ok",
            actor_id="333-AGI",
            action="write",
            resource="repo/safe/sub/file.py",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert ok_res["decision"] == BindingVerdict.ALLOW

    wide_child = AuthorityBinding(
        binding_id="f6b-child-wide",
        actor_id="333-AGI",
        authority="SOVEREIGN",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/safe/*"],
        param_constraints={},
        not_before=_iso(-30),
        not_after=_iso(300),
        nonce="n-child-wide",
        parent_binding_id="f6b-parent",
    )
    store.save(wide_child)
    bad_res = check_binding(
        ActionRequest(
            binding_id="f6b-child-wide",
            actor_id="333-AGI",
            action="write",
            resource="repo/safe/file.py",
        ),
        store,
        state_guard=_allow_guard,
    )
    assert bad_res["decision"] == BindingVerdict.REJECT_DELEGATION


def test_11_execution_succeeds_receipt_write_fails(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=store,
    )

    def failing_receipt(_attempt: dict, _output: object) -> str:
        raise OSError("disk full writing receipt")

    res = execute_bound_with_lifecycle(
        ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        lambda r: {"wrote": r.resource},
        state_guard=_allow_guard,
        receipt_writer=failing_receipt,
    )
    assert res["state"] == ExecutionState.SUCCEEDED
    assert res["executed"] is True
    assert res["receipt_write_failed"] is True
    assert res["receipt_status"] == "WRITE_FAILED"
    assert res["correspondence_verified"] is False
    stored_attempt = store.get_attempt(res["attempt_id"])
    assert stored_attempt is not None
    assert stored_attempt["state"] == ExecutionState.SUCCEEDED
    assert stored_attempt["receipt_status"] == "WRITE_FAILED"


def test_12_receipt_exists_but_external_effect_absent(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=store,
    )
    res = execute_bound_with_lifecycle(
        ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        lambda r: {"status": "ok"},
        state_guard=_allow_guard,
        receipt_writer=lambda att, out: f"rcpt-{att['attempt_id']}",
        effect_verifier=lambda _req, _out: (False, {"probe": "target file missing"}),
    )
    assert res["state"] == ExecutionState.SUCCEEDED
    assert res["receipt_status"] == "WRITTEN"
    assert res["effect_status"] == "ABSENT"
    assert res["correspondence_verified"] is False


def test_13_ambiguous_outcome_on_connection_loss(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/*"],
        store=store,
    )

    def drop_conn(_req: ActionRequest) -> dict:
        raise ConnectionError("socket reset after sending request")

    res = execute_bound_with_lifecycle(
        ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        drop_conn,
        state_guard=_allow_guard,
    )
    assert res["state"] == ExecutionState.OUTCOME_UNKNOWN
    assert res["reconciliation_required"] is True
    assert res["correspondence_verified"] is False

    retry = execute_bound_with_lifecycle(
        ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="repo/a"),
        store,
        lambda _r: {"ok": True},
        state_guard=_allow_guard,
    )
    assert retry["decision"] == BindingVerdict.REJECT_REPLAY
    assert retry["executed"] is False


def test_14_e2e_judge_seal_and_rest_verify_preserves_fi009(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "f6_bindings.db"
    vault_dir = tmp_path / "vault999"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "seal_chain.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")
    secret = "fi010-shared-secret-32-bytes-minimum"
    monkeypatch.setenv("VAULT999_PATH", str(vault_dir))
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))
    monkeypatch.setenv("ARIFOS_F6_BINDING_ENFORCE", "1")
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", secret)

    from arifosmcp.runtime.authority import bind_authority_state
    from arifosmcp.runtime.megaTools.tool_01_init_anchor import (
        build_authority_state_for_actor,
    )
    from arifosmcp.runtime.tools import (
        _arif_judge_deliberate,
        _arif_session_init,
        get_session,
    )
    from starlette.testclient import TestClient
    from arifosmcp.server import app

    init_out = _arif_session_init(mode="init", actor_id="333-AGI")
    sid = (
        init_out.get("session_id")
        or init_out.get("session", {}).get("session_id")
        or init_out["result"]["session_id"]
    )
    sess = get_session(sid)
    assert sess is not None
    bind_authority_state(
        sess,
        build_authority_state_for_actor(
            "333-AGI",
            verified=True,
            verification_method="ed25519",
            verified_key_id="fi010-test-key",
        ),
    )
    sess["authority"] = "LIMITED_MUTATE"

    minimal_receipt = {
        "query_sent": "status report check",
        "results_returned": 1,
        "urls_ingested": 1,
        "provider": "test",
        "bridge": "unit_test",
    }

    judge_out = _arif_judge_deliberate(
        mode="judge",
        candidate=json.dumps({
            "action": "write",
            "resource": "repo/fi010.py",
            "summary": "FI-010 verification",
        }),
        actor_id="333-AGI",
        session_id=sid,
        evidence_receipt=minimal_receipt,
    )
    assert judge_out["verdict"] == "SEAL"
    binding_id = judge_out["f6_binding_id"]
    seal_id = judge_out["seal_verdict_id"]
    bound_actor = judge_out["actor_id"]
    assert binding_id and binding_id.startswith("f6b-")
    assert seal_id

    # Verify stored binding is tightly action/resource scoped (NOT wildcard '*')
    stored = BindingStore(db_path).get(binding_id)
    assert stored is not None
    assert stored.allowed_actions == ["write"]
    assert stored.resource_patterns == ["repo/fi010.py"]

    # dry_run must NEVER mint a binding
    dry_out = _arif_judge_deliberate(
        mode="dry_run",
        candidate='{"action": "write", "resource": "repo/fi010.py"}',
        actor_id="333-AGI",
        session_id=sid,
        evidence_receipt=minimal_receipt,
    )
    assert "f6_binding_id" not in dry_out

    client = TestClient(app)
    manifest = {"action": "write", "resource": "repo/fi010.py", "f6_binding_id": binding_id}
    manifest_hash = canonical_action_fingerprint(manifest)

    # Arbitrary unissued seal_verdict_id must return 403
    bad_raw, bad_hdrs = _signed_headers(
        secret,
        {
            "seal_verdict_id": "fake-arbitrary-seal-string",
            "actor_id": bound_actor,
            "action": "write",
            "resource": "repo/fi010.py",
            "manifest": manifest,
            "approved_action_hash": manifest_hash,
        },
    )
    bad_resp = client.post("/kernel/f6/binding/verify", content=bad_raw, headers=bad_hdrs)
    assert bad_resp.status_code == 403
    assert bad_resp.json()["valid"] is False

    # Valid minted binding + canonical manifest + hash succeeds once (non-consuming preview),
    # then guard_forge_call consumes nonce once, then replay is rejected
    good_raw, good_hdrs = _signed_headers(
        secret,
        {
            "binding_id": binding_id,
            "seal_verdict_id": seal_id,
            "actor_id": bound_actor,
            "action": "write",
            "resource": "repo/fi010.py",
            "scope": "arif_forge",
            "manifest": manifest,
            "approved_action_hash": manifest_hash,
            "consume_nonce": False,
        },
    )
    good_resp = client.post("/kernel/f6/binding/verify", content=good_raw, headers=good_hdrs)
    assert good_resp.status_code == 200
    assert good_resp.json()["valid"] is True
    assert good_resp.json()["decision"] == BindingVerdict.ALLOW

    guard_manifest = json.dumps({
        "f6_binding_id": binding_id,
        "f6_action": "write",
        "f6_resource": "repo/fi010.py",
        "f6_scope": "arif_forge",
    })
    guard_hash = hashlib.sha256(guard_manifest.encode("utf-8")).hexdigest()
    guard1 = guard_forge_call(
        mode="write",
        manifest=guard_manifest,
        actor_id=bound_actor,
        approved_action_hash=guard_hash,
        seal_verdict_id=seal_id,
        enforce=True,
    )
    assert guard1["decision"] == BindingVerdict.ALLOW
    assert guard1["blocked"] is False

    guard2 = guard_forge_call(
        mode="write",
        manifest=guard_manifest,
        actor_id=bound_actor,
        approved_action_hash=guard_hash,
        seal_verdict_id=seal_id,
        enforce=True,
    )
    assert guard2["decision"] == BindingVerdict.REJECT_REPLAY
    assert guard2["blocked"] is True


def test_15_unauthenticated_or_observe_session_cannot_mint_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "f6_bindings.db"
    vault_dir = tmp_path / "vault999"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "seal_chain.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")
    monkeypatch.setenv("VAULT999_PATH", str(vault_dir))
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))

    from arifosmcp.runtime.tools import _arif_judge_deliberate, _arif_session_init

    init_out = _arif_session_init(mode="init", actor_id="unverified-agent")
    sid = (
        init_out.get("session_id")
        or init_out.get("session", {}).get("session_id")
        or init_out["result"]["session_id"]
    )
    out = _arif_judge_deliberate(
        mode="judge",
        candidate='{"action": "write", "resource": "repo/x.py"}',
        actor_id="unverified-agent",
        session_id=sid,
        evidence_receipt={
            "query_sent": "status report check",
            "results_returned": 1,
            "urls_ingested": 1,
            "provider": "test",
            "bridge": "unit_test",
        },
    )
    assert out["verdict"] == "SEAL"
    assert "f6_binding_id" not in out
    assert "f6_binding_not_issued" in out

    with pytest.raises(ValueError):
        issue_authority_binding(
            actor_id="anon",
            authority="OBSERVE_ONLY",
            store=BindingStore(db_path),
        )


def test_16_critique_downgrade_creates_zero_bindings_in_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "f6_bindings.db"
    vault_dir = tmp_path / "vault999"
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "seal_chain.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")
    monkeypatch.setenv("VAULT999_PATH", str(vault_dir))
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))

    from arifosmcp.runtime.authority import bind_authority_state
    from arifosmcp.runtime.megaTools.tool_01_init_anchor import (
        build_authority_state_for_actor,
    )
    from arifosmcp.runtime.tools import (
        _arif_judge_deliberate_tool,
        _arif_session_init,
        get_session,
    )

    init_out = _arif_session_init(mode="init", actor_id="333-AGI")
    sid = (
        init_out.get("session_id")
        or init_out.get("session", {}).get("session_id")
        or init_out["result"]["session_id"]
    )
    sess = get_session(sid)
    assert sess is not None
    bind_authority_state(
        sess,
        build_authority_state_for_actor(
            "333-AGI",
            verified=True,
            verification_method="ed25519",
            verified_key_id="fi010-test-key",
        ),
    )
    sess["authority"] = "LIMITED_MUTATE"

    res = asyncio.run(
        _arif_judge_deliberate_tool(
            mode="judge",
            candidate='{"action": "write", "resource": "repo/fi010.py"}',
            actor_id="333-AGI",
            session_id=sid,
            evidence_receipt={
                "query_sent": "status report check",
                "results_returned": 1,
                "urls_ingested": 1,
                "provider": "test",
                "bridge": "unit_test",
            },
            action_class="MUTATE",
            heart_critique={"dignity": 0.2, "coercion": False, "reviewer": "555-ASI"},
        )
    )
    assert res["verdict"] == "HOLD"
    assert "f6_binding_id" not in res
    store = BindingStore(db_path)
    with store._connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM f6_bindings").fetchone()[0]
    assert count == 0


def test_17_human_consent_omission_cannot_bypass_consent(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")

    req_flag, _ = requires_human_consent("disclose:profile", "human/case-1")
    assert req_flag is True

    # Issuance rejects omitting consent_scope_id on human/consent scope
    with pytest.raises(ValueError, match="consent_scope_id required"):
        issue_authority_binding(
            actor_id="333-AGI",
            authority="LIMITED_MUTATE",
            scope="arif_forge",
            allowed_actions=["disclose:profile"],
            resource_patterns=["human/*"],
            store=store,
        )

    # Even if a pre-existing binding had no consent_scope_id, check_binding blocks it
    store.save(
        AuthorityBinding(
            binding_id="f6b-no-consent",
            actor_id="333-AGI",
            authority="LIMITED_MUTATE",
            scope="arif_forge",
            allowed_actions=["disclose:profile", "write"],
            resource_patterns=["human/*", "repo/*"],
            param_constraints={},
            not_before=_iso(-60),
            not_after=_iso(600),
            nonce="n-nc-1",
        )
    )
    blocked_prefix = check_binding(
        ActionRequest(
            binding_id="f6b-no-consent",
            actor_id="333-AGI",
            action="disclose:profile",
            resource="human/case-1",
        ),
        store,
        state_guard=_allow_guard,
        consume_nonce=False,
    )
    assert blocked_prefix["decision"] == BindingVerdict.REJECT_SCOPE

    blocked_flag = check_binding(
        ActionRequest(
            binding_id="f6b-no-consent",
            actor_id="333-AGI",
            action="write",
            resource="repo/a",
        ),
        store,
        state_guard=_allow_guard,
        require_consent=True,
        consume_nonce=False,
    )
    assert blocked_flag["decision"] == BindingVerdict.REJECT_SCOPE


def test_18_post_claim_consent_revocation_recheck(tmp_path: Path) -> None:
    store = BindingStore(tmp_path / "bindings.db")
    ledger = _write_ledger(
        tmp_path / "consent_ledger.json",
        scope_id="scope-race-1",
        actor="333-AGI",
        subject="human/case-race",
        axes=["use"],
        expiry=_iso(3600),
    )
    b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["human/*"],
        consent_scope_id="scope-race-1",
        consent_axes=["use"],
        consent_subject="human/case-race",
        store=store,
    )

    def race_revoking_guard(req: ActionRequest, binding: AuthorityBinding) -> tuple[bool, str]:
        # Simulate concurrent consent revocation happening right after initial check
        revoke_consent_scope(
            "scope-race-1",
            ledger_path=ledger,
            actor_id="F13",
            reason="concurrent revoke race",
            revocation_store=store.revocations,
        )
        return True, "ok"

    res = check_binding(
        ActionRequest(binding_id=b["binding_id"], actor_id="333-AGI", action="write", resource="human/case-race"),
        store,
        state_guard=race_revoking_guard,
        consent_ledger_path=ledger,
    )
    assert res["decision"] == BindingVerdict.REJECT_REVOKED


def test_19_rest_endpoint_auth_proxy_injection_and_minimal_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "server_bindings.db"
    evil_db = tmp_path / "evil_bindings.db"
    secret = "fi010-shared-secret-32-bytes-minimum"
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(db_path))
    monkeypatch.setenv("ARIFOS_SESSION_SECRET", secret)

    manifest = {"action": "write", "resource": "repo/ok.py"}
    mhash = canonical_action_fingerprint(manifest)
    # Plant a fake binding in caller-supplied evil_db to prove db_path is ignored
    issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/ok.py"],
        approved_action_hash=mhash,
        store=BindingStore(evil_db),
    )
    real_b = issue_authority_binding(
        actor_id="333-AGI",
        authority="LIMITED_MUTATE",
        scope="arif_forge",
        allowed_actions=["write"],
        resource_patterns=["repo/ok.py"],
        approved_action_hash=mhash,
        session_id="SEAL-sensitive-sid-should-not-leak",
        consent_scope_id=None,
        store=BindingStore(db_path),
    )

    from starlette.testclient import TestClient
    from arifosmcp.server import app
    from arifosmcp.runtime.act_token import mint_act

    client = TestClient(app)
    body = {
        "binding_id": real_b["binding_id"],
        "actor_id": "333-AGI",
        "action": "write",
        "resource": "repo/ok.py",
        "scope": "arif_forge",
        "manifest": manifest,
        "approved_action_hash": mhash,
        "db_path": str(evil_db),
        "consume_nonce": False,
    }

    # 1. Unauthenticated -> 401
    unauth = client.post("/kernel/f6/binding/verify", json=body)
    assert unauth.status_code == 401
    assert unauth.json()["reason_code"] == "UNAUTHENTICATED_CALLER"

    # 2. Bad HMAC -> 401
    raw_ok, hdrs_bad = _signed_headers("wrong-secret-00000000000000000000", body)
    bad_hmac = client.post("/kernel/f6/binding/verify", content=raw_ok, headers=hdrs_bad)
    assert bad_hmac.status_code == 401

    # 3. Stale timestamp (>60s) -> 401
    raw_stale, hdrs_stale = _signed_headers(secret, body, ts_offset=-120)
    stale = client.post("/kernel/f6/binding/verify", content=raw_stale, headers=hdrs_stale)
    assert stale.status_code == 401

    # 4. Proxied caller (X-Forwarded-For) -> 403
    raw_proxy, hdrs_proxy = _signed_headers(secret, body)
    hdrs_proxy["X-Forwarded-For"] = "203.0.113.10"
    proxied = client.post("/kernel/f6/binding/verify", content=raw_proxy, headers=hdrs_proxy)
    assert proxied.status_code == 403
    assert proxied.json()["reason_code"] == "EXTERNAL_PROXY_FORBIDDEN"

    # 5. Valid Bearer ACT for wrong actor -> 403 ACTOR_TOKEN_MISMATCH
    other_act, _ = mint_act(sid="SEAL-other", actor="other-agent", auth="LIMITED_MUTATE", av=True)
    wrong_act = client.post(
        "/kernel/f6/binding/verify",
        json=body,
        headers={"Authorization": f"Bearer {other_act}"},
    )
    assert wrong_act.status_code == 403
    assert wrong_act.json()["reason_code"] == "ACTOR_TOKEN_MISMATCH"

    # 6. Valid Bearer ACT for matching actor -> 200 with minimal non-leaking payload
    good_act, _ = mint_act(sid="SEAL-333", actor="333-AGI", auth="LIMITED_MUTATE", av=True)
    good = client.post(
        "/kernel/f6/binding/verify",
        json=body,
        headers={"Authorization": f"Bearer {good_act}"},
    )
    assert good.status_code == 200
    data = good.json()
    assert set(data.keys()) == {
        "valid",
        "decision",
        "reason_code",
        "binding_id",
        "checked_at_execution_time",
    }
    assert data["valid"] is True


def test_20_db_failure_in_guard_forge_call_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Point ARIFOS_F6_BINDING_DB at a directory path to trigger sqlite OperationalError
    bad_db_path = tmp_path / "not_a_file_dir"
    bad_db_path.mkdir()
    monkeypatch.setenv("ARIFOS_F6_BINDING_DB", str(bad_db_path))

    res = guard_forge_call(
        mode="write",
        manifest=json.dumps({"f6_binding_id": "f6b-any", "f6_action": "write", "f6_resource": "repo/a"}),
        actor_id="333-AGI",
        enforce=True,
    )
    assert res["decision"] == BindingVerdict.UNKNOWN
    assert res["blocked"] is True


def test_21_cross_language_canonical_fingerprint_parity() -> None:
    node_bin = shutil.which("node")
    ts_js = Path("/root/worktrees/fi-010-authority-loop/A-FORGE/dist/src/infrastructure/governance/bindingVerifier.js")
    if not node_bin or not ts_js.is_file():
        pytest.skip("node or built A-FORGE bindingVerifier.js absent")

    sample = {
        "z_num": 42,
        "a_nested": {"d": False, "b": ["alpha", "maruah-β"], "a": None},
        "intent": "FI-010 cross-language parity",
    }
    py_canon = canonical_json(sample)
    py_fp = canonical_action_fingerprint(sample)

    script = (
        f'import {{ canonicalJson, canonicalActionFingerprint }} from "{ts_js}";'
        f"const obj = {json.dumps(sample)};"
        "console.log(JSON.stringify({ c: canonicalJson(obj), f: canonicalActionFingerprint(obj) }));"
    )
    out = subprocess.check_output(
        [node_bin, "--input-type=module", "-e", script],
        text=True,
    ).strip()
    ts_res = json.loads(out)
    assert ts_res["c"] == py_canon
    assert ts_res["f"] == py_fp
