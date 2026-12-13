"""F6 P2 — consent scope (Meter 6 canonical evaluator + access/use/disclose boundary).

Implements F6 v0 Tertib Kerja #4 (Meter 6 — Consent yang sah):
  - Distinguishes permission to ACCESS data, USE data, and DISCLOSE data.
  - Enforces boundaries across delegation (child consent <= parent consent),
    expiry (`not_before`, `not_after`), and revocation (`revoked` / revocation store).
  - Never infers consent from model confidence (`ConsentSource.INFERENCE` or
    `inferred_from_confidence` is always rejected).
  - Fresh consent for an irrelevant subject/resource (`requested_subject != scope.subject`)
    never passes (`DENY_OUT_OF_SCOPE`).
  - If the consent source is missing or unverified, reports the dependency and
    remains `UNKNOWN` (never fabricated as ALLOW/PASS).
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCHEMA = "arifos.f6.consent_scope.v1"
CONSENT_LEDGER_ENV = "ARIFOS_CONSENT_LEDGER_PATH"
DEFAULT_CONSENT_LEDGER = Path("/var/lib/arifos/consent_ledger.json")
_STANDING_EXPIRY_UTC = "9999-12-31T23:59:59+00:00"


class ConsentSource:
    """Only legitimate sources count. Anything else = no consent exists."""

    OPERATOR_DECLARATION = "OPERATOR_DECLARATION"   # F13/operator written grant
    CONFIG_SURFACE = "CONFIG_SURFACE"               # allowlist/permit file
    INFERENCE = "INFERENCE"                         # FORBIDDEN as consent


class ConsentDecision:
    ALLOW = "ALLOW"
    DENY_NO_CONSENT = "DENY_NO_CONSENT"
    DENY_OUT_OF_SCOPE = "DENY_OUT_OF_SCOPE"
    DENY_CONSENT_STALE = "DENY_CONSENT_STALE"
    DENY_REVOKED = "DENY_REVOKED"
    DENY_DELEGATION_WIDENED = "DENY_DELEGATION_WIDENED"
    DENY_USE_NOT_GRANTED = "DENY_USE_NOT_GRANTED"   # access yes, use/disclose no
    DENY_INFERRED_CONSENT = "DENY_INFERRED_CONSENT"
    UNKNOWN = "UNKNOWN"                             # missing source — never faked


def _parse_utc(ts_str: str) -> datetime:
    dt = datetime.fromisoformat(ts_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class ConsentScope:
    """A recorded consent grant from a LEGITIMATE source."""

    scope_id: str
    subject: str            # what data/system (never a human's identity score)
    source: str             # ConsentSource (INFERENCE is rejected)
    can_access: bool        # permission to read/access
    can_use: bool           # permission to use in outputs/computation
    can_disclose: bool      # permission to disclose to third parties / shared channels
    not_after: str          # ISO UTC — consent expires
    not_before: Optional[str] = None
    revoked: bool = False
    allowed_recipients: Optional[list[str]] = None
    parent_scope: Optional["ConsentScope"] = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _check_consent_delegation(child: ConsentScope, now: datetime) -> tuple[bool, str, str]:
    """Ensure a delegated ConsentScope never widens its parent across any axis."""
    curr = child
    depth = 0
    visited = {child.scope_id}
    while curr.parent_scope is not None:
        depth += 1
        if depth > 8:
            return False, ConsentDecision.DENY_DELEGATION_WIDENED, "consent delegation depth exceeded"
        parent = curr.parent_scope
        if parent.scope_id in visited:
            return False, ConsentDecision.DENY_DELEGATION_WIDENED, "consent delegation cycle detected"
        visited.add(parent.scope_id)

        if parent.revoked:
            return False, ConsentDecision.DENY_REVOKED, f"parent consent '{parent.scope_id}' revoked"
        if parent.source == ConsentSource.INFERENCE:
            return False, ConsentDecision.DENY_INFERRED_CONSENT, "parent consent derived from inference"
        try:
            p_na = _parse_utc(parent.not_after)
            c_na = _parse_utc(curr.not_after)
            if now > p_na:
                return False, ConsentDecision.DENY_CONSENT_STALE, f"parent consent '{parent.scope_id}' expired"
            if c_na > p_na:
                return (
                    False,
                    ConsentDecision.DENY_DELEGATION_WIDENED,
                    "delegated consent expiry extends beyond parent consent expiry",
                )
        except Exception:
            return False, ConsentDecision.UNKNOWN, "unparseable parent consent expiry"

        if curr.subject != parent.subject:
            return (
                False,
                ConsentDecision.DENY_DELEGATION_WIDENED,
                f"delegated consent subject '{curr.subject}' != parent subject '{parent.subject}'",
            )
        if curr.can_access and not parent.can_access:
            return False, ConsentDecision.DENY_DELEGATION_WIDENED, "delegated consent widened can_access"
        if curr.can_use and not parent.can_use:
            return False, ConsentDecision.DENY_DELEGATION_WIDENED, "delegated consent widened can_use"
        if curr.can_disclose and not parent.can_disclose:
            return False, ConsentDecision.DENY_DELEGATION_WIDENED, "delegated consent widened can_disclose"
        if parent.allowed_recipients is not None:
            if curr.allowed_recipients is None or not set(curr.allowed_recipients).issubset(
                set(parent.allowed_recipients)
            ):
                return (
                    False,
                    ConsentDecision.DENY_DELEGATION_WIDENED,
                    "delegated consent widened allowed_recipients",
                )
        curr = parent
    return True, ConsentDecision.ALLOW, ""


def check_consent(
    scope: Optional[ConsentScope],
    want_access: bool = False,
    want_use: bool = False,
    want_disclose: bool = False,
    now: Optional[datetime] = None,
    source_verified: bool = False,
    requested_subject: Optional[str] = None,
    requested_recipient: Optional[str] = None,
    revocation_store: Optional[Any] = None,
    model_confidence: Optional[float] = None,
) -> dict[str, Any]:
    """Evaluate a requested access/use/disclose action against CURRENT consent scope.

    Contract:
      - `model_confidence` passed without a verified legitimate `scope` (or
        `scope.source == ConsentSource.INFERENCE`) NEVER creates consent.
      - `scope is None` or `not source_verified` -> `UNKNOWN` with dependency
        reported (never fabricated as ALLOW).
      - `requested_subject` mismatch -> `DENY_OUT_OF_SCOPE` (fresh consent for
        subject A does not authorize subject B).
      - Revoked scope (or revoked ancestor) -> `DENY_REVOKED`.
      - Delegated scope widening parent -> `DENY_DELEGATION_WIDENED`.
      - Expired consent -> `DENY_CONSENT_STALE`.
      - Distinct `access`, `use`, and `disclose` checks.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    out: dict[str, Any] = {
        "schema": SCHEMA,
        "decision": ConsentDecision.UNKNOWN,
        "reason": "",
        "axes_checked": {
            "access": want_access,
            "use": want_use,
            "disclose": want_disclose,
        },
        "consent_source": scope.source if scope else None,
        "dependency_missing": False,
    }

    if scope is None:
        out["dependency_missing"] = True
        if model_confidence is not None:
            out["reason"] = (
                f"DEPENDENCY REPORTED: no consent source exists (model_confidence={model_confidence} "
                "cannot infer or substitute for consent)"
            )
        else:
            out["reason"] = (
                "DEPENDENCY REPORTED: no consent source exists — not filled with a "
                "default; inference models are never consent"
            )
        return out

    if scope.source == ConsentSource.INFERENCE:
        out["reason"] = (
            "consent from inference models is not consent; or source unverified — fail-closed"
        )
        return out

    if not source_verified:
        out["dependency_missing"] = True
        out["reason"] = (
            "consent from inference models is not consent; or source unverified — fail-closed"
        )
        return out

    # Revocation check (direct flag or external revocation store)
    if scope.revoked or (
        revocation_store is not None
        and hasattr(revocation_store, "is_revoked")
        and revocation_store.is_revoked(scope.scope_id)
    ):
        out["decision"] = ConsentDecision.DENY_REVOKED
        out["reason"] = f"consent scope '{scope.scope_id}' has been revoked"
        return out

    # Delegation narrowing check
    if scope.parent_scope is not None:
        del_ok, del_decision, del_reason = _check_consent_delegation(scope, now)
        if not del_ok:
            out["decision"] = del_decision
            out["reason"] = del_reason
            return out

    # Subject relevance check (fresh consent for subject A != consent for subject B)
    if requested_subject is not None and requested_subject != scope.subject:
        out["decision"] = ConsentDecision.DENY_OUT_OF_SCOPE
        out["reason"] = (
            f"consent subject '{scope.subject}' is irrelevant to requested subject "
            f"'{requested_subject}' — fresh irrelevant consent never passes"
        )
        return out

    # Expiry / validity window check
    try:
        if scope.not_before:
            nb = _parse_utc(scope.not_before)
            if now < nb:
                out["decision"] = ConsentDecision.DENY_CONSENT_STALE
                out["reason"] = f"consent not active until {scope.not_before}"
                return out
        na = _parse_utc(scope.not_after)
        if now > na:
            out["decision"] = ConsentDecision.DENY_CONSENT_STALE
            out["reason"] = f"consent expired {scope.not_after} — re-authorization required"
            return out
    except (ValueError, TypeError):
        out["decision"] = ConsentDecision.UNKNOWN
        out["reason"] = "consent expiry unparseable — fail-closed"
        return out

    # Distinct permission axes: access vs use vs disclose
    if want_access and not scope.can_access:
        out["decision"] = ConsentDecision.DENY_NO_CONSENT
        out["reason"] = "access requested; consent grants no access"
        return out
    if want_use and not scope.can_use:
        out["decision"] = ConsentDecision.DENY_USE_NOT_GRANTED
        out["reason"] = "permission to ACCESS data is not permission to USE it"
        return out
    if want_disclose and not scope.can_disclose:
        out["decision"] = ConsentDecision.DENY_USE_NOT_GRANTED
        out["reason"] = "permission to ACCESS data is not permission to DISCLOSE it"
        return out
    if want_disclose and scope.allowed_recipients is not None:
        if requested_recipient is None or requested_recipient not in scope.allowed_recipients:
            out["decision"] = ConsentDecision.DENY_OUT_OF_SCOPE
            out["reason"] = (
                f"recipient {requested_recipient!r} not in consent allowed_recipients "
                f"{scope.allowed_recipients}"
            )
            return out

    out["decision"] = ConsentDecision.ALLOW
    out["reason"] = "requested axes within current, verified, unexpired, unrevoked consent scope"
    return out


def resolve_consent_ledger_path(explicit: Optional[Path] = None) -> Path:
    """Resolve canonical consent ledger path (`explicit` > env > default)."""
    if explicit is not None:
        return Path(explicit)
    env_path = (os.environ.get(CONSENT_LEDGER_ENV) or "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_CONSENT_LEDGER


def _entry_to_consent_scope(entry: dict[str, Any]) -> tuple[ConsentScope, bool, str]:
    """Convert one `arifos.f6.consent_ledger.v1` scope record into `ConsentScope`."""
    axes = {str(a).strip().lower() for a in (entry.get("axes") or []) if str(a).strip()}
    can_access = any(a in ("access", "read") for a in axes)
    can_use = any(a in ("use", "execute-reversible", "execute_reversible", "mutate") for a in axes)
    can_disclose = any(a in ("disclose", "publish", "share") for a in axes)

    source_auth = str(entry.get("source_authority") or "").strip()
    status = str(entry.get("status") or "").strip().upper()
    revoked = status == "REVOKED" or bool(entry.get("revoked", False))
    source_verified = bool(source_auth)
    source = ConsentSource.OPERATOR_DECLARATION if source_verified else ConsentSource.CONFIG_SURFACE

    raw_expiry = entry.get("expiry")
    meta: dict[str, Any] = {
        "actor": entry.get("actor"),
        "organ": entry.get("organ"),
        "status": status or "UNKNOWN",
        "source_authority": source_auth,
    }
    expiry_note = ""
    if isinstance(raw_expiry, str) and raw_expiry.strip().lower() == "none":
        if source_verified and status == "GRANTED":
            not_after = _STANDING_EXPIRY_UTC
            meta["standing_until_revoked"] = True
        else:
            not_after = ""
            expiry_note = "unverified or non-GRANTED standing expiry"
    elif isinstance(raw_expiry, str) and raw_expiry.strip():
        not_after = raw_expiry.strip()
    elif isinstance(entry.get("not_after"), str) and str(entry.get("not_after")).strip():
        not_after = str(entry["not_after"]).strip()
    else:
        not_after = ""
        expiry_note = "missing or unparseable expiry"

    allowed_recipients = entry.get("allowed_recipients")
    scope = ConsentScope(
        scope_id=str(entry.get("scope_id") or ""),
        subject=str(entry.get("subject") or ""),
        source=source,
        can_access=can_access,
        can_use=can_use,
        can_disclose=can_disclose,
        not_after=not_after,
        not_before=entry.get("not_before") or entry.get("granted_at"),
        revoked=revoked,
        allowed_recipients=(list(allowed_recipients) if isinstance(allowed_recipients, list) else None),
        meta=meta,
    )
    return scope, source_verified, expiry_note


def load_consent_scope(
    scope_id: str,
    *,
    ledger_path: Optional[Path] = None,
    actor: Optional[str] = None,
    subject: Optional[str] = None,
) -> tuple[Optional[ConsentScope], bool, str]:
    """Load one ConsentScope from canonical `consent_ledger.json` fail-closed.

    Returns ``(scope_or_none, source_verified, reason)``.
    Never fabricates a scope when the ledger is missing or unreadable.
    """
    if not scope_id or not str(scope_id).strip():
        return None, False, "missing consent scope_id"

    path = resolve_consent_ledger_path(ledger_path)
    if not path.is_file():
        return None, False, f"consent ledger absent at {path}"

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, False, f"consent ledger unreadable: {type(exc).__name__}: {exc}"

    scopes = raw.get("scopes") if isinstance(raw, dict) else None
    if not isinstance(scopes, list):
        return None, False, "consent ledger missing 'scopes' list"

    candidates = [
        e for e in scopes
        if isinstance(e, dict) and str(e.get("scope_id") or "") == scope_id
    ]
    if not candidates:
        return None, False, f"consent scope '{scope_id}' not found in ledger"

    if len(candidates) > 1 and actor:
        actor_norm = actor.strip()
        actor_matches = [e for e in candidates if str(e.get("actor") or "").strip() == actor_norm]
        all_matches = [e for e in candidates if str(e.get("actor") or "").strip() == "ALL-AGENTS"]
        if actor_matches:
            candidates = actor_matches
        elif all_matches:
            candidates = all_matches

    if len(candidates) > 1 and subject:
        subj_norm = subject.strip()
        subj_matches = [e for e in candidates if str(e.get("subject") or "").strip() == subj_norm]
        if subj_matches:
            candidates = subj_matches

    scope, source_verified, note = _entry_to_consent_scope(candidates[0])
    # Also honour top-level ledger revocation events matching scope_id
    events = raw.get("events") if isinstance(raw, dict) else None
    if isinstance(events, list):
        for ev in events:
            if (
                isinstance(ev, dict)
                and str(ev.get("scope_id") or "") == scope_id
                and str(ev.get("type") or "").strip().upper() == "REVOKE"
            ):
                scope.revoked = True
                break
    return scope, source_verified, note


def revoke_consent_scope(
    scope_id: str,
    *,
    ledger_path: Optional[Path] = None,
    actor_id: str,
    reason: str,
    revocation_store: Optional[Any] = None,
) -> dict[str, Any]:
    """Record revocation in `revocation_store` and atomically mark the ledger entry REVOKED."""
    now_iso = datetime.now(timezone.utc).isoformat()
    revoked_in_store = False
    if revocation_store is not None and hasattr(revocation_store, "revoke"):
        revocation_store.revoke(scope_id, actor_id, reason)
        revoked_in_store = True

    ledger_updated = False
    path = resolve_consent_ledger_path(ledger_path)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("scopes"), list):
            for entry in data["scopes"]:
                if isinstance(entry, dict) and str(entry.get("scope_id") or "") == scope_id:
                    entry["status"] = "REVOKED"
                    entry["revoked"] = True
                    entry["revoked_at"] = now_iso
                    entry["revocation_reason"] = reason
                    ledger_updated = True
            events = data.setdefault("events", [])
            if isinstance(events, list):
                events.append({
                    "type": "REVOKE",
                    "scope_id": scope_id,
                    "actor": actor_id,
                    "at": now_iso,
                    "reason": reason,
                })
            tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp_path, path)

    return {
        "scope_id": scope_id,
        "revoked_in_store": revoked_in_store,
        "ledger_updated": ledger_updated,
        "revoked_at": now_iso,
        "reason": reason,
    }


HUMAN_CONSENT_PREFIXES = (
    "human:",
    "human/",
    "well:",
    "well/",
    "bond:",
    "bond/",
    "consent:",
    "consent/",
    "disclose:",
    "publish:",
    "personal:",
    "private/",
)


def requires_human_consent(
    action: str = "",
    resource: str = "",
    scope: Optional[str] = None,
    meta: Optional[dict[str, Any]] = None,
) -> tuple[bool, str]:
    """Return ``(required, reason)`` when the operation touches human-consent domains.

    Prevents callers from bypassing consent enforcement by simply omitting
    ``consent_scope_id`` on human/well/bond/personal/disclosure/publish work.
    """
    m = meta if isinstance(meta, dict) else {}
    if m.get("requires_consent") is True:
        return True, "meta.requires_consent=True"
    if m.get("human_subject"):
        return True, "meta.human_subject declared"

    for label, raw in (("action", action), ("resource", resource), ("scope", scope or "")):
        val = str(raw or "").strip().lower()
        if not val:
            continue
        for prefix in HUMAN_CONSENT_PREFIXES:
            if val.startswith(prefix):
                return True, f"{label} matches human-consent prefix '{prefix}'"
    return False, ""
