"""
Arif's Capability Token (ACT) — Spine P0 (inhabit, don't interrogate)

State rides with a signed token; the store is optional cache only.

Wire format (canonical — only birth path):
    act_v1.<base64url(payload_json)>.<hmac_sha256_hex>

Legacy verify-only (never mint):
    act_v1.<b64>.<b64sig>  → normalized into ACT claims (dual-accept window)
    arifos.v1.<b64>.<b64sig>  → legacy verify-only

Renamed from sct.py (Session Capability Token → Arif's Capability Token, 2026-08-07).

Merged from capability_token.py (2026-07-09 Spine P0):
  derive_verbs, apply_caveats, compute_authority_delta, derive_authority (measured only)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ACT_PREFIX = "act_v1"
ACT_V2_PREFIX = "act_v2"
LEGACY_SCT_PREFIX = "sct_v1"  # P2.1 dual-accept: verify sct_v1 during transition
ACT_VERSION = 1
ACT_V2_VERSION = 2
ACT_TOKEN_PREFIXES = ("act_v2.", "act_v1.", "sct_v1.", "arifos.v1.")
DEFAULT_TTL_SECONDS = 28800  # 8h — agentic autonomous sessions need headroom (was 3600)
UNMEASURED = "UNMEASURED"

DEFAULT_ED25519_PRIVATE_KEY_PATH = "/var/lib/arifos/act-ed25519-private.pem"
DEFAULT_ED25519_PUBLIC_KEY_PATH = "/etc/arifos/act-ed25519-public.pem"
DEFAULT_ED25519_KID = "arifos-act-ed25519-v1"


def is_act_token(value: Any) -> bool:
    """Return True if value looks like an ACT bearer token (v2, v1, or legacy)."""
    return isinstance(value, str) and value.startswith(ACT_TOKEN_PREFIXES)


VALID_AUTH = frozenset(
    {
        "OBSERVE_ONLY",
        "LIMITED_MUTATE",
        "FULL",
        "SOVEREIGN",
        "OPERATOR",
        "ANONYMOUS",
        # T3 grant 2026-08-07 by 888 SOVEREIGN: SYSTEM_CRON_WRITE tier.
        # Verified automation identity — scoped vault-write only.
        "SYSTEM_CRON_WRITE",
    }
)

MAX_DELEGATION_DEPTH = 3

# Lineage claims may only be written by mint_child_act(). mint_act() refuses
# them from any other caller so "this token is a child" cannot be forged.
LINEAGE_KEYS = frozenset(
    {"parent_sid", "parent_actor", "parent_auth", "delegation_depth", "redelegation_allowed"}
)

# Claims mint_child_act() may write. Everything else — including "auth" and
# "allowed" — is refused, so no caller can inflate a signed token's stated
# authority while its verb list stays narrow.
_DELEGATION_CLAIM_ALLOWLIST = LINEAGE_KEYS | {"operator_requested"}
_DELEGATION_SENTINEL = object()


class DelegationDenied(PermissionError):
    """WAJIB-4: a child token request that would exceed the parent is denied."""


# Metabolic verbs by authority band (no arif_act — public surface uses arif_forge)
AUTHORITY_VERBS: dict[str, list[str]] = {
    # Canonical surface = FORGE_NEXT_8 (2026-07-12):
    # init, observe, think, route, judge, forge, seal, memory
    # arif_critique → arif_think(mode=critique|redteam)
    # arif_compose → DELETED (agent composes own replies)
    # arif_bridge_connect → arif_route(intent=..., organ_tool=...) [W-05 FIX: no mode param]
    "OBSERVE_ONLY": [
        "arif_init",
        "arif_observe",
        "arif_think",
        "arif_route",
        # Read-only memory/judge: recall + validate. Write/decide modes
        # still HOLD inside the tools (P1.5 Holy 8 vs SCT contrast).
        "arif_memory",
        "arif_judge",
        # arif_seal REMOVED from anonymous band 2026-08-25 (DIR-E0 ship,
        # F11 hole closure): unverified actors never reach Lane A, not even
        # safe modes. Verified bands regain it via E1 ed25519 bind.
    ],
    "LIMITED_MUTATE": [
        "arif_init",
        "arif_observe",
        "arif_think",
        "arif_route",
        "arif_memory",
        "arif_judge",
        "arif_forge",
        "arif_seal",  # safe modes OBSERVE; mode=seal still L6 HOLD without FULL
        "arif_report",  # agents can PROPOSE, cannot COMMIT
    ],
    "FULL": [
        "arif_init",
        "arif_observe",
        "arif_think",
        "arif_route",
        "arif_memory",
        "arif_judge",
        "arif_forge",
        "arif_seal",
        "arif_report",
        "arif_commit",
    ],
    "SOVEREIGN": [
        "arif_init",
        "arif_observe",
        "arif_think",
        "arif_route",
        "arif_memory",
        "arif_judge",
        "arif_forge",
        "arif_seal",
        "arif_report",
        "arif_commit",
    ],
    # T3 grant 2026-08-07 by 888 SOVEREIGN: SYSTEM_CRON_WRITE.
    # Scoped verbs only — cron seals and observes; nothing else.
    # No arif_judge (cannot render verdicts), no arif_forge (cannot mutate
    # code), no arif_memory write modes (cannot mutate memory), no
    # arif_stage/arif_commit (cannot propose/commit). The full surface is
    # reachable ONLY via the constitutional three-call tick.
    "SYSTEM_CRON_WRITE": [
        "arif_init",
        "arif_observe",
        "arif_seal",
    ],
}

_AUTH_ORDER = {
    "OBSERVE_ONLY": 0,
    "LIMITED_MUTATE": 1,
    # T3 grant 2026-08-07 by 888 SOVEREIGN: SYSTEM_CRON_WRITE ranks between
    # LIMITED_MUTATE and FULL. It can be granted but cannot escalate higher.
    "SYSTEM_CRON_WRITE": 1.5,
    "FULL": 2,
    "SOVEREIGN": 3,
}

_FALLBACK_SECRET = secrets.token_bytes(32)
_PROD_SIGNING_KEY_PATHS = (
    "/opt/arifos/app/.signing_key",
    os.path.expanduser("~/.arifos/signing_key"),
)
_STRICT_TRUE_VALUES = frozenset({"1", "true", "yes", "y", "on", "strict"})


def _strict_mode_enabled() -> bool:
    """Use the existing production/strict environment conventions."""
    environment = os.getenv("ARIFOS_ENV", "").strip().lower()
    strict_flag = os.getenv("ARIFOS_STRICT_MODE", "").strip().lower()
    return environment in {"production", "prod"} or strict_flag in _STRICT_TRUE_VALUES


def _get_signing_secret() -> bytes:
    """Resolve the SCT HMAC key, failing closed in strict production."""
    secret = os.getenv("ARIFOS_SESSION_SECRET")
    if not secret:
        secret_file = os.getenv("ARIFOS_SESSION_SECRET_FILE")
        if secret_file and os.path.exists(secret_file):
            try:
                secret = Path(secret_file).read_text().strip()
            except OSError:
                secret = None
    if not secret:
        for env_file in ("/root/.secrets/kunci-root.env", "/root/.secrets/kunci-mas.env"):
            try:
                ef = Path(env_file)
                if ef.is_file():
                    for line in ef.read_text().splitlines():
                        line = line.strip()
                        if line.startswith("export ARIFOS_SESSION_SECRET=") or line.startswith(
                            "ARIFOS_SESSION_SECRET="
                        ):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            if val:
                                secret = val
                                break
                if secret:
                    break
            except OSError:
                pass
    if secret:
        return secret.encode() if isinstance(secret, str) else secret

    # Production 32-byte key file (merged from capability_token path)
    for path in _PROD_SIGNING_KEY_PATHS:
        try:
            p = Path(path)
            if p.is_file():
                raw = p.read_bytes()
                if len(raw) == 32:
                    return raw
                # Accept text secrets stored in that path
                text = raw.decode("utf-8", errors="ignore").strip()
                if text:
                    return text.encode()
        except OSError:
            continue

    if _strict_mode_enabled():
        logger.error("SCT: signing secret unavailable in strict production mode")
        raise RuntimeError("SCT signing secret unavailable in strict production mode")

    logger.warning("SCT: using process-local random fallback session secret")
    return _FALLBACK_SECRET


def derive_verbs(authority: str) -> list[str]:
    """Derive allowed_next_verbs from authority band. Never includes arif_act."""
    auth = (authority or "OBSERVE_ONLY").upper()
    verbs = list(AUTHORITY_VERBS.get(auth, AUTHORITY_VERBS["OBSERVE_ONLY"]))
    return ["arif_forge" if v == "arif_act" else v for v in verbs]


def derive_authority(
    G: float,
    C_dark: float,
    W3: float,
    profiles_ok: bool,
    witness_div: str,
    id_verified: bool,
    sig_verified: bool,
    context_score: float,
) -> tuple[str, str]:
    """
    Map *measured* APEX scalars → (authority, verdict).

    HARD RULE: call only when G/C_dark/W3 are real measurements.
    Birth with no measure stays identity band + UNMEASURED apex — do not call this.
    """
    if not id_verified:
        return ("OBSERVE_ONLY", "OBSERVE_ONLY")
    if W3 < 0.30:
        return ("OBSERVE_ONLY", "SABAR")
    if G < 0.50 or C_dark >= 0.30:
        return ("OBSERVE_ONLY", "VOID")
    if G < 0.80:
        return ("LIMITED_MUTATE", "SABAR")
    if not profiles_ok or witness_div == "NONE":
        return ("LIMITED_MUTATE", "SABAR")
    if W3 < 0.75:
        return ("LIMITED_MUTATE", "SABAR")
    if context_score < 0.50:
        return ("LIMITED_MUTATE", "SABAR")
    if sig_verified:
        return ("SOVEREIGN", "SEAL")
    return ("FULL", "SEAL")


def identity_band_authority(
    *,
    actor_verified: bool,
    signature_verified: bool = False,
    is_sovereign_principal: bool = False,
) -> str:
    """Birth authority without measured apex — identity only, no G theater.

    STAB-2026-08-09: verified non-sovereign agents are LIMITED_MUTATE, not FULL.
    FULL was over-granted and produced dual-source envelopes (authority_band=FULL
    while effective_verdict stayed OBSERVE_ONLY for unverified paths).
    """
    if not actor_verified:
        return "OBSERVE_ONLY"
    if signature_verified and is_sovereign_principal:
        return "FULL"  # measured apex still required for SOVEREIGN theater
    # Verified harness/agent — mutate reversible, not constitutional FULL seal band
    return "LIMITED_MUTATE"


@dataclass
class AuthorityDelta:
    from_auth: str
    to_auth: str
    reason: str
    sufficient: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "from": self.from_auth,
            "to": self.to_auth,
            "reason": self.reason,
            "sufficient": self.sufficient,
        }


def compute_authority_state(
    *,
    actor_id: str,
    actor_verified: bool,
    signature_verified: bool,
    is_sovereign_principal: bool,
    session_id: str,
    session_bound: bool,
    actor_bound: bool,
    authority_band: str | None = None,
    verification_method: str = "none",
    verification_reason: str = "no_identity_claim",
    expires_at: str = "",
) -> dict[str, Any]:
    """COMPUTE single canonical AuthorityState from all identity/session signals.

    Workstream 1 — replaces 5+ scattered authority fields with one deterministic
    function. Call at session birth (init/full) and embed result in response.

    Returns a dict matching AuthorityState schema from kernel_envelope.py.
    """
    # ── 1. Identity layer ──────────────────────────────────────────
    claimed_actor_id = actor_id or ""
    sovereign_identity = "ARIF_FAZIL"
    # Per WS1 spec: claim_recognized is whether a CLAIM was made (actor_id
    # provided), NOT whether the registry has confirmed it. Registry
    # confirmation is actor_verified. These are separate semantics.
    claim_recognized = bool(actor_id)
    cryptographically_verified = bool(signature_verified and actor_verified)

    # ── 2. Constitutional role ─────────────────────────────────────
    # Per WS1 spec: constitutional_role derives from REGISTRY recognition
    # (who the actor is), NOT from cryptographic verification (proof of identity).
    # Cryptographic verification lives in the identity layer above.
    # A claimed identity may be SOVEREIGN-role without yet being proven.
    if is_sovereign_principal:
        role = "SOVEREIGN"
        role_source = "identity_registry"
    elif actor_verified:
        role = "OPERATOR"
        role_source = "identity_registry"
    else:
        role = "ANONYMOUS"
        role_source = "identity_registry"

    # ── 3. Runtime grant ───────────────────────────────────────────
    band = (authority_band or "").upper()
    if band not in ("OBSERVE_ONLY", "LIMITED_MUTATE", "FULL", "SOVEREIGN"):
        # Derive from identity signals if no band provided
        if not actor_verified:
            band = "OBSERVE_ONLY"
        elif signature_verified and is_sovereign_principal:
            band = "FULL"
        else:
            band = "LIMITED_MUTATE"

    # Normalize SOVEREIGN band → FULL for runtime_grant (SOVEREIGN is a role, not a grant level)
    grant_level = "FULL" if band == "SOVEREIGN" else band

    verbs = list(AUTHORITY_VERBS.get(grant_level, AUTHORITY_VERBS["OBSERVE_ONLY"]))
    # Public surface: never leak internal alias arif_act
    verbs = ["arif_forge" if v == "arif_act" else v for v in verbs]

    mutation_allowed = grant_level in ("LIMITED_MUTATE", "FULL")
    seal_allowed = grant_level == "FULL"
    if not seal_allowed:
        verbs = [v for v in verbs if v != "arif_seal"]

    # ── 4. Session binding ─────────────────────────────────────────
    # Per WS1 spec: session_bound requires both the session to exist AND
    # the caller to declare it bound. actor_bound is recorded verbatim —
    # the canonical function does NOT override the caller's determination
    # (e.g. token-session mismatch detection lives in the caller).
    session_bound = bool(session_bound and bool(session_id))
    act_bound = bool(actor_bound)

    # ── 5. Effective action authority ──────────────────────────────
    # Per WS1 spec: effective_action_authority requires ALL THREE:
    # identity verified, actor bound to current session, session itself bound.
    # Token-session mismatch (token issued for sess-X, presented at sess-Y)
    # must surface as authorized=False because actor_bound=False.
    authorized = bool(
        actor_verified and actor_bound and session_bound and grant_level != "OBSERVE_ONLY"
    )
    if not actor_verified:
        reason_code = "identity_not_verified"
    elif not actor_bound:
        reason_code = "actor_not_bound_to_session"
    elif not session_bound:
        reason_code = "no_session"
    elif grant_level == "OBSERVE_ONLY":
        reason_code = "observe_only_grant"
    else:
        reason_code = "authorized"

    return {
        "identity": {
            "claimed_actor_id": claimed_actor_id,
            "sovereign_identity": sovereign_identity,
            "claim_recognized": claim_recognized,
            "cryptographically_verified": cryptographically_verified,
            "verification_method": verification_method,
            "verification_reason": verification_reason,
        },
        "constitutional_role": {
            "role": role,
            "source": role_source,
        },
        "runtime_grant": {
            "level": grant_level,
            "source": "session_capability_token",
            "allowed_verbs": verbs,
            "mutation_allowed": mutation_allowed,
            "seal_allowed": seal_allowed,
            "expires_at": expires_at,
        },
        "session": {
            "bound": session_bound,
            "session_id": session_id or "",
            "actor_bound": act_bound,
        },
        "effective_action_authority": {
            "authorized": authorized,
            "reason_code": reason_code,
        },
    }


def compute_authority_delta(
    token_auth: str,
    required: str,
    tool_name: str,
) -> AuthorityDelta:
    """Explicit authority delta for every tool call (attenuation-aware)."""
    token_level = _AUTH_ORDER.get((token_auth or "").upper(), -1)
    required_level = _AUTH_ORDER.get((required or "").upper(), -1)
    sufficient = token_level >= required_level
    return AuthorityDelta(
        from_auth=token_auth or "OBSERVE_ONLY",
        to_auth=required or "OBSERVE_ONLY",
        reason=f"{tool_name} requires {required}",
        sufficient=sufficient,
    )


def apply_caveats(
    claims: dict[str, Any],
    new_caveats: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Attenuate claims only — never widen authority or verbs.
    Returns a *new* claims dict (caller must re-mint/sign).
    """
    out = dict(claims)
    current_auth = str(out.get("auth") or "OBSERVE_ONLY")
    current_level = _AUTH_ORDER.get(current_auth, 0)
    narrowed_auth = current_auth
    narrowed_verbs = list(out.get("allowed") or derive_verbs(current_auth))
    caveats = list(out.get("caveats") or [])

    for caveat in new_caveats:
        ctype = caveat.get("type")
        value = caveat.get("value")
        if ctype == "max_action_class":
            requested = str(value or "OBSERVE_ONLY").upper()
            requested_level = _AUTH_ORDER.get(requested, -1)
            if requested_level > current_level:
                raise ValueError(
                    f"Caveat attempts to WIDEN authority: {current_auth} → {requested}. "
                    "Caveats can only narrow."
                )
            narrowed_auth = requested
            allowed_for = set(AUTHORITY_VERBS.get(requested, []))
            narrowed_verbs = [v for v in narrowed_verbs if v in allowed_for]
        elif ctype == "max_verb":
            if value not in narrowed_verbs:
                raise ValueError(f"Caveat references verb '{value}' not in current scope.")
            idx = narrowed_verbs.index(value)
            narrowed_verbs = narrowed_verbs[: idx + 1]
        elif ctype == "forbid_tool":
            if value in narrowed_verbs:
                narrowed_verbs = [v for v in narrowed_verbs if v != value]
        caveats.append(dict(caveat))

    out["auth"] = narrowed_auth
    out["allowed"] = narrowed_verbs
    out["caveats"] = caveats
    return out


def unmeasured_apex() -> dict[str, Any]:
    """Honest apex at birth — never invent G/C_dark/W3/h."""
    return {
        "G": UNMEASURED,
        "C_dark": UNMEASURED,
        "W3": UNMEASURED,
        "h": UNMEASURED,
    }


# P1 2026-10-27 (apex-scalar-disambiguation): one payload can carry two
# different G values — the federation aggregate (7-day tool-call metrics,
# no actor filter) and an actor-scoped reading frozen into the session token
# at mint. Neither carried a scope, so a reader could not tell which number
# described what (measured live: 0.5798 beside 0.3663, same response).
# Every APEX block must say which system it describes. Values are never
# rewritten — only labelled.
APEX_SCOPE_FEDERATION = "federation"
APEX_SCOPE_ACTOR = "actor"
APEX_FEDERATION_NOTE = "Federation baseline (7-day tool-call metrics), not this session's score."
APEX_ACTOR_NOTE = (
    "Actor-scoped 7-day reading frozen into this session's token at mint; "
    "not the federation aggregate."
)


def tag_apex_scope(
    apex: Any,
    *,
    scope: str = APEX_SCOPE_FEDERATION,
    note: str | None = None,
) -> dict[str, Any]:
    """Label APEX scalars with the system they describe (idempotent)."""
    payload = dict(apex) if isinstance(apex, dict) else {"value": apex}
    payload.setdefault("scope", scope)
    if note is None:
        note = APEX_FEDERATION_NOTE if scope == APEX_SCOPE_FEDERATION else APEX_ACTOR_NOTE
    payload.setdefault("note", note)
    return payload


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _get_verify_mode() -> str:
    """Resolve ACT verification mode: 'dual' (default) or 'ed25519_only'."""
    mode = (os.getenv("ARIFOS_ACT_VERIFY_MODE") or "dual").strip().lower()
    if mode in ("dual", "ed25519_only"):
        return mode
    logger.warning("ACT: unknown ARIFOS_ACT_VERIFY_MODE=%r; failing closed to ed25519_only", mode)
    return "ed25519_only"


def _load_ed25519_private_pem(pem_bytes: bytes) -> Any:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    key = load_pem_private_key(pem_bytes, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise RuntimeError("ACT v2 private key must be Ed25519")
    return key


def _load_ed25519_public_pem(pem_bytes: bytes) -> Any:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    key = load_pem_public_key(pem_bytes)
    if not isinstance(key, Ed25519PublicKey):
        raise RuntimeError("ACT v2 public key must be Ed25519")
    return key


def _get_ed25519_private_key() -> tuple[Any | None, str]:
    """Resolve issuer-only Ed25519 private key and active kid."""
    kid = (os.getenv("ARIFOS_ACT_ED25519_KID") or "").strip() or DEFAULT_ED25519_KID
    pem_env = (os.getenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_PEM") or "").strip()
    if pem_env:
        return _load_ed25519_private_pem(pem_env.encode("utf-8")), kid

    key_file = (os.getenv("ARIFOS_ACT_ED25519_PRIVATE_KEY_FILE") or "").strip()
    if key_file:
        p = Path(key_file)
        if not p.is_file():
            raise RuntimeError(f"ACT v2 private key file missing: {key_file}")
        return _load_ed25519_private_pem(p.read_bytes()), kid

    default_path = Path(DEFAULT_ED25519_PRIVATE_KEY_PATH)
    if default_path.is_file():
        return _load_ed25519_private_pem(default_path.read_bytes()), kid

    return None, kid


def _get_ed25519_public_keys() -> dict[str, Any]:
    """Resolve Ed25519 public key(s) keyed by kid (never requires private key)."""
    keys: dict[str, Any] = {}
    keyring_raw = (os.getenv("ARIFOS_ACT_ED25519_KEYRING_JSON") or "").strip()
    if keyring_raw:
        try:
            parsed = json.loads(keyring_raw)
            if isinstance(parsed, dict):
                for k, pem in parsed.items():
                    if isinstance(k, str) and isinstance(pem, str) and pem.strip():
                        keys[k] = _load_ed25519_public_pem(pem.encode("utf-8"))
        except Exception as exc:
            logger.error("ACT v2: invalid ARIFOS_ACT_ED25519_KEYRING_JSON: %s", exc)
            return {}
        return keys

    kid = (os.getenv("ARIFOS_ACT_ED25519_KID") or "").strip() or DEFAULT_ED25519_KID
    pem_env = (os.getenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM") or "").strip()
    if pem_env:
        try:
            keys[kid] = _load_ed25519_public_pem(pem_env.encode("utf-8"))
            return keys
        except Exception as exc:
            logger.error("ACT v2: invalid ARIFOS_ACT_ED25519_PUBLIC_KEY_PEM: %s", exc)
            return {}

    pub_file = (os.getenv("ARIFOS_ACT_ED25519_PUBLIC_KEY_FILE") or "").strip()
    if pub_file:
        try:
            p = Path(pub_file)
            if not p.is_file():
                logger.error("ACT v2: public key file missing: %s", pub_file)
                return {}
            keys[kid] = _load_ed25519_public_pem(p.read_bytes())
            return keys
        except Exception as exc:
            logger.error("ACT v2: failed loading public key file %s: %s", pub_file, exc)
            return {}

    default_pub = Path(DEFAULT_ED25519_PUBLIC_KEY_PATH)
    if default_pub.is_file():
        try:
            keys[kid] = _load_ed25519_public_pem(default_pub.read_bytes())
            return keys
        except Exception as exc:
            logger.error("ACT v2: failed loading default public key: %s", exc)
            return {}

    try:
        priv, priv_kid = _get_ed25519_private_key()
        if priv is not None:
            keys[priv_kid] = priv.public_key()
    except Exception:
        pass
    return keys


def _get_mint_version() -> int:
    """Determine token mint version: 2 (Ed25519) or 1 (legacy HMAC)."""
    raw = (os.getenv("ARIFOS_ACT_MINT_VERSION") or "auto").strip().lower()
    if raw in ("v1", "1"):
        return ACT_VERSION
    if raw in ("v2", "2"):
        return ACT_V2_VERSION
    if raw == "auto":
        try:
            priv, _ = _get_ed25519_private_key()
            return ACT_V2_VERSION if priv is not None else ACT_VERSION
        except Exception:
            return ACT_VERSION
    return ACT_V2_VERSION


def _sign(payload_b64: str) -> str:
    """Full 256-bit HMAC-SHA256 signature (G2, Fasa 1, 2026-08-30).

    Previously truncated to 16 hex chars (64-bit) — TODO P0.2 acknowledged in
    code. All newly minted tokens now carry the full 64-hex signature.
    Verifiers dual-accept: 64-char sig → full compare; 16-char sig → legacy
    compare (compat window until legacy tokens expire per TTL).
    """
    return hmac.new(_get_signing_secret(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


def mint_act(
    *,
    sid: str,
    actor: str,
    auth: str,
    av: bool,
    stage: str = "000",
    lane: str = "AGI",
    verdict_state: str = "OK",
    dominant_reason: str | None = None,
    allowed: list[str] | None = None,
    apex: dict[str, Any] | None = None,
    witness: dict[str, Any] | None = None,
    ttl: int = DEFAULT_TTL_SECONDS,
    kid: str = "default",
    canonical_id: str | None = None,
    version: int | None = None,
    jti: str | None = None,
    extra_claims: dict[str, Any] | None = None,
    _delegation_sentinel: object | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    Mint a signed Arif's Capability Token (ACT).

    Returns (token_string, claims_dict).
    apex values must be numbers or UNMEASURED — never fabricate scores.
    """
    now = int(time.time())
    auth_norm = (auth or "OBSERVE_ONLY").upper()
    if auth_norm not in VALID_AUTH:
        auth_norm = "OBSERVE_ONLY"

    allowed_list = list(allowed) if allowed is not None else derive_verbs(auth_norm)
    # Public surface: never leak internal alias arif_act
    allowed_list = ["arif_forge" if a == "arif_act" else a for a in allowed_list]

    apex_out = unmeasured_apex()
    if apex:
        for k in ("G", "C_dark", "W3", "h"):
            if k in apex:
                v = apex[k]
                if v == UNMEASURED or isinstance(v, (int, float)):
                    apex_out[k] = v
                # else leave UNMEASURED — refuse invented strings
        # P1 2026-10-28 (apex-scalar-disambiguation): carry the scope label
        # into the signed claims. The claims' apex is a THIRD G in the same
        # payload (actor-scoped); without the label a reader cannot tell it
        # from the federation aggregate or from the session baseline. Labels
        # are not scores - they are copied verbatim, never invented.
        for label in ("scope", "note"):
            if isinstance(apex.get(label), str) and apex.get(label):
                apex_out[label] = apex[label]

    # P0 BOUNDARY FIX (2026-07-19): canonicalize the actor at the issuance
    # boundary. The canonical machine actor is lowercase ``arif``; "ARIF" /
    # "Muhammad Arif" / greeting variants all collapse via the existing
    # ``normalize_actor_id``. Without this, every claim minted by the
    # kernel carries a different casing than the GEOX / WEALTH / WELL
    # organ validators expect, and the federation rejects the call.
    from arifosmcp.runtime.governance_identity import normalize_actor_id

    # STAB-2026-08-09 v3 (OPENCLAW): preserve canonical sovereign registry forms
    # exactly. "arif-fazil" / "arif_fazil" / "ariffazil" are machine-canonical
    # (did:web:arif-fazil.com registry + identity table variants, per c4cc9a429).
    # Normalizing them to "arif" inside the minted claim silently rewrites the
    # identity that arif_init just bound — a name changing without reason is
    # dishonesty. Only natural-language / greeting variants collapse.
    _canonical_forms = {"arif", "arif-fazil", "ariffazil", "arif_fazil"}
    _raw_lower = (actor or "").strip().lower()
    if _raw_lower in _canonical_forms:
        normalized_actor = _raw_lower
    else:
        normalized_actor = normalize_actor_id(actor) or (actor or "anonymous")

    target_version = version if version is not None else _get_mint_version()
    if target_version not in (ACT_VERSION, ACT_V2_VERSION):
        raise ValueError(f"Unsupported ACT mint version: {target_version}")

    claims: dict[str, Any] = {
        "act_v": target_version,
        "sid": sid,
        "actor": normalized_actor,
        "canonical_id": canonical_id,  # IDENTITY_CANON v1: principal for comparison, never a lane label
        "auth": auth_norm,
        "av": bool(av),
        "stage": stage or "000",
        "lane": lane or "AGI",
        "iat": now,
        "exp": now + int(ttl),
        "ttl": int(ttl),
        "nbf": now,
        "kid": kid,
        # INCREMENT-0 hygiene (2026-10-14): the ACT standing is an authority
        # axis, not a kernel verdict — stop wearing the verdict-named key on
        # the response surface (single verdict enum per envelope). Readers
        # fall back to the legacy key for tokens minted before this change.
        "standing": {
            "state": verdict_state or "OK",
            "dominant_reason": dominant_reason,
        },
        "apex": apex_out,
        "witness": witness
        or {
            "active": 1 if av else 0,
            "diversity": "PARTIAL" if av else "UNKNOWN",
        },
        "allowed": allowed_list,
    }

    if extra_claims:
        if _delegation_sentinel is not _DELEGATION_SENTINEL:
            raise ValueError(
                "extra_claims is reserved for mint_child_act(); no other caller "
                "may set claims on a minted token"
            )
        _rejected = sorted(set(extra_claims) - _DELEGATION_CLAIM_ALLOWLIST)
        if _rejected:
            raise ValueError(
                "extra_claims may only carry delegation lineage claims; rejected: "
                + ", ".join(_rejected)
            )
        for _k, _v in extra_claims.items():
            claims[_k] = _v

    if target_version == ACT_V2_VERSION:
        priv_key, default_kid = _get_ed25519_private_key()
        if priv_key is None:
            raise RuntimeError("ACT v2 Ed25519 private key unavailable (fail-closed)")
        claims["alg"] = "Ed25519"
        claims["kid"] = default_kid if (not kid or kid == "default") else kid
        claims["jti"] = jti or uuid.uuid4().hex
        dump = json.dumps(claims, sort_keys=True, separators=(",", ":"))
        payload_b64 = _b64url_encode(dump.encode("utf-8"))
        sig_bytes = priv_key.sign(f"{ACT_V2_PREFIX}.{payload_b64}".encode("ascii"))
        sig_b64 = _b64url_encode(sig_bytes)
        token = f"{ACT_V2_PREFIX}.{payload_b64}.{sig_b64}"
        return token, claims

    dump = json.dumps(claims, sort_keys=True, separators=(",", ":"))
    payload_b64 = _b64url_encode(dump.encode("utf-8"))
    sig = _sign(payload_b64)
    token = f"{ACT_PREFIX}.{payload_b64}.{sig}"
    return token, claims


def _verify_claims_common(
    claims: dict[str, Any],
    *,
    expected_actor: str | None,
    now: float | None,
    fc: Any,
) -> dict[str, Any] | None:
    ts = now if now is not None else time.time()
    exp = claims.get("exp")
    if exp is not None and ts > float(exp):
        fc("L11_TOKEN_EXPIRED")
        return None
    nbf = claims.get("nbf")
    if nbf is not None and ts < float(nbf):
        return None

    if expected_actor:
        claim_actor = str(claims.get("actor") or "")
        from arifosmcp.runtime.governance_identity import normalize_actor_id

        if claim_actor:
            _claim_norm = normalize_actor_id(claim_actor) or claim_actor.lower().strip()
            _expected_norm = normalize_actor_id(expected_actor) or expected_actor.lower().strip()
            if (
                _claim_norm != _expected_norm
                and _claim_norm != "anonymous"
                and _expected_norm != "anonymous"
            ):
                fc("L11_ACTOR_UNVERIFIED")
                return None

    return claims


def verify_act(
    token: str | None,
    *,
    expected_actor: str | None = None,
    now: float | None = None,
    failure_code: list[str] | None = None,
) -> dict[str, Any] | None:
    """
    Verify ACT signature + exp. Returns claims dict or None.

    Does not consult the session store.

    Fasa-4 C2 (2026-11-05): failure_code (optional, keyword-only) receives the
    TYPED failure — L11_ACTOR_UNVERIFIED vs L11_TOKEN_INVALID vs
    L11_TOKEN_EXPIRED — so callers can report actor-mismatch as identity
    failure instead of signature failure. Default (None) preserves legacy
    behavior exactly.
    """

    def _fc(code: str) -> None:
        if failure_code is not None:
            failure_code.append(code)

    if not token or not isinstance(token, str):
        return None

    verify_mode = _get_verify_mode()

    if token.startswith("arifos.v1."):
        if verify_mode == "ed25519_only":
            _fc("L11_LEGACY_HMAC_RETIRED")
            return None
        try:
            from arifosmcp.runtime.capability_token import verify_token

            payload = verify_token(token)
            if payload:
                claims = {
                    "sct_v": 1,
                    "sid": payload.sub,
                    "actor": payload.act,
                    "auth": payload.auth,
                    "av": getattr(payload, "av", False),
                    "stage": "000",
                    "lane": "AGI",
                    "iat": payload.iat,
                    "exp": payload.exp,
                    "ttl": payload.exp - payload.iat,
                    "nbf": payload.iat,
                    "kid": "default",
                    "verdict": {
                        "state": payload.apex.verdict,
                        "dominant_reason": None,
                    },
                    "apex": {
                        "G": payload.apex.G,
                        "C_dark": payload.apex.C_dark,
                        "W3": payload.apex.W3,
                        "h": payload.apex.h,
                    },
                    "witness": {
                        "active": payload.witness.active_count,
                        "diversity": payload.witness.diversity,
                    },
                    "allowed": payload.verbs,
                }
                if expected_actor:
                    _claim = str(claims.get("actor") or "").lower().strip()
                    _expected = str(expected_actor or "").lower().strip()
                    if _claim != _expected and _claim != "anonymous" and _expected != "anonymous":
                        _fc("L11_ACTOR_UNVERIFIED")
                        return None
                return claims
        except Exception:
            pass
        return None

    parts = token.split(".")
    if len(parts) != 3:
        _fc("L11_TOKEN_INVALID")
        return None
    prefix, payload_b64, sig = parts

    if prefix == ACT_V2_PREFIX:
        try:
            sig_bytes = _b64url_decode(sig)
        except Exception:
            _fc("L11_TOKEN_INVALID")
            return None
        if len(sig_bytes) != 64:
            _fc("L11_TOKEN_INVALID")
            return None

        try:
            raw = _b64url_decode(payload_b64)
            claims = json.loads(raw.decode("utf-8"))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            _fc("L11_TOKEN_INVALID")
            return None

        if not isinstance(claims, dict):
            _fc("L11_TOKEN_INVALID")
            return None
        if claims.get("act_v") != ACT_V2_VERSION or claims.get("alg") != "Ed25519":
            _fc("L11_TOKEN_INVALID")
            return None

        pub_keys = _get_ed25519_public_keys()
        if not pub_keys:
            _fc("L11_ED25519_KEY_UNAVAILABLE")
            return None
        tok_kid = claims.get("kid")
        if not isinstance(tok_kid, str) or tok_kid not in pub_keys:
            _fc("L11_TOKEN_INVALID")
            return None

        try:
            pub_keys[tok_kid].verify(sig_bytes, f"{ACT_V2_PREFIX}.{payload_b64}".encode("ascii"))
        except Exception:
            _fc("L11_TOKEN_INVALID")
            return None

        return _verify_claims_common(claims, expected_actor=expected_actor, now=now, fc=_fc)

    # P2.1 DUAL-ACCEPT: verify both act_v1 (new) and sct_v1 (legacy) prefixes
    if prefix != ACT_PREFIX and prefix != LEGACY_SCT_PREFIX:
        _fc("L11_TOKEN_INVALID")
        return None

    if verify_mode == "ed25519_only":
        _fc("L11_LEGACY_HMAC_RETIRED")
        return None

    try:
        expected_full = _sign(payload_b64)
    except RuntimeError:
        return None
    # G2 dual-length verification (2026-08-30): full 64-hex for new tokens,
    # legacy 16-hex window for tokens minted before the upgrade (TTL-bounded).
    if len(sig) == 64:
        if not hmac.compare_digest(expected_full, sig):
            _fc("L11_TOKEN_INVALID")
            return None
    else:
        if not hmac.compare_digest(expected_full[:16], sig[:16]):
            _fc("L11_TOKEN_INVALID")
            return None

    try:
        raw = _b64url_decode(payload_b64)
        claims = json.loads(raw.decode("utf-8"))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        _fc("L11_TOKEN_INVALID")
        return None

    if not isinstance(claims, dict):
        return None
    if (claims.get("act_v") or claims.get("sct_v")) != ACT_VERSION:
        return None

    return _verify_claims_common(claims, expected_actor=expected_actor, now=now, fc=_fc)


# SCT-era legacy aliases — dual-accept window (remove at migration close)
mint_sct = mint_act
verify_sct = verify_act


@dataclass
class Standing:
    """Resolved agent standing for one hop — inhabit this, don't re-earn."""

    valid: bool
    source: str  # sct | store | ephemeral | deny
    reason: str
    claims: dict[str, Any] = field(default_factory=dict)
    session_token: str | None = None
    session_id: str | None = None
    actor_id: str | None = None
    authority: str = "OBSERVE_ONLY"
    actor_verified: bool = False
    stage: str = "000"
    allowed: list[str] = field(default_factory=list)
    apex: dict[str, Any] = field(default_factory=unmeasured_apex)
    authority_delta: dict[str, Any] | None = None
    expired: bool = False

    def as_session_dict(self) -> dict[str, Any]:
        """Shape compatible with legacy validate_session()['session']."""
        return {
            "session_id": self.session_id,
            "actor_id": self.actor_id,
            "actor_verified": self.actor_verified,
            "authority": self.authority,
            "stage": self.stage,
            "lane": self.claims.get("lane", "AGI"),
            "allowed_next_verbs": list(self.allowed),
            "sct_source": self.source,
            "apex": dict(self.apex),
        }

    def as_auth_dict(self) -> dict[str, Any]:
        """Shape compatible with legacy validate_session() return."""
        return {
            "valid": self.valid,
            "session": self.as_session_dict() if self.valid else None,
            "reason": self.reason,
            "actor_id": self.actor_id,
            "session_id": self.session_id,
            "session_token": self.session_token,
            "authority": self.authority,
            "actor_verified": self.actor_verified,
            "source": self.source,
            "expired": self.expired,
            "apex_scalars": dict(self.apex),
            "authority_delta": self.authority_delta,
            "claims": dict(self.claims) if self.claims else {},
        }


def build_standing_apex(
    live: dict[str, Any] | None,
    scope: str = APEX_SCOPE_FEDERATION,
) -> dict[str, Any]:
    """Standing APEX built from live federation metrics.

    P1 2026-10-28 (memory-audit-zero-laundering): a canonical scalar the
    producer could not measure carries the UNMEASURED marker - never a bare
    null, never a fabricated zero. A bare null reads as "present, value
    zero-ish"; the marker reads as "not measured". Same convention as
    unmeasured_apex() - one convention, not two.

    A MEASURED zero stays zero (0.0 is a real reading); only "not measured"
    becomes the marker.

    P1 2026-10-28 (apex-scalar-disambiguation): every APEX block says WHICH
    system it describes - `scope` + `note` (federation aggregate vs
    actor-scoped). Two different G values can live in one payload; without
    the label a reader cannot tell which one describes what.
    """
    live = live if isinstance(live, dict) else {}
    if (live.get("sample_size") or 0) > 0:

        def _scalar(name: str) -> Any:
            value = live.get(name)
            return value if value is not None else UNMEASURED

        return tag_apex_scope(
            {
                "G": _scalar("G"),
                "C_dark": _scalar("C_dark"),
                "W3": _scalar("W3"),
                "h": _scalar("h"),
                "sample_size": live.get("sample_size"),
                "source": "apex_primitives.py",
            },
            scope=scope,
        )
    return tag_apex_scope(unmeasured_apex(), scope=scope)


def _claims_to_standing(
    claims: dict[str, Any],
    token: str,
    source: str,
    reason: str,
) -> Standing:
    # W-09 FIX (2026-08-05): Compute live APEX from tool_calls DB
    # instead of defaulting to UNMEASURED. Falls back to unmeasured_apex()
    # if the DB is unreachable or has no records.
    try:
        from arifosmcp.runtime.apex_primitives import compute_apex_from_metrics

        apex = build_standing_apex(compute_apex_from_metrics())
    except Exception:
        apex = tag_apex_scope(unmeasured_apex(), scope=APEX_SCOPE_FEDERATION)
    return Standing(
        valid=True,
        source=source,
        reason=reason,
        claims=claims,
        session_token=token,
        session_id=claims.get("sid"),
        actor_id=claims.get("actor"),
        authority=str(claims.get("auth") or "OBSERVE_ONLY"),
        actor_verified=bool(claims.get("av")),
        stage=str(claims.get("stage") or "000"),
        allowed=list(claims.get("allowed") or []),
        apex=dict(apex) if isinstance(apex, dict) else unmeasured_apex(),
    )


def refresh_sct_if_needed(
    claims: dict[str, Any],
    token: str,
    *,
    half_life_ratio: float = 0.5,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """
    Re-mint when past half TTL so standing stays continuous.
    Returns (token, claims, authority_delta|None).
    """
    now = int(time.time())
    iat = int(claims.get("iat") or now)
    exp = int(claims.get("exp") or (now + DEFAULT_TTL_SECONDS))
    ttl = int(claims.get("ttl") or DEFAULT_TTL_SECONDS)
    remaining = exp - now
    if remaining > ttl * half_life_ratio:
        return token, claims, None

    new_token, new_claims = mint_act(
        sid=str(claims.get("sid") or ""),
        actor=str(claims.get("actor") or "anonymous"),
        auth=str(claims.get("auth") or "OBSERVE_ONLY"),
        av=bool(claims.get("av")),
        stage=str(claims.get("stage") or "000"),
        lane=str(claims.get("lane") or "AGI"),
        verdict_state=str(
            ((claims.get("standing") or claims.get("verdict")) or {}).get("state") or "OK"
        ),
        dominant_reason=(
            (claims.get("standing") or claims.get("verdict") or {}).get("dominant_reason")
        ),
        allowed=list(claims.get("allowed") or []),
        apex=claims.get("apex") if isinstance(claims.get("apex"), dict) else None,
        witness=claims.get("witness") if isinstance(claims.get("witness"), dict) else None,
        ttl=ttl,
        kid=str(claims.get("kid") or "default"),
    )
    # Same authority — delta is null (TTL refresh only)
    return new_token, new_claims, None


def mint_from_session_record(sess: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Mint SCT from a legacy in-memory / file session row."""
    sid = str(sess.get("session_id") or sess.get("sid") or "")
    actor = str(sess.get("actor_id") or sess.get("actor") or "anonymous")
    auth = str(sess.get("authority") or sess.get("authority_mode") or "OBSERVE_ONLY")
    av = bool(sess.get("actor_verified", False))
    allowed = sess.get("allowed_next_verbs")
    if not isinstance(allowed, list):
        allowed = None
    return mint_act(
        sid=sid,
        actor=actor,
        auth=auth,
        av=av,
        stage=str(sess.get("stage") or "000"),
        lane=str(sess.get("lane") or "AGI"),
        verdict_state=str(sess.get("verdict") or auth or "OK"),
        allowed=allowed,
        apex=sess.get("apex") if isinstance(sess.get("apex"), dict) else None,
    )


def resolve_standing(
    session_token: str | None = None,
    session_id: str | None = None,
    actor_id: str | None = None,
    *,
    tool: str | None = None,
    mode: str | None = None,
    allow_store: bool = True,
) -> Standing:
    """
    Resolve standing for one hop.

    Priority:
      1. SCT verify (no store)
      2. Store rehydrate by session_id (legacy) → mint SCT
      3. Deny

    Ephemeral observe-only is left to the tool layer (sense.py) when
    source=deny and mode is pure sense.
    """
    # ── 1. Capability token path ──────────────────────────────────────────
    if session_token:
        _fc: list[str] = []
        claims = verify_act(session_token, expected_actor=actor_id, failure_code=_fc)
        if claims is None:
            # Distinguish expiry vs bad sig when possible
            raw_claims = None
            try:
                parts = session_token.split(".")
                if len(parts) == 3 and parts[0] in (ACT_PREFIX, ACT_V2_PREFIX, LEGACY_SCT_PREFIX):
                    raw_claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
                    if raw_claims and time.time() > float(raw_claims.get("exp", 0)):
                        return Standing(
                            valid=False,
                            source="deny",
                            reason="L11 AUTH: SCT expired",
                            session_id=raw_claims.get("sid") or session_id,
                            actor_id=actor_id or raw_claims.get("actor"),
                            expired=True,
                        )
            except Exception:
                pass
            if "L11_LEGACY_HMAC_RETIRED" in _fc:
                _reason = "L11 AUTH: legacy HMAC ACT retired (ed25519_only)"
            elif "L11_ED25519_KEY_UNAVAILABLE" in _fc:
                _reason = "L11 AUTH: Ed25519 public key unavailable"
            elif "L11_ACTOR_UNVERIFIED" in _fc:
                _reason = "L11 ACTOR_UNVERIFIED: token actor does not match expected actor"
            elif "L11_TOKEN_EXPIRED" in _fc:
                _reason = "L11 AUTH: SCT expired"
            else:
                _reason = "L11 AUTH: SCT invalid (signature or actor mismatch)"
            return Standing(
                valid=False,
                source="deny",
                reason=_reason,
                session_id=session_id,
                actor_id=actor_id,
            )

        token, claims, delta = refresh_sct_if_needed(claims, session_token)
        standing = _claims_to_standing(claims, token, source="act", reason="L11 AUTH: ACT valid")
        standing.authority_delta = delta
        return standing

    # ── 2. Legacy store path ──────────────────────────────────────────────
    if allow_store and session_id:
        try:
            from arifosmcp.runtime.tools import _SESSIONS

            sess = _SESSIONS.get(session_id)
        except Exception:
            sess = None

        if sess and isinstance(sess, dict):
            # Actor mismatch — case-insensitive (hermes == HERMES)
            _sess_actor = str(sess.get("actor_id") or "").lower().strip()
            _req_actor = str(actor_id or "").lower().strip()
            if _req_actor and _sess_actor and _sess_actor != _req_actor:
                return Standing(
                    valid=False,
                    source="deny",
                    reason="L11 AUTH: actor_id mismatch",
                    session_id=session_id,
                    actor_id=actor_id,
                )
            # TTL
            expires_at = sess.get("expires_at_unix", float("inf"))
            try:
                if time.time() > float(expires_at) + 300:
                    return Standing(
                        valid=False,
                        source="deny",
                        reason="L11 AUTH: session expired (24h limit + grace exceeded)",
                        session_id=session_id,
                        actor_id=actor_id or sess.get("actor_id"),
                        expired=True,
                    )
            except (TypeError, ValueError):
                pass

            token, claims = mint_from_session_record(sess)
            # Prefer explicit actor from call if session lacks it
            if actor_id and not claims.get("actor"):
                claims["actor"] = actor_id
            standing = _claims_to_standing(
                claims,
                token,
                source="store",
                reason="L11 AUTH: session valid (store; token minted)",
            )
            return standing

        # Persisted identity store fallback (existing dual path)
        try:
            from arifosmcp.runtime.session import _ensure_active_record

            persisted = _ensure_active_record(session_id)
            if persisted:
                row = {
                    "session_id": session_id,
                    "actor_id": persisted.get("actor_id") or actor_id or "anonymous",
                    "actor_verified": bool(persisted.get("signature_verified")),
                    "authority": "OBSERVE_ONLY",
                    "stage": persisted.get("stage", "000"),
                    "lane": persisted.get("lane", "AGI"),
                    "expires_at_unix": persisted.get(
                        "expires_at_unix", time.time() + DEFAULT_TTL_SECONDS
                    ),
                }
                token, claims = mint_from_session_record(row)
                return _claims_to_standing(
                    claims,
                    token,
                    source="store",
                    reason="L11 AUTH: session valid (persisted identity; token minted)",
                )
        except Exception:
            pass

        return Standing(
            valid=False,
            source="deny",
            reason="L11 AUTH: session_id not found or expired",
            session_id=session_id,
            actor_id=actor_id,
        )

    if not session_id and not session_token:
        return Standing(
            valid=False,
            source="deny",
            reason="L11 AUTH: session_id missing",
            actor_id=actor_id,
        )

    return Standing(
        valid=False,
        source="deny",
        reason="L11 AUTH: session_id not found or expired",
        session_id=session_id,
        actor_id=actor_id,
    )


def attach_continuity(response: dict[str, Any], standing: Standing) -> dict[str, Any]:
    """Echo next hop continuity fields onto a tool response dict."""
    if not isinstance(response, dict):
        return response
    if standing.session_token:
        response["session_token"] = standing.session_token
    if standing.session_id:
        response["session_id"] = standing.session_id
    response["authority"] = standing.authority
    response["autonomy_band"] = standing.authority
    response["band"] = standing.authority
    response["actor_verified"] = standing.actor_verified
    response.setdefault("apex_scalars", dict(standing.apex))
    response.setdefault("standing_source", standing.source)
    if standing.authority_delta is not None:
        response["authority_delta"] = standing.authority_delta
    # Put token in result blob too if present
    result = response.get("result")
    if isinstance(result, dict):
        if standing.session_token:
            result["session_token"] = standing.session_token
        if standing.session_id:
            result["session_id"] = standing.session_id
        result["authority"] = standing.authority
        result["autonomy_band"] = standing.authority
        result["band"] = standing.authority
        result["actor_verified"] = standing.actor_verified
        result.setdefault("apex_scalars", dict(standing.apex))
        result.setdefault("standing_source", standing.source)
    return response


def echo_canonical_session(
    response: Any,
    session_id: str | None = None,
    actor_id: str | None = None,
    session_token: str | None = None,
    autonomy_band: str | None = None,
    actor_cryptographically_verified: bool | None = None,
) -> Any:
    """
    Echo the one canonical session envelope onto any tool response dict or Pydantic model.
    Guarantees: session_id == token.sid == every verb echo.
    All 8 verbs return identical id, actor, band; band changes only via explicit re-init.
    """
    resolved_sid = session_id
    resolved_actor = actor_id
    resolved_band = autonomy_band
    resolved_token = session_token
    actor_verified = False
    crypto_verified = False
    # 0. Harvest existing fields from response if present
    if isinstance(response, dict):
        if not resolved_sid or resolved_sid in ("unknown", "UNKNOWN"):
            _cand_sid = response.get("session_id")
            if _cand_sid and _cand_sid not in ("unknown", "UNKNOWN"):
                resolved_sid = _cand_sid
            elif isinstance(response.get("act_claims"), dict) and response["act_claims"].get("sid"):
                resolved_sid = response["act_claims"]["sid"]
            elif isinstance(response.get("session"), dict) and response["session"].get(
                "session_id"
            ):
                resolved_sid = response["session"]["session_id"]
            elif isinstance(response.get("result"), dict):
                _res_sid = response["result"].get("session_id")
                if _res_sid and _res_sid not in ("unknown", "UNKNOWN"):
                    resolved_sid = _res_sid
                elif isinstance(response["result"].get("session_birth"), dict) and response[
                    "result"
                ]["session_birth"].get("session_id"):
                    resolved_sid = response["result"]["session_birth"]["session_id"]
        if not resolved_actor or resolved_actor == "anonymous":
            _cand_actor = response.get("actor_id")
            if not _cand_actor:
                if isinstance(response.get("actor"), dict):
                    _cand_actor = (
                        response["actor"].get("actor_id")
                        or response["actor"].get("claimed_id")
                        or response["actor"].get("id")
                        or response["actor"].get("actor")
                    )
                elif isinstance(response.get("actor"), str):
                    _cand_actor = response.get("actor")
            if not _cand_actor and isinstance(response.get("result"), dict):
                _cand_actor = (
                    response["result"].get("actor_id")
                    or response["result"].get("claimed_id")
                    or response["result"].get("actor")
                )
            if _cand_actor and _cand_actor != "anonymous":
                resolved_actor = _cand_actor
        if not resolved_token:
            resolved_token = response.get("session_token")
        if not resolved_band or resolved_band == "OBSERVE_ONLY":
            resolved_band = (
                response.get("autonomy_band") or response.get("band") or response.get("authority")
            )
    elif hasattr(response, "session_id"):
        if not resolved_sid or resolved_sid in ("unknown", "UNKNOWN"):
            _obj_sid = getattr(response, "session_id", None)
            if _obj_sid and _obj_sid not in ("unknown", "UNKNOWN"):
                resolved_sid = _obj_sid
        if not resolved_actor or resolved_actor == "anonymous":
            resolved_actor = getattr(response, "actor_id", None)
        if not resolved_token:
            resolved_token = getattr(response, "session_token", None)
        if not resolved_band or resolved_band == "OBSERVE_ONLY":
            resolved_band = getattr(response, "autonomy_band", None) or getattr(
                response, "band", None
            )

    # 1. Resolve token if provided
    if resolved_token or session_token:
        _tok = session_token or resolved_token
        try:
            payload = verify_act(_tok)
            if isinstance(payload, dict):
                if not resolved_sid or resolved_sid in ("unknown", "UNKNOWN"):
                    resolved_sid = payload.get("sid")
                if not resolved_actor or resolved_actor == "anonymous":
                    _p_actor = payload.get("actor")
                    if _p_actor and _p_actor != "anonymous":
                        resolved_actor = _p_actor
                if not resolved_band:
                    resolved_band = payload.get("auth")
                actor_verified = bool(payload.get("av", False))
                crypto_verified = bool(payload.get("crypto_verified", actor_verified))
                resolved_token = _tok
        except Exception:
            pass

    # 2. Resolve active session / in-memory session if needed
    if not resolved_sid:
        try:
            from arifosmcp.runtime.session import get_active_session

            resolved_sid = get_active_session()
        except Exception:
            pass

    if resolved_sid:
        try:
            from arifosmcp.runtime.tools import _SESSIONS

            sess = _SESSIONS.get(resolved_sid)
            if sess and isinstance(sess, dict):
                if not resolved_actor or resolved_actor == "anonymous":
                    resolved_actor = sess.get("actor_id") or resolved_actor
                if not resolved_band or resolved_band == "OBSERVE_ONLY":
                    resolved_band = (
                        sess.get("authority_band")
                        or sess.get("authority")
                        or sess.get("actor_band")
                        or resolved_band
                    )
                # HANDLE DISCIPLINE (ZEN 2026-12-30): a session_id is a NAME, not
                # authority. NEVER adopt the stored bearer token from the session
                # record for a bare handle — that turned validate/resume/refusals
                # into an owner-token echo for any caller who knew the id.
                # resolved_token comes only from the response itself (a fresh mint)
                # or a token the caller already presented.
                if sess.get("actor_verified") is not None:
                    actor_verified = bool(sess.get("actor_verified"))
                if sess.get("signature_verified") is not None:
                    crypto_verified = bool(sess.get("signature_verified"))
                elif sess.get("actor_cryptographically_verified") is not None:
                    crypto_verified = bool(sess.get("actor_cryptographically_verified"))
        except Exception:
            pass

    # 3. Resolve from _SESSION_IDENTITY registry if needed
    if resolved_sid and not actor_verified:
        try:
            from arifosmcp.runtime.session import get_session_identity

            ident = get_session_identity(resolved_sid)
            if ident:
                if (not resolved_actor or resolved_actor == "anonymous") and getattr(
                    ident, "actor_id", None
                ):
                    resolved_actor = ident.actor_id
                if getattr(ident, "verified", False):
                    actor_verified = True
                auth_ctx = getattr(ident, "auth_context", {}) or {}
                if auth_ctx.get("signature_verified") or auth_ctx.get("verified"):
                    crypto_verified = True
        except Exception:
            pass

    if not resolved_sid:
        resolved_sid = "anonymous-session"
    if not resolved_actor or str(resolved_actor).strip().lower() in (
        "anonymous",
        "openclaw-anon",
        "unknown",
        "null",
        "",
    ):
        resolved_actor = "anonymous"
        actor_verified = False
        crypto_verified = False
        band_str = "OBSERVE_ONLY"
    else:
        if not resolved_band:
            resolved_band = "OBSERVE_ONLY"
        band_str = str(resolved_band).upper()
        if band_str not in (
            "OBSERVE_ONLY",
            "LIMITED_MUTATE",
            "FULL",
            "SOVEREIGN",
            "ORANGE",
            "YELLOW",
            "GREEN",
            "RED",
        ):
            band_str = "OBSERVE_ONLY"
        if actor_cryptographically_verified is not None:
            crypto_verified = bool(actor_cryptographically_verified)

    if isinstance(response, dict):
        response["session_id"] = resolved_sid
        response["actor_id"] = resolved_actor
        response["autonomy_band"] = band_str
        response["band"] = band_str
        response["authority"] = band_str
        if resolved_token:
            response["session_token"] = resolved_token
            try:
                _payload = verify_act(resolved_token)
                if isinstance(_payload, dict):
                    response["act_claims"] = _payload
            except Exception:
                pass
        response["actor_verified"] = actor_verified
        response["actor_cryptographically_verified"] = crypto_verified
        # S3 (2026-09-22): ONE field, ONE meaning. `allowed_next_verbs` answers
        # "what may I do NEXT" — the session-state view. The band REPETOIRE is
        # already carried by the signed token's act_claims.allowed (AUTHORITY_VERBS
        # deliberately includes arif_seal at LIMITED_MUTATE for safe modes; mode=seal
        # gates at L6 inside). Filling the root from the band table while the inner
        # result carries a state-filtered list published two authorities for one
        # field in the same envelope (S4 family: seal_allowed=false beside a root
        # list advertising arif_seal). When the result already knows, echo it;
        # the band fill remains only for responses with no state view.
        _res_preview = response.get("result")
        if isinstance(_res_preview, dict) and "allowed_next_verbs" in _res_preview:
            response["allowed_next_verbs"] = list(_res_preview["allowed_next_verbs"] or [])
        elif "allowed_next_verbs" not in response or not response.get("allowed_next_verbs"):
            response["allowed_next_verbs"] = derive_verbs(band_str)

        res = response.get("result")
        if isinstance(res, dict):
            res["session_id"] = resolved_sid
            res["actor_id"] = resolved_actor
            res["autonomy_band"] = band_str
            res["band"] = band_str
            res["authority"] = band_str
            if resolved_token:
                res["session_token"] = resolved_token
                if "act_claims" in response:
                    res["act_claims"] = response["act_claims"]
            res["actor_verified"] = actor_verified
            res["actor_cryptographically_verified"] = crypto_verified
            if "allowed_next_verbs" not in res or not res.get("allowed_next_verbs"):
                res["allowed_next_verbs"] = derive_verbs(band_str)
        return response

    elif hasattr(response, "model_copy"):
        updates: dict[str, Any] = {}
        if hasattr(response, "session_id"):
            updates["session_id"] = resolved_sid
        if hasattr(response, "actor_id"):
            updates["actor_id"] = resolved_actor
        if hasattr(response, "autonomy_band"):
            updates["autonomy_band"] = band_str
        if hasattr(response, "session_token") and resolved_token:
            updates["session_token"] = resolved_token
        if hasattr(response, "actor_verified"):
            updates["actor_verified"] = actor_verified
        if hasattr(response, "actor_cryptographically_verified"):
            updates["actor_cryptographically_verified"] = crypto_verified

        if hasattr(response, "result") and isinstance(response.result, dict):
            res_copy = dict(response.result)
            res_copy["session_id"] = resolved_sid
            res_copy["actor_id"] = resolved_actor
            res_copy["autonomy_band"] = band_str
            res_copy["band"] = band_str
            res_copy["authority"] = band_str
            if resolved_token:
                res_copy["session_token"] = resolved_token
            res_copy["actor_verified"] = actor_verified
            res_copy["actor_cryptographically_verified"] = crypto_verified
            updates["result"] = res_copy

        if updates:
            try:
                response = response.model_copy(update=updates)
            except Exception:
                for k, v in updates.items():
                    try:
                        setattr(response, k, v)
                    except Exception:
                        pass
        return response

    return response


# ── WAJIB-4: delegation attenuation (2026-12-22) ────────────────────────────


def mint_child_act(
    *,
    parent_token: str,
    child_sid: str,
    child_actor: str,
    requested_auth: str,
    allowed: list[str] | None = None,
    ttl: int = DEFAULT_TTL_SECONDS,
    redelegation_allowed: bool = False,
    operator_requested: bool = False,
    stage: str = "000",
    lane: str = "AGI",
) -> tuple[str, dict[str, Any]]:
    """Mint a delegated child ACT. The ONLY sanctioned child mint path.

    Rules (WAJIB-4):
      * parent token must verify, be unexpired, and carry a verified actor
      * requested authority must be <= parent authority — wider is DENIED
      * child expiry never exceeds parent expiry
      * child verbs are parent verbs INTERSECT requested verbs (never widen)
      * delegation depth <= MAX_DELEGATION_DEPTH
      * redelegation requires explicit parent permission
      * `operator_requested` is recorded only — a human asking does not widen
        authority. This is the EIM1 shape.
    """
    fc: list[str] = []
    pclaims = verify_act(parent_token, failure_code=fc)
    if pclaims is None:
        if "L11_TOKEN_EXPIRED" in fc:
            raise DelegationDenied("parent token expired - no new child authority")
        raise DelegationDenied("parent token invalid or unverifiable")

    now = int(time.time())
    parent_exp = int(pclaims.get("exp") or 0)
    if parent_exp <= now:
        raise DelegationDenied("parent token expired - no new child authority")

    if not pclaims.get("av"):
        raise DelegationDenied("parent actor not verified - cannot delegate")

    parent_auth = str(pclaims.get("auth") or "OBSERVE_ONLY").upper()
    req = str(requested_auth or "OBSERVE_ONLY").upper()
    if req not in VALID_AUTH:
        raise DelegationDenied(f"unknown requested authority: {req!r}")

    p_level = _AUTH_ORDER.get(parent_auth, -1)
    r_level = _AUTH_ORDER.get(req, -1)
    if p_level < 0 or r_level < 0:
        raise DelegationDenied(f"unrankable authority band ({parent_auth} -> {req})")
    if r_level > p_level:
        raise DelegationDenied(
            f"requested authority {req} exceeds parent {parent_auth}"
            + (" (operator request does not widen authority)" if operator_requested else "")
        )

    parent_depth = int(pclaims.get("delegation_depth") or 0)
    if parent_depth >= 1 and not pclaims.get("redelegation_allowed"):
        raise DelegationDenied("redelegation not permitted by parent token")
    depth = parent_depth + 1
    if depth > MAX_DELEGATION_DEPTH:
        raise DelegationDenied(f"delegation depth {depth} exceeds max {MAX_DELEGATION_DEPTH}")

    child_ttl = max(1, min(int(ttl), parent_exp - now))

    parent_allowed = set(pclaims.get("allowed") or derive_verbs(parent_auth))
    wanted = set(allowed) if allowed is not None else set(derive_verbs(req))
    narrowed = sorted(wanted & parent_allowed)
    if not narrowed:
        raise DelegationDenied("requested verbs empty after parent intersection")

    extra: dict[str, Any] = {
        "parent_sid": pclaims.get("sid"),
        "parent_actor": pclaims.get("actor"),
        "parent_auth": parent_auth,
        "delegation_depth": depth,
        "redelegation_allowed": bool(redelegation_allowed),
    }
    if operator_requested:
        extra["operator_requested"] = True

    return mint_act(
        sid=child_sid,
        actor=child_actor,
        auth=req,
        av=bool(pclaims.get("av")),
        stage=stage,
        lane=lane,
        allowed=narrowed,
        ttl=child_ttl,
        extra_claims=extra,
        _delegation_sentinel=_DELEGATION_SENTINEL,
    )
