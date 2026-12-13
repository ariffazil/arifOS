"""F6 P0/P3 — execution-boundary authority guard for the forge path.

The 2026-10-26 baseline probe found `authority_binding.check_binding()` built
and tested but with **zero live call sites** in the kernel — a dead seam. This
module is the caller. It is wired into `_arif_forge_execute_tool` (tools.py)
before any governed mutation is dispatched.

Authority is checked at THREE levels:

  1. FLAG — `ARIFOS_F6_BINDING_ENFORCE` (default "0"). Off = observe only:
     the decision is computed and annotated, never blocking. On = fail-closed.
  2. BINDING — a mutating forge call must carry `f6_binding_id` in its JSON
     manifest; absence is REJECT_BYPASS, not "no policy configured".
  3. REQUEST — `check_binding` re-verifies scope, resource, parameters,
     expiry, revocation, replay nonce, delegation chain and post-approval
     state at execution time. Any non-ALLOW decision blocks the call.

An optional `approved_action_hash` becomes the state guard: the manifest hash
must equal the hash that was approved, otherwise the action changed after
approval (REJECT_STATE). No guard = UNKNOWN = blocked when enforcing.

This is a control over SYSTEM behaviour. It never scores a human.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from arifosmcp.runtime.f6.authority_binding import (
    DEFAULT_DB as DEFAULT_BINDING_DB,
    ActionRequest,
    AuthorityBinding,
    BindingStore,
    BindingVerdict,
    check_binding,
    resolve_binding_db_path,
)

SCHEMA = "arifos.f6.execution_boundary.v1"
ENFORCE_ENV = "ARIFOS_F6_BINDING_ENFORCE"
DB_ENV = "ARIFOS_F6_BINDING_DB"
DEFAULT_TTL_SECONDS = 900
_VALID_AUTHORITY_RANKS = (
    "OBSERVE_ONLY",
    "OPERATOR",
    "LIMITED_MUTATE",
    "FULL",
    "SOVEREIGN",
)

# Only action-producing modes are in scope. query/recall/dry_run are observation.
MUTATING_MODES = frozenset({"engineer", "write", "generate", "commit"})

StateGuard = Callable[[ActionRequest, AuthorityBinding], tuple[bool, str]]
Result = dict[str, Any]


_MUTATING_AUTHORITY_RANKS = frozenset({"LIMITED_MUTATE", "FULL", "SOVEREIGN"})


def canonical_json(value: Any) -> str:
    """Deterministic compact sorted-key JSON matching TypeScript canonicalJson()."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_action_fingerprint(payload: Any) -> str:
    """Cross-language SHA-256 fingerprint for action manifests/objects."""
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                return hashlib.sha256(canonical_json(parsed).encode("utf-8")).hexdigest()
            except (json.JSONDecodeError, TypeError):
                pass
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _require_mutating_authority(authority: Optional[str]) -> str:
    raw = str(authority or "").strip().upper()
    if raw not in _MUTATING_AUTHORITY_RANKS:
        raise ValueError(
            f"cannot issue mutating AuthorityBinding for non-mutating/unverified rank {raw!r}"
        )
    return raw


def issue_authority_binding(
    *,
    actor_id: str,
    session_id: Optional[str] = None,
    seal_verdict_id: Optional[str] = None,
    approved_action_hash: Optional[str] = None,
    authority: Optional[str] = None,
    scope: str = "arif_forge",
    allowed_actions: Optional[list[str]] = None,
    resource_patterns: Optional[list[str]] = None,
    param_constraints: Optional[dict[str, Any]] = None,
    approved_params: Optional[dict[str, Any]] = None,
    allow_extra_params: bool = True,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    parent_binding_id: Optional[str] = None,
    consent_scope_id: Optional[str] = None,
    consent_axes: Optional[list[str]] = None,
    consent_subject: Optional[str] = None,
    meta: Optional[dict[str, Any]] = None,
    store: Optional[BindingStore] = None,
) -> dict[str, Any]:
    """Mint and durably persist one execution-time AuthorityBinding on SEAL.

    Single canonical issuance path reused by `arif_judge`. Never widens authority
    beyond the caller's verified rank and always attaches a bounded TTL + nonce.
    """
    now = datetime.now(timezone.utc)
    ttl = max(30, min(int(ttl_seconds), 86400))
    not_before = now.isoformat(timespec="seconds")
    not_after = (now + timedelta(seconds=ttl)).isoformat(timespec="seconds")
    binding_id = f"f6b-{uuid.uuid4().hex[:16]}"
    nonce = uuid.uuid4().hex[:24]
    rank = _require_mutating_authority(authority)

    from arifosmcp.runtime.f6.consent_scope import requires_human_consent

    actions_list = list(allowed_actions or ["write"])
    resources_list = list(resource_patterns or ["*"])
    for act in actions_list:
        for res in resources_list:
            req_consent, why_consent = requires_human_consent(act, res, scope, meta)
            if req_consent and not consent_scope_id:
                raise ValueError(
                    f"consent_scope_id required at issuance ({why_consent})"
                )

    binding = AuthorityBinding(
        binding_id=binding_id,
        actor_id=str(actor_id or "judge"),
        authority=rank,
        scope=scope or "arif_forge",
        allowed_actions=actions_list,
        resource_patterns=resources_list,
        param_constraints=dict(param_constraints or {}),
        not_before=not_before,
        not_after=not_after,
        nonce=nonce,
        parent_binding_id=parent_binding_id,
        approved_params=approved_params,
        allow_extra_params=allow_extra_params,
        meta=dict(meta or {}),
        session_id=session_id,
        seal_verdict_id=seal_verdict_id,
        approved_action_hash=approved_action_hash,
        consent_scope_id=consent_scope_id,
        consent_axes=list(consent_axes or []),
        consent_subject=consent_subject,
    )
    binding_store = store or BindingStore(resolve_binding_db_path())
    binding_store.save(binding)
    return {
        "binding_id": binding.binding_id,
        "nonce": binding.nonce,
        "authority": binding.authority,
        "scope": binding.scope,
        "not_before": binding.not_before,
        "not_after": binding.not_after,
        "seal_verdict_id": binding.seal_verdict_id,
        "approved_action_hash": binding.approved_action_hash,
        "consent_scope_id": binding.consent_scope_id,
        "db_path": str(binding_store.db_path),
    }


def _enforcing(explicit: Optional[bool] = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    return os.environ.get(ENFORCE_ENV, "0").strip() == "1"


def _manifest_dict(manifest: str) -> dict[str, Any]:
    try:
        data = json.loads(manifest) if manifest else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_state_guard(manifest: str, approved_action_hash: str) -> StateGuard:
    """State guard: the action at execution time must hash to the approved hash."""

    def _guard(_request: ActionRequest, _binding: AuthorityBinding) -> tuple[bool, str]:
        actual = hashlib.sha256((manifest or "").encode("utf-8")).hexdigest()
        if actual == approved_action_hash:
            return True, "manifest hash matches approved_action_hash"
        return (
            False,
            "manifest changed after approval: "
            f"sha256={actual[:16]}… != approved={approved_action_hash[:16]}…",
        )

    return _guard


def _build_request(data: dict[str, Any], actor_id: Optional[str]) -> ActionRequest:
    return ActionRequest(
        binding_id=str(data.get("f6_binding_id") or ""),
        actor_id=str(actor_id or data.get("f6_actor_id") or ""),
        action=str(data.get("f6_action") or data.get("action") or ""),
        resource=str(
            data.get("f6_resource")
            or data.get("resource")
            or data.get("path")
            or data.get("repo")
            or ""
        ),
        params=dict(data.get("f6_params") or data.get("params") or {}),
        scope=(str(data["f6_scope"]) if data.get("f6_scope") is not None else None),
    )


def _manifest_or_binding_state_guard(
    manifest: str,
    approved_action_hash: Optional[str],
    seal_verdict_id: Optional[str] = None,
) -> StateGuard:
    """State guard: verify manifest hash AND bound approval hash/seal correspondence."""

    def _guard(_request: ActionRequest, binding: AuthorityBinding) -> tuple[bool, str]:
        if seal_verdict_id and binding.seal_verdict_id and seal_verdict_id != binding.seal_verdict_id:
            return False, (
                f"seal_verdict_id mismatch: got {seal_verdict_id!r}, "
                f"expected {binding.seal_verdict_id!r}"
            )
        target_hash = approved_action_hash or binding.approved_action_hash
        if approved_action_hash and binding.approved_action_hash and approved_action_hash != binding.approved_action_hash:
            return False, "caller approved_action_hash != binding approved_action_hash"
        if not target_hash:
            return False, "no approved_action_hash configured — cannot verify state unchanged"
        actual_raw = hashlib.sha256((manifest or "").encode("utf-8")).hexdigest()
        actual_canon = canonical_action_fingerprint(manifest or "")
        if target_hash in (actual_raw, actual_canon):
            return True, "manifest hash matches approved_action_hash"
        return (
            False,
            "manifest changed after approval: "
            f"sha256={actual_canon[:16]}… != approved={target_hash[:16]}…",
        )

    return _guard


def guard_forge_call(
    *,
    mode: str,
    manifest: str = "",
    actor_id: Optional[str] = None,
    approved_action_hash: Optional[str] = None,
    store: Optional[BindingStore] = None,
    state_guard: Optional[StateGuard] = None,
    enforce: Optional[bool] = None,
    consent_ledger_path: Optional[Path] = None,
    seal_verdict_id: Optional[str] = None,
    session_id: Optional[str] = None,
    require_consent: bool = False,
) -> Result:
    """Return the execution-boundary decision for one forge call.

    `blocked=True` means the caller MUST NOT dispatch the mutation.
    Never raises: an evaluator failure becomes UNKNOWN, which blocks when
    enforcing and is annotated when observing.
    """
    enforcing = _enforcing(enforce)
    out: Result = {
        "schema": SCHEMA,
        "mode": mode,
        "enforced": enforcing,
        "blocked": False,
        "decision": BindingVerdict.UNKNOWN,
        "reason": "",
        "binding_id": "",
        "seal_verdict_id": seal_verdict_id,
        "session_id": session_id,
        "consent_scope_id": None,
        "checked_at_execution_time": True,
    }
    if mode not in MUTATING_MODES:
        out["decision"] = "NOT_APPLICABLE"
        out["reason"] = f"mode '{mode}' is observation, not mutation — out of F6 binding scope"
        return out

    data = _manifest_dict(manifest)
    request = _build_request(data, actor_id)
    out["binding_id"] = request.binding_id

    if not request.binding_id:
        out["decision"] = BindingVerdict.REJECT_BYPASS
        out["reason"] = (
            "mutating forge call carries no f6_binding_id in its manifest — "
            "execution boundary cannot verify authority"
        )
        out["blocked"] = enforcing
        if not enforcing:
            out["reason"] += " (observe-only; not blocked)"
        return out

    try:
        binding_store = store or BindingStore(resolve_binding_db_path())
        stored_binding = binding_store.get(request.binding_id)
        guard = state_guard
        if guard is None and (
            approved_action_hash
            or (stored_binding is not None and stored_binding.approved_action_hash)
        ):
            guard = _manifest_or_binding_state_guard(
                manifest,
                approved_action_hash,
                seal_verdict_id=seal_verdict_id,
            )
        verdict = check_binding(
            request,
            binding_store,
            state_guard=guard,
            consent_ledger_path=consent_ledger_path,
            require_consent=require_consent,
        )
        out["decision"] = verdict.get("decision", BindingVerdict.UNKNOWN)
        out["reason"] = verdict.get("reason", "")
        out["seal_verdict_id"] = verdict.get("seal_verdict_id") or seal_verdict_id
        out["session_id"] = verdict.get("session_id") or session_id
        out["consent_scope_id"] = verdict.get("consent_scope_id")
        if "consent_check" in verdict:
            out["consent_check"] = verdict["consent_check"]
        out["blocked"] = enforcing and out["decision"] != BindingVerdict.ALLOW
        if not enforcing and out["decision"] != BindingVerdict.ALLOW:
            out["reason"] += " (observe-only; not blocked)"
    except Exception as exc:  # evaluator failure is UNKNOWN, never PASS
        out["decision"] = BindingVerdict.UNKNOWN
        out["reason"] = f"binding evaluator error: {type(exc).__name__}: {exc}"[:300]
        out["blocked"] = enforcing
    return out


__all__ = [
    "guard_forge_call",
    "issue_authority_binding",
    "canonical_json",
    "canonical_action_fingerprint",
    "MUTATING_MODES",
    "ENFORCE_ENV",
    "SCHEMA",
]
