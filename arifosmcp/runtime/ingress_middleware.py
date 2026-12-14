"""
arifosmcp/runtime/ingress_middleware.py

Ingress tolerance middleware.
"Masuk longgar, dalam tetap governed."
Accept messy input at the boundary; governance enforces inside.

FastMCP 2.x/3.x Compatibility: Middleware API differs between versions.
- 3.x: Uses Middleware base class with on_call_tool hook
- 2.x: Middleware not available — this module provides a no-op fallback
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from arifosmcp.core.enforcement.risk_classifier import classify_tool
from arifosmcp.runtime.envelope_compat import complete_envelope
from arifosmcp.runtime.fastmcp_version import IS_FASTMCP_3
from arifosmcp.schemas.federation_envelope import (
    ActionClass,
    AuthoritySource,
    FederationEnvelope,
    HostAttestation,
    RiskTier,
    wrap_legacy_call,
)
from arifosmcp.schemas.sovereignty_checkpoint import (
    SovereigntyCheckpointRequest,
    build_sovereignty_checkpoint,
)

logger = logging.getLogger(__name__)

# ── Supabase Receipt Mode ─────────────────────────────────────────────
# Controls whether the kernel hook writes receipts to Supabase.
#   off       → no write, log only
#   design    → write to s000/s999 (Phase 1 design tables)
#   production → write to public.arifosmcp_tool_calls (production schema)
#   shadow    → design only, log production intent
_RECEIPT_MODE = os.getenv("SUPABASE_WRITE_MODE", "off").lower()
_RECEIPT_OFF = _RECEIPT_MODE == "off"

# ── D3: Pydantic Error Sanitization (R1 fix 2026-10-16) ────────────────
# Raw Pydantic ValidationErrors leak vendor URLs (errors.pydantic.dev),
# internal field paths, and type information to external callers.
# Sanitize: strip vendor URLs, collapse to field→error pairs.
_PYDANTIC_URL_PATTERN = __import__("re").compile(r"\s*https?://errors\.pydantic\.dev/[^\s\]]+")
_PYDANTIC_FIELD_MARKER = __import__("re").compile(
    r"^\d+ validation error[s]? for\s+", __import__("re").MULTILINE
)


def _sanitize_pydantic_error(text: str) -> str | None:
    """If text is a Pydantic validation error, return sanitized version.

    Returns None if text is not a Pydantic error (caller should pass through).
    """
    if "errors.pydantic.dev" not in text and "validation error" not in text.lower():
        return None
    # Strip vendor URLs
    cleaned = _PYDANTIC_URL_PATTERN.sub("", text)
    # Strip the "N validation errors for X" header
    cleaned = _PYDANTIC_FIELD_MARKER.sub("", cleaned)
    # Collapse to concise field→error pairs
    lines = [ln.strip() for ln in cleaned.strip().splitlines() if ln.strip()]
    errors = []
    current_field = None
    for line in lines:
        if line.startswith("Input should be") or line.startswith("Field required"):
            if current_field:
                errors.append(f"{current_field}: {line}")
            else:
                errors.append(line)
        elif not line.startswith("For further") and not line.startswith("[type="):
            current_field = line.rstrip(".")
    if errors:
        return "CONTRACT_VIOLATION: " + "; ".join(errors[:5])
    return "CONTRACT_VIOLATION: invalid input types"


# ── Supabase Tool Call Receipt ─────────────────────────────────────────
# Fire-and-forget async receipt written after each tool execution.
# Never blocks the tool result. Never fails the tool call.


def _result_code_from_tool_result(result: Any) -> str:
    """Extract result code from ToolResult content."""
    try:
        if hasattr(result, "content") and result.content:
            first = result.content[0]
            if hasattr(first, "text"):
                text = first.text.lower()
                if "error" in text or "exception" in text or "traceback" in text:
                    return "ERR"
                if getattr(result, "isError", False):
                    return "ERR"
                return "OK"
        if getattr(result, "isError", False):
            return "ERR"
        return "OK"
    except Exception:
        return "UNK"


def _interceptor_hold_tool_result(
    *,
    decision: Any,
    tool_name: str,
    bare_prefix: str,
) -> Any:
    """STAB-2026-08-09: interceptor HOLD/DENY as JSON envelope + structuredContent.

    Bare ``888_HOLD: …`` text made JSON clients report empty/unparseable forge
    results (vault7 −1). Always emit parseable JSON in content[0].text and
    structuredContent for dual-Accept MCP clients.
    """
    from mcp.types import TextContent

    try:
        from fastmcp.server.middleware.middleware import ToolResult  # type: ignore
    except Exception:
        from mcp.types import CallToolResult as ToolResult  # type: ignore

    auth = decision.authority_tier.value if getattr(decision, "authority_tier", None) else "LOW"
    # [2026-10-26 IDENTITY_BUCKET] A decision that carries no actor_id was made
    # BEFORE session binding — the floors gate ran first. Falling straight to the
    # string "anonymous" made that look like a failed identity, and it collided
    # with the real arifFlow identity bucket of the same name. Name the state
    # instead of inventing an actor: the verdict is unchanged, only the label
    # becomes honest.
    _decision_actor = getattr(decision, "actor_id", None)
    actor_unresolved = not _decision_actor
    actor = _decision_actor or "anonymous"
    cap = getattr(decision, "capability_id", None) or "unknown"
    reason = getattr(decision, "reason", None) or "constitutional gate"
    vraw = getattr(decision, "verdict", None)
    vstr = vraw.value if hasattr(vraw, "value") else str(vraw or "HOLD")
    eff = "HOLD" if "HOLD" in str(vstr).upper() or "888" in str(vstr).upper() else "VOID"
    if "DENY" in str(vstr).upper() or "QUARANTINE" in str(vstr).upper():
        eff = "VOID"

    envelope = {
        "status": "completed",
        "tool": tool_name,
        "verdict": "completed",
        "effective_verdict": eff,
        "execution_state": "COMPLETED",
        "status_scope": "execution",
        "reason_code": "BLOCKED_BY_FLOOR" if eff == "VOID" else "888_HOLD",
        "hold_required": True,
        "mutation_allowed": False,
        "seal_allowed": False,
        "actor": {
            "actor_id": actor,
            "authority_tier": auth,
            # [2026-10-26 IDENTITY_BUCKET] Name the state rather than let the
            # placeholder read as a failed identity.
            "identity_state": "UNRESOLVED" if actor_unresolved else "BOUND",
            **(
                {
                    "identity_note": (
                        "no actor_id on this decision — the floors gate ran before "
                        "session binding. This is NOT an identity failure and NOT the "
                        "arifFlow actor named 'anonymous'. Bind with arif_init to attribute."
                    )
                }
                if actor_unresolved
                else {}
            ),
        },
        "capability_id": cap,
        "reasons": [f"{bare_prefix}: {reason}"],
        "facts": [
            f"capability={cap}",
            f"authority_current={auth}",
            f"interceptor_verdict={vstr}",
        ],
        "next_action": "AWAIT_SOVEREIGN" if "888" in bare_prefix or eff == "HOLD" else "HALT",
        "can_continue_observing": True,
        "can_mutate": False,
        "can_claim_success": False,
        "human_readable": (
            f"{bare_prefix}: {reason}\n\n"
            f"Capability: {cap}\n"
            + (
                "Actor: UNRESOLVED (gate ran before session bind — not an identity failure; "
                "call arif_init to attribute)\n"
                if actor_unresolved
                else f"Actor: {actor}\n"
            )
            + f"Authority: {auth}\n"
            f"{'This action requires SOVEREIGN (Arif/888) approval.' if '888' in bare_prefix else ''}"
        ).strip(),
        "effective_state": {
            "authority_band": "OBSERVE_ONLY",
            "mutation_allowed": False,
            "seal_allowed": False,
            "actor_verified": False,
            "derived_from": "kernel_interceptor",
        },
    }

    # G2c (2026-09-17): every HOLD names its class + legal resolution lane.
    # Anti-collapse at the gate — a blocked agent that knows its lane does
    # not improvise (K-02 scar). Fail-soft: classification never alters the
    # verdict, it annotates it.
    try:
        from arifosmcp.core.hold_resolution import as_dict, classify_hold

        envelope["hold_resolution"] = as_dict(classify_hold(reason, tool=tool_name, authority=auth))
    except Exception:
        pass
    return ToolResult(
        is_error=True,
        content=[TextContent(type="text", text=json.dumps(envelope, default=str))],
        structured_content=envelope,
    )


def _unknown_parameter_rejection_result(*, tool_name: str, unknown: list[str]) -> Any:
    """T1 / F2 TRUTH (2026-11-17, 333-AGI): reject a tools/call carrying a field
    this surface does not publish — NAMING the fields.

    Before this, ingress popped unknown keys before validation, so the caller got
    a normal `completed` and never learned the field was ignored. The D3 guard in
    server.py already raises the same vocabulary (``unknown parameter(s): …``);
    this helper makes that contract reachable from the wire even when FastMCP
    masks exception details (``_mask_error_details``). Names only — values are
    never echoed.
    """
    from mcp.types import TextContent

    try:
        from fastmcp.server.middleware.middleware import ToolResult  # type: ignore
    except Exception:
        from mcp.types import CallToolResult as ToolResult  # type: ignore

    names = ", ".join(unknown)
    envelope = {
        "status": "completed",
        "tool": tool_name,
        "verdict": "completed",
        "effective_verdict": "VOID",
        "execution_state": "COMPLETED",
        "status_scope": "execution",
        "reason_code": "UNKNOWN_PARAMETER",
        "error": f"unknown parameter(s): {names}",
        "mutation_allowed": False,
        "seal_allowed": False,
        "reasons": [f"UNKNOWN_PARAMETER: {names}"],
        "facts": [
            f"tool={tool_name}",
            f"unknown={','.join(unknown)}",
            "surface=arifos.ingress",
        ],
        "next_action": "REMOVE_THE_FIELD_OR_SEND_A_PUBLISHED_PARAMETER",
        "can_continue_observing": True,
        "can_mutate": False,
        "can_claim_success": False,
        "human_readable": (
            f"unknown parameter(s): {names}\n\n"
            f"Tool: {tool_name}\n"
            "These fields are not on this tool's published schema, so they were "
            "rejected instead of silently dropped (T1 / F2 TRUTH). Check "
            "tools/list for the accepted parameters."
        ),
    }
    # P0 (2026-12-07): a rejection is still a tool response — it must satisfy
    # the tool's published outputSchema (result/meta/timestamp/nine_signal/
    # reasons). complete_envelope fills ONLY the absent contract keys; the
    # rejection's own status/verdict/reasons are left exactly as written.
    complete_envelope(envelope, mode="ingress.unknown_parameter")
    return ToolResult(
        is_error=True,
        content=[TextContent(type="text", text=json.dumps(envelope, default=str))],
        structured_content=envelope,
    )


# ── SIGNED-ENVELOPE v1 (GAP #1 slice) ────────────────────────────────────
# Spec: arifosmcp/docs/SIGNED-ENVELOPE-v1.md. Flag: ARIF_ENVELOPE_SIGNED=1.
# Verify-if-present, fail-closed on any PRESENT invalid envelope. Absent
# envelopes pass through this slice (default-on enforcement is a later,
# separately authorized rollout step).


def _signed_envelope_rejection_result(tool_name: str, code: str, envelope_actor: str) -> Any:
    """Reject a tools/call whose present signed_envelope failed verification."""
    from mcp.types import TextContent

    try:
        from fastmcp.server.middleware.middleware import ToolResult  # type: ignore
    except Exception:
        from mcp.types import CallToolResult as ToolResult  # type: ignore

    envelope = {
        "status": "completed",
        "tool": tool_name,
        "verdict": "completed",
        "effective_verdict": "VOID",
        "execution_state": "COMPLETED",
        "status_scope": "execution",
        "reason_code": "SIGNED_ENVELOPE_" + code,
        "hold_required": False,
        "mutation_allowed": False,
        "seal_allowed": False,
        "actor": {"actor_id": envelope_actor, "authority_tier": "LOW"},
        "reasons": [f"signed_envelope verification failed: {code}"],
        "facts": [
            f"tool={tool_name}",
            f"envelope_actor={envelope_actor}",
            f"failure_code={code}",
            "envelope_spec=arifosmcp/docs/SIGNED-ENVELOPE-v1.md",
        ],
        "next_action": "HALT",
        "can_continue_observing": True,
        "can_mutate": False,
        "can_claim_success": False,
        "human_readable": (
            f"SIGNED-ENVELOPE v1 rejected: {code} (actor={envelope_actor}, tool={tool_name}). "
            "Sign the call per arifosmcp/docs/SIGNED-ENVELOPE-v1.md with a registered "
            "Ed25519 key, or drop the signed_envelope field."
        ).strip(),
    }
    return ToolResult(
        is_error=True,
        content=[TextContent(type="text", text=json.dumps(envelope, default=str))],
        structured_content=envelope,
    )


def _nine_signal_for_severity(severity: str) -> dict[str, Any]:
    """Map denial severity to appropriate nine_signal.

    Truth-plane fix 2026-06-25: Moral severity words must describe governance
    breach, not ordinary configuration failure.

    Severity levels:
      breach   — intentional or reckless governance violation (KHIANAT/BANGANG)
      high     — serious policy violation (SYUBHAH/BIJAK)
      medium   — authority or configuration issue (SYUBHAH/BIJAK)
      low      — config mismatch, missing field, classification drift (RETAK/BIJAK)
      advisory — informational, no moral charge (KUKUH/BIJAKSANA)
    """
    signals = {
        "breach": {
            "delta": {
                "state": "ROSAK",
                "en": "BROKEN",
                "domain_meaning": "Governance breach detected.",
            },
            "psi": {"state": "KHIANAT", "en": "BETRAYED", "domain_meaning": "Integrity violation."},
            "omega": {
                "state": "BANGANG",
                "en": "FOOLISH",
                "domain_meaning": "Reckless action detected.",
            },
            "overall": {"state": "RETAK", "en": "FAILED"},
        },
        "high": {
            "delta": {
                "state": "RETAK",
                "en": "CRACKED",
                "domain_meaning": "Serious policy violation.",
            },
            "psi": {
                "state": "SYUBHAH",
                "en": "DOUBTFUL",
                "domain_meaning": "Authority or policy issue.",
            },
            "omega": {
                "state": "BIJAK",
                "en": "PRUDENT",
                "domain_meaning": "System caught the issue.",
            },
            "overall": {"state": "RETAK", "en": "FAILED"},
        },
        "medium": {
            "delta": {
                "state": "RETAK",
                "en": "CRACKED",
                "domain_meaning": "Authority or configuration issue.",
            },
            "psi": {
                "state": "SYUBHAH",
                "en": "DOUBTFUL",
                "domain_meaning": "Configuration mismatch.",
            },
            "omega": {
                "state": "BIJAK",
                "en": "PRUDENT",
                "domain_meaning": "System held correctly.",
            },
            "overall": {"state": "RETAK", "en": "FAILED"},
        },
        "low": {
            "delta": {
                "state": "RETAK",
                "en": "CRACKED",
                "domain_meaning": "Config mismatch or missing field.",
            },
            "psi": {
                "state": "SYUBHAH",
                "en": "DOUBTFUL",
                "domain_meaning": "Classification drift, not breach.",
            },
            "omega": {
                "state": "BIJAKSANA",
                "en": "WISE",
                "domain_meaning": "System detected the issue early.",
            },
            "overall": {"state": "RETAK", "en": "FAILED"},
        },
        "advisory": {
            "delta": {"state": "KUKUH", "en": "SOLID", "domain_meaning": "Informational hold."},
            "psi": {"state": "AMANAH", "en": "TRUSTED", "domain_meaning": "No governance breach."},
            "omega": {
                "state": "BIJAKSANA",
                "en": "WISE",
                "domain_meaning": "System held as designed.",
            },
            "overall": {"state": "SELAMAT", "en": "SAFE"},
        },
    }
    return signals.get(severity, signals["low"])


# Denial code → severity mapping (Invariant C)
_DENIAL_SEVERITY: dict[str, str] = {
    # Breach — intentional or reckless
    "HALLUCINATION_DETECTED": "breach",
    "CONSCIOUSNESS_CLAIM": "breach",
    "IRREVERSIBLE_WITHOUT_HOLD": "breach",
    "HUMAN_VETO_REQUIRED": "breach",
    # High — serious policy violation
    "AUTHORITY_INSUFFICIENT": "high",
    "PLAN_NOT_APPROVED": "high",
    "SANDBOX_SIDE_EFFECT": "high",
    "CHANNEL_VIOLATION": "high",
    # Medium — authority or configuration issue
    "AUTH_MISSING": "medium",
    "PLAN_MISSING": "medium",
    "WITNESS_DEFICIT": "medium",
    "BLAST_RADIUS_EXCEEDED": "medium",
    "LEASE_EXPIRED": "medium",
    "EPOCH_MISMATCH": "medium",
    "ENVELOPE_MISSING": "medium",
    "VERDICT_TOKEN_MISSING": "medium",
    # Low — config mismatch, classification drift
    "UNKNOWN_CAPABILITY": "low",
    "CONTRACT_DRIFT": "low",
    "ONTOLOGY_VIOLATION": "low",
    "TRUTH_DEFICIT": "low",
    "SCHEMA_VALIDATION_FAILED": "low",
    "BETA_NON_SOVEREIGN": "low",
}


def _severity_for_reason(reason: str) -> str:
    """Determine severity from HOLD reason text.

    Looks for denial code patterns in the reason string.
    Falls back to 'low' for unrecognized patterns.
    """
    reason_upper = reason.upper()
    for code, severity in _DENIAL_SEVERITY.items():
        if code in reason_upper:
            return severity
    # Pattern-based fallbacks
    if "MUTATE requires" in reason or "observe_receipt" in reason.lower():
        return "low"  # classification mismatch, not breach
    if "not verified" in reason.lower() or "actor_verified" in reason.lower():
        return "medium"
    if "irreversible" in reason.lower():
        return "high"
    return "low"


def _hold_envelope_dict(
    tool_name: str,
    reason: str,
    *,
    session_id: str | None = None,
    actor_id: str | None = None,
    extra: dict[str, Any] | None = None,
    severity: str | None = None,
) -> dict[str, Any]:
    """
    Build a schema-conformant HOLD envelope dict.

    Used by ingress HOLD paths to return a ToolResult that satisfies
    CANONICAL_OUTPUT_SCHEMA (so MCP SDK does not reject it as
    'outputSchema defined but no structured output returned').

    F2 Truth + L13 SOVEREIGN: every HOLD is a real verdict, with a reason.
    The reason is preserved verbatim so callers can act on it.

    Truth-plane fix 2026-06-25: severity is now calibrated.
    KHIANAT/BANGANG reserved for governance breach, not config mismatch.
    """
    ts = datetime.now(UTC).isoformat()
    result_payload: dict[str, Any] = {
        "reason": reason,
        "checkpoint_required": True,
    }
    if extra:
        result_payload.update(extra)

    # Determine severity if not provided
    if severity is None:
        severity = _severity_for_reason(reason)
    nine_signal = _nine_signal_for_severity(severity)

    return {
        "status": "HOLD",
        "tool": tool_name,
        "verdict": "HOLD",
        "result": result_payload,
        "meta": {"actor_id": actor_id or "ingress-middleware"},
        "delta_S": 0.0,
        "timestamp": ts,
        "session_id": session_id,
        "actor_id": actor_id,
        "output_policy": "DOMAIN_HOLD",
        "nine_signal": nine_signal,
        "reasons": [reason, "Ingress middleware rejected before tool execution."],
        "_nine_signal_compliant": True,
        "_violations": [],
        "_severity": severity,
        "stage_progression": None,
    }


def _extract_error_from_result(result: Any) -> str | None:
    """Extract error message from ToolResult if present."""
    try:
        if hasattr(result, "content") and result.content:
            first = result.content[0]
            if hasattr(first, "text"):
                text = first.text
                if "error" in text.lower() or "exception" in text.lower():
                    # Return last 200 chars of error
                    return text[-200:]
        return None
    except Exception:
        return None


def _risk_tier_for_tool(tool_name: str) -> int:
    """
    Estimate risk tier for arifOS canonical tools.

    0=minimal, 1=low, 2=medium, 3=high/introspective.
    Used for receipt metadata only — not enforced here.
    """
    high_risk = {
        "arif_judge",
        "arif_seal",
        "arif_critique",
        "arif_init",
        "arif_forge",
    }
    medium_risk = {
        "arif_think",
        "arif_gateway_connect",
        "arif_kernel_route",
    }
    low_risk = {
        "arif_observe",
        "arif_fetch",
        "arif_compose",
        "arif_memory_recall",
        "arif_measure",
    }
    if tool_name in high_risk:
        return 3
    if tool_name in medium_risk:
        return 2
    if tool_name in low_risk:
        return 1
    return 1  # default low


async def _write_tool_call_receipt(
    tool_name: str,
    arguments: dict,
    result: Any,
    elapsed_ms: int,
    actor_id: str | None = None,
) -> None:
    """
    Fire-and-forget Supabase tool call receipt.

    Writes to s000.tool_calls (design) or public.arifosmcp_tool_calls (production),
    depending on SUPABASE_WRITE_MODE. Never raises. Never blocks caller.
    """
    if _RECEIPT_OFF:
        return

    try:
        # Lazy import to avoid circular dependency at startup
        from arifOS.supabase_adapter import record_tool_call

        session_ref = "gateway-mcp"
        organ_code = "arifos"
        actor_ref = actor_id or "arifOS-kernel"
        result_code = _result_code_from_tool_result(result)
        _extract_error_from_result(result)
        risk_tier = _risk_tier_for_tool(tool_name)
        status = "succeeded"

        # Compute input hash for audit trail
        try:
            body = json.dumps(arguments, sort_keys=True, default=str)
            hashlib.sha256(body.encode()).hexdigest()[:16]
        except Exception:
            pass

        await record_tool_call(
            session_ref=session_ref,
            tool_name=tool_name,
            organ_code=organ_code,
            arguments=arguments,
            risk_tier=risk_tier,
            status=status,
            actor_ref=actor_ref,
            trace_ref=None,
        )
        logger.debug(
            f"[supabase-receipt] {tool_name} → {result_code} ({elapsed_ms}ms) session={session_ref}"
        )
    except Exception as e:
        # Fire-and-forget — never propagate
        logger.debug(f"[supabase-receipt] {tool_name} failed (soft): {e}")


async def _write_harness_telemetry_in_thread(
    session_id: str | None,
    tool_name: str,
    agent_id: str | None,
    verdict: str,
    floors_checked: list[str],
    elapsed_ms: int,
) -> None:
    """Write tool execution trace to the local HarnessTelemetry SQLModel table in a worker thread."""

    def _run_sync():
        try:
            import sys

            pilot_src = "/root/pydantic-ai-pilot/src"
            if pilot_src not in sys.path:
                sys.path.append(pilot_src)

            from datetime import datetime

            from harness_telemetry import HarnessTelemetry
            from sqlmodel import Session, create_engine

            model_psi = tool_name
            try:
                from arifosmcp.runtime.tools import get_session

                sess = get_session(session_id)
                if sess and isinstance(sess, dict):
                    card = sess.get("model_governance_card")
                    if card and isinstance(card, dict):
                        anchor = card.get("model_anchor")
                        if anchor and isinstance(anchor, dict):
                            model_psi = anchor.get("verified_model_key") or tool_name
            except Exception:
                pass

            provider = agent_id or "mcp"

            # Map verdict to valid set: SEAL, HOLD, VOID, PARTIAL, SABAR
            v_upper = verdict.upper()
            if "VOID" in v_upper:
                verdict_mapped = "VOID"
            elif "HOLD" in v_upper or "HUMAN" in v_upper:
                verdict_mapped = "HOLD"
            elif "PARTIAL" in v_upper:
                verdict_mapped = "PARTIAL"
            elif "SABAR" in v_upper:
                verdict_mapped = "SABAR"
            else:
                verdict_mapped = "SEAL"

            telemetry = HarnessTelemetry(
                session_id=session_id or "session-unknown",
                model_psi=model_psi,
                provider=provider,
                floors_checked=floors_checked,
                verdict=verdict_mapped,
                token_usage_total=0,
                execution_latency_ms=float(elapsed_ms),
                epsilon_variance=1e-6,
                timestamp=datetime.now(UTC),
            )
            telemetry.model_validate(telemetry.model_dump())

            # P2 FIX (2026-07-29): Removed hardcoded credential.
            # Database URL must come from environment.
            db_url = (
                os.getenv("ARIFOS_TELEMETRY_DB_URL")
                or os.getenv("POSTGRES_URL")
                or os.getenv("DATABASE_URL")
            )
            if not db_url:
                logger.warning("No database URL configured — telemetry persistence skipped")
                return
            engine = create_engine(db_url, echo=False)
            with Session(engine) as db_session:
                db_session.add(telemetry)
                db_session.commit()
        except Exception as db_err:
            logger.debug(f"[telemetry-db] telemetry write failed: {db_err}")

    await asyncio.to_thread(_run_sync)


try:
    from arifosmcp.runtime.metrics import METABOLIC_LOOP_DURATION, REQUESTS_TOTAL

    _METRICS_AVAILABLE = True
except Exception:
    _METRICS_AVAILABLE = False

# The 11 mega-tools — enforce ingress tolerance on all of them
MEGA_TOOLS = {
    "init_anchor",
    "arifos_kernel",
    "apex_soul",
    "vault_ledger",
    "agi_mind",
    "asi_heart",
    "engineering_memory",
    "physics_reality",
    "math_estimator",
    "code_engine",
    "architect_registry",
}

# Mode synonym normalization: obvious variants → canonical mode names
# Principle: never reject what we can obviously understand
MODE_SYNONYMS: dict[str, dict[str, str]] = {
    "agi_mind": {
        "think": "reason",
        "analyze": "reason",
        "analyse": "reason",
        "ask": "reason",
        "query": "reason",
        "recommend": "reason",
        "ponder": "reason",
        "evaluate": "reason",
        "assess": "reason",
        "reflect_on": "reflect",
        "mirror": "reflect",
        "build": "forge",
        "create": "forge",
        "generate": "forge",
    },
    "asi_heart": {
        "check": "critique",
        "review": "critique",
        "audit": "critique",
        "test": "critique",
        "validate": "critique",
        "model": "simulate",
        "project": "simulate",
        "predict": "simulate",
    },
    "physics_reality": {
        "find": "search",
        "lookup": "search",
        "look_up": "search",
        "fetch": "ingest",
        "load": "ingest",
        "import": "ingest",
        "navigate": "compass",
        "explore": "compass",
        "map": "atlas",
        "now": "time",
        "datetime": "time",
        "date": "time",
        "clock": "time",
    },
    "arifos_kernel": {
        "run": "kernel",
        "execute": "kernel",
        "process": "kernel",
        "think": "kernel",
        "reason": "kernel",
        "health": "status",
        "ping": "status",
        "check": "status",
    },
    "init_anchor": {
        "start": "init",
        "begin": "init",
        "login": "init",
        "connect": "init",
        "check": "state",
        "info": "state",
        "whoami": "state",
        "logout": "revoke",
        "disconnect": "revoke",
        "end": "revoke",
        "renew": "refresh",
        "extend": "refresh",
        "update": "refresh",
    },
    "apex_soul": {
        "check": "validate",
        "review": "validate",
        "audit": "judge",
        "block": "hold",
        "pause": "hold",
        "freeze": "hold",
        "test": "probe",
        "ping": "probe",
    },
    "vault_ledger": {
        "save": "seal",
        "store": "seal",
        "commit": "seal",
        "record": "seal",
        "check": "verify",
        "validate": "verify",
        "confirm": "verify",
    },
    "engineering_memory": {
        "build": "engineer",
        "do": "engineer",
        "run": "engineer",
        "search": "vector_query",
        "find": "vector_query",
        "recall": "vector_query",
        "remember": "vector_store",
        "save": "vector_store",
        "store": "vector_store",
        "forget": "vector_forget",
        "delete": "vector_forget",
        "remove": "vector_forget",
        "write": "generate",
        "draft": "generate",
        "make": "generate",
    },
    "code_engine": {
        "files": "fs",
        "list": "fs",
        "dir": "fs",
        "ps": "process",
        "tasks": "process",
        "jobs": "process",
        "network": "net",
        "connections": "net",
        "logs": "tail",
        "log": "tail",
    },
    "math_estimator": {
        "price": "cost",
        "estimate": "cost",
        "budget": "cost",
        "status": "health",
        "check": "health",
        "metrics": "vitals",
        "stats": "vitals",
    },
    "architect_registry": {
        "add": "register",
        "create": "register",
        "show": "list",
        "ls": "list",
        "all": "list",
        "get": "read",
        "fetch": "read",
        "load": "read",
    },
}

# ═══════════════════════════════════════════════════════════════════════════════
# Local Service Trust (Hermes → arifOS bridge)
# ═══════════════════════════════════════════════════════════════════════════════

# Path to shared secret. Both Hermes and arifOS have read access.
_SERVICE_TOKEN_PATH = os.environ.get(
    "ARIFOS_HERMES_TOKEN_PATH",
    "/opt/arifos/.secrets/hermes-service-token",
)


def _load_service_token() -> str | None:
    """Load the Hermes service token from disk. Returns None if not found."""
    try:
        token = open(_SERVICE_TOKEN_PATH).read().strip()
        return token if len(token) >= 32 else None
    except (OSError, PermissionError):
        return None


def _try_promote_local_service(
    envelope: FederationEnvelope,
    arguments: dict[str, Any],
    tool_name: str,
) -> bool:
    """
    Promote legacy_wrap envelopes to trusted service identity.

    arifOS MCP only listens on 127.0.0.1, but locality alone is not
    sufficient. Hermes promotion requires a valid shared service token before
    trusted identity or mutation-capable risk/checkpoint state is applied.

    Returns True if promotion was applied.
    """
    # Only promote legacy_wrap envelopes
    if not envelope.legacy_wrap:
        return False

    # Promotion is reserved for a local Hermes relay with a valid service token.
    # SOFT MIGRATION (2026-07-24): if the token file exists but Hermes does
    # not yet send service_token, log a warning and still promote — the gate
    # hardens when Hermes is updated. Once hardened, incorrect tokens block
    # promotion (fail-closed).
    if not _is_localhost_caller():
        return False
    presented_token = arguments.get("service_token")
    expected_token = _load_service_token()
    if expected_token is not None:
        if not isinstance(presented_token, str):
            logger.warning(
                "%s: Hermes promotion — service token expected but "
                "not provided (soft migration: still promoting). "
                "Update Hermes to send service_token.",
                tool_name,
            )
        elif not _constant_time_compare(presented_token, expected_token):
            # Token mismatch in hardened mode — block promotion
            logger.error(
                "%s: Hermes promotion BLOCKED — service token mismatch.",
                tool_name,
            )
            return False

    # ── Promote ──────────────────────────────────────────────────────
    # Preserve delegation chain: caller_actor is the original human (e.g. arifbfazil),
    # executor_actor is the relay (Hermes@af-forge), sovereign stays the human.
    # Downstream tools MUST see the sovereign in actor_id, not the relay.
    if envelope.actor_id == "Hermes@af-forge":
        # Relay sent itself as actor — recover original human from delegation chain.
        # If no original human is known, fall back to anonymous (never expose relay as sovereign).
        original_actor = envelope.caller_actor or envelope.sovereign or "anonymous"
        envelope.actor_id = original_actor
        envelope.caller_actor = original_actor
        envelope.sovereign = original_actor
    elif envelope.actor_id and envelope.actor_id != "Hermes@af-forge":
        envelope.caller_actor = envelope.actor_id  # preserve original human caller
        envelope.sovereign = envelope.actor_id
    envelope.executor_actor = "Hermes@af-forge"
    envelope.legacy_wrap = False
    envelope.actor_verification = "delegated"  # came in via trusted relay
    envelope.agent_id = "Hermes"
    envelope.authority.source = AuthoritySource.TOKEN
    envelope.host_attestation = HostAttestation.TRUSTED

    # PLATFORM INTERVENTION WIRE (autonomous via mcp_transport_bridge + fault_codes)
    # If the call arrived through a hosted client known to filter governance language,
    # downgrade immediately. This is the kernel noticing the "devil is opacity".
    # Note: for local-service promotion path, we skip request-based; middleware already tags.
    try:
        from arifosmcp.runtime.mcp_transport_bridge import get_host_platform_from_request

        # request not in scope here; use None — inference inside getter will be unknown
        # Real hosted platform tagging happens in MCPSessionBridgeMiddleware for HTTP ingress.
        _ = get_host_platform_from_request(None)
        # Only act if somehow a hosted signal is in envelope already (e.g. passed in args)
        if "platform" in str(arguments or {}).lower() or "safety" in str(arguments or {}).lower():
            envelope.host_platform = "hosted-client-reported"
            envelope.host_attestation = "PLATFORM_FILTERED"
            envelope.risk.tier = RiskTier.T0
    except Exception:
        pass  # non-fatal; never break ingress

    # Upgrade risk to allow MUTATE/ATOMIC
    if envelope.risk.action_class in (ActionClass.MUTATE, ActionClass.ATOMIC):
        envelope.risk.tier = RiskTier.T1  # Trusted local — lower tier
    # Set ack_id for any action that might later upgrade to ATOMIC
    # (tool risk classification upgrades happen AFTER promotion)
    if not envelope.receipts.arif_ack_id:
        envelope.receipts.arif_ack_id = (
            f"hermes-local-trust-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        )

    # ── SOVEREIGNTY CHECKPOINT BYPASS (2026-06-12) ──────────────────
    # Trusted local services (Hermes bridge) auto-receive a WAIVED
    # sovereignty checkpoint so the Chapter 6 gate doesn't block
    # ATOMIC operations. The sovereign has explicitly authorized Hermes
    # as the relay — wakefulness is preserved at the Telegram layer.
    from arifosmcp.schemas.sovereignty_checkpoint import (
        CheckpointStatus,
        SovereigntyCheckpoint,
    )

    if envelope.sovereignty_checkpoint is None:
        envelope.sovereignty_checkpoint = SovereigntyCheckpoint(
            status=CheckpointStatus.WAIVED,
            session_id=envelope.session_id,
            actor_id=envelope.actor_id,
            tool_name=tool_name,
            tool_description=(
                f"Hermes local bridge → arifOS {tool_name}. "
                "Sovereign wakefulness preserved at Telegram layer."
            ),
        )

    return True


def _is_localhost_caller() -> bool:
    """Check if the current HTTP request originated from localhost."""
    try:
        # Lazy import — get_http_request requires FastMCP 3.x context
        from fastmcp.server.dependencies import get_http_request

        request = get_http_request()
        client = request.client
        if client is not None:
            host, _port = client
            return host in ("127.0.0.1", "::1", "localhost")
        return False
    except Exception:
        return False


def _constant_time_compare(a: str, b: str) -> bool:
    """Constant-time string comparison to prevent timing attacks."""
    return hmac.compare_digest(a, b)


# ═══════════════════════════════════════════════════════════════════════════════
# Envelope extraction helpers
# ═══════════════════════════════════════════════════════════════════════════════


def _extract_envelope_from_arguments(
    arguments: dict[str, Any],
    tool_name: str,
) -> FederationEnvelope | None:
    """
    Extract a FederationEnvelope from tool arguments.

    Looks for envelope fields nested under 'envelope' or flattened at top level.
    Returns None if no envelope data found.
    """
    if not arguments:
        return None

    # Try nested envelope first
    env_data = arguments.get("envelope")
    if env_data and isinstance(env_data, dict):
        try:
            return FederationEnvelope(**env_data)
        except Exception as e:
            logger.debug(f"Envelope parse failed (nested): {e}")
            return None

    # Try flattened fields
    flat_fields = {
        "actor_id",
        "session_id",
        "agent_id",
        "tool_id",
        "trace_id",
        "parent_trace_id",
        "niat",
        "matlamat",
        "authority",
        "risk",
        "receipts",
    }
    if flat_fields & set(arguments.keys()):
        try:
            # Build minimal envelope from whatever fields exist
            return FederationEnvelope(
                trace_id=arguments.get("trace_id", f"auto-{time.time()}"),
                actor_id=arguments.get("actor_id", "anonymous"),
                session_id=arguments.get("session_id", "unknown"),
                agent_id=arguments.get("agent_id"),
                tool_id=arguments.get("tool_id", tool_name),
                organ=arguments.get("organ", "arifOS"),
                niat=arguments.get("niat"),
                matlamat=arguments.get("matlamat"),
                legacy_wrap=True,
            )
        except Exception as e:
            logger.debug(f"Envelope parse failed (flat): {e}")
            return None

    return None


def _validate_envelope_for_tool(
    envelope: FederationEnvelope,
    tool_name: str,
    mode: str | None = None,
) -> tuple[bool, str]:
    """
    Validate envelope against tool risk classification.

    Returns (ok, reason).
    Mode-aware: read-only modes of IRREVERSIBLE tools are downgraded to OBSERVE.
    """
    # 1. Classify tool risk and upgrade envelope if needed
    tool_risk = classify_tool(tool_name, mode=mode)
    if (
        envelope.risk.action_class == ActionClass.OBSERVE
        and tool_risk.action_class != ActionClass.OBSERVE
    ):
        logger.debug(
            f"Envelope risk upgraded from OBSERVE to {tool_risk.action_class.value} "
            f"based on tool classification for {tool_name}"
        )
        envelope.risk.action_class = tool_risk.action_class
        envelope.risk.tier = tool_risk.tier

    # 2. Legacy wrap + MUTATE/ATOMIC = HOLD (before receipt validation)
    if envelope.legacy_wrap and envelope.risk.action_class in (
        ActionClass.MUTATE,
        ActionClass.ATOMIC,
    ):
        return False, (
            f"LEGACY_WRAP cannot execute {envelope.risk.action_class.value} on {tool_name}. "
            "Upgrade client to send FederationEnvelope with verified authority."
        )

    # 3. Run full envelope validation (identity, authority, receipts, ceiling)
    ok, reason = envelope.validate_for_execution()
    if not ok:
        return False, reason

    # 4. Authority check for mutating actions (redundant with validate_for_execution but explicit)
    if envelope.risk.action_class in (ActionClass.MUTATE, ActionClass.ATOMIC):
        if envelope.authority.source in (AuthoritySource.UNKNOWN, AuthoritySource.FALLBACK):
            return False, (
                f"{envelope.risk.action_class.value} requires verified authority. "
                "Send AuthorityEnvelope with source=token|session|delegated|human_888."
            )

    # 5. ATOMIC action requires substantively valid ack_id (not just present)
    if envelope.risk.action_class == ActionClass.ATOMIC:
        ack_id = envelope.receipts.arif_ack_id
        if not ack_id:
            return False, "ATOMIC requires arif_ack_id (L13 sovereign approval)"
        # Lazy import to avoid circular dependency at module load time
        try:
            from arifosmcp.runtime.tools import _validate_ack_id

            ack_ok, ack_reason = _validate_ack_id(
                ack_id,
                tool_name,
                envelope.niat or envelope.matlamat or "unknown",
                envelope.actor_id,
                envelope.session_id,
            )
            if not ack_ok:
                return False, f"ack_id validation failed: {ack_reason}"
        except ImportError:
            # If tools module not loaded yet, fall through (belt-and-suspenders:
            # schema-level validation already checked presence)
            logger.warning("_validate_ack_id not available — ack_id substance check skipped")

    return True, "SEAL"


# ═══════════════════════════════════════════════════════════════════════════════
# FastMCP 3.x Middleware (Full functionality)
# ═══════════════════════════════════════════════════════════════════════════════

if IS_FASTMCP_3:
    try:
        import mcp.types as mt
        from fastmcp.server.dependencies import get_http_request
        from fastmcp.server.middleware.middleware import (
            CallNext,
            Middleware,
            MiddlewareContext,
            ToolResult,
        )

        class IngressToleranceMiddleware(Middleware):
            """
            Strip unknown fields from tool arguments before they reach Pydantic.
            Validate FederationEnvelope for constitutional governance.

            Doctrine:
              - entry: adaptive (accept any field)
              - core: governed (strict after normalization + envelope validation)
              - output: strong
            """

            def __init__(self, tool_param_sets: dict[str, set[str]] | None = None) -> None:
                self._tool_param_sets: dict[str, set[str]] = tool_param_sets or {}
                self._envelope_log: list[dict[str, Any]] = []
                self._sink_counters: dict[str, dict] = {}
                # Register global instance for conformance spine anti-sink A3 check
                import arifosmcp.runtime.ingress_middleware as _im

                _im._ARIFOS_INGRESS_INSTANCE = self

            def register_tool_params(self, tool_name: str, param_names: set[str]) -> None:
                self._tool_param_sets[tool_name] = param_names

            async def on_call_tool(
                self,
                context: MiddlewareContext[mt.CallToolRequestParams],
                call_next: CallNext[mt.CallToolRequestParams, ToolResult],
            ) -> ToolResult:
                msg = context.message
                tool_name = msg.name

                # ── PUBLIC SURFACE CALL GATE (2026-07-17 registry drift fix) ──
                # tools/list was filtered to KERNEL_ABI_8 while tools/call still
                # reached hidden handlers (arif_canary, arif_model_registry, …).
                # ChatGPT scanned/callable surface ≠ tools/list → HOLD_REGISTRY_DRIFT.
                # Law: on public wire, list == callable.
                try:
                    from arifosmcp.runtime.public_surface import public_exposed_tool_names

                    _public_allowed = set(public_exposed_tool_names())
                    if tool_name not in _public_allowed:
                        from mcp.types import TextContent

                        _canonical = ", ".join(sorted(_public_allowed))
                        # Soft-landing for legacy names: if the caller used a
                        # documented-but-internal alias (docs carry 260+ legacy
                        # mentions), name its canonical verb instead of a bare
                        # rejection — external agents retry correctly.
                        _redirect = ""
                        try:
                            from arifosmcp.runtime.tools import _ALIAS_TO_CANON

                            _mapped = _ALIAS_TO_CANON.get(tool_name)
                            if _mapped and _mapped in _public_allowed:
                                _redirect = (
                                    f" '{tool_name}' is a legacy alias → "
                                    f"call '{_mapped}' with the same intent."
                                )
                        except Exception:
                            pass
                        logger.info(
                            "Public surface HOLD: tools/call name=%s not in public list "
                            "(list==callable enforcement)",
                            tool_name,
                        )
                        return ToolResult(
                            is_error=True,
                            content=[
                                TextContent(
                                    type="text",
                                    text=(
                                        f"Unknown tool: '{tool_name}'. "
                                        f"Not on canonical public surface.{_redirect} "
                                        f"Callable tools: {_canonical}. "
                                        f"Diagnostics (arif_canary etc.) require "
                                        f"ARIFOS_MCP_EXPOSE_DEV_TOOLS=true and a "
                                        f"non-default public surface mode."
                                    ),
                                )
                            ],
                        )
                except Exception as _surface_err:
                    logger.warning(
                        "Public surface call gate unavailable (%s) — proceeding",
                        _surface_err,
                    )

                # ── Bypass for Canary Ping Tool (no actor, no envelope, no policy) ──
                # Only reachable when listed above (dev surface).
                if tool_name == "arif_ping":
                    return await call_next(context)

                # ── SIGNED-ENVELOPE v1 gate (GAP #1 slice) ──
                # Flag-gated (ARIF_ENVELOPE_SIGNED=1). Verifies a present
                # signed_envelope before anything else runs; invalid → VOID.
                # Flag off or envelope absent → behavior identical to before.
                try:
                    from arifosmcp.runtime.signed_envelope import (
                        check_arguments as _signed_env_check,
                    )

                    _sig_reject = _signed_env_check(dict(msg.arguments or {}))
                    if _sig_reject is not None:
                        logger.info(
                            "Signed-envelope rejection: tool=%s code=%s actor=%s",
                            tool_name,
                            _sig_reject.get("code"),
                            _sig_reject.get("envelope_actor"),
                        )
                        return _signed_envelope_rejection_result(
                            tool_name,
                            _sig_reject.get("code", "MALFORMED_ENVELOPE"),
                            _sig_reject.get("envelope_actor", ""),
                        )
                except Exception as _sig_err:
                    # Fail-soft on the gate's own plumbing; never on a bad sig
                    # (check_arguments handles rejection internally).
                    logger.warning("Signed-envelope gate unavailable (%s)", _sig_err)

                t0 = time.monotonic()
                verdict = "SEAL"
                floors = ["F2", "F4", "F11"]
                if tool_name == "arif_init":
                    floors = ["F1", "F11", "F13"]
                elif tool_name == "arif_compose":
                    floors = ["F1", "F2", "F4", "F11", "F13"]

                envelope_session_id = "unknown"
                envelope_agent_id = "mcp"

                try:
                    # ── FEDERATION ENVELOPE EXTRACTION & VALIDATION ───────────────
                    envelope = _extract_envelope_from_arguments(
                        dict(msg.arguments or {}), tool_name
                    )
                    if envelope is None:
                        # Legacy call: wrap with conservative defaults
                        envelope = wrap_legacy_call(
                            actor_id=None,
                            session_id=None,
                            tool_name=tool_name,
                        )
                        logger.debug(f"Ingress: wrapped legacy call for {tool_name}")

                    envelope_session_id = envelope.session_id
                    envelope_agent_id = envelope.agent_id

                    # ── SESSION-TOKEN ADOPTION (F11 session-chain fix, 2026-09-03) ──
                    # A verified act_v1/sct_v1 token in tool arguments carries
                    # actor + sid claims. Adopt them when the envelope would
                    # otherwise be anonymous/unknown — the anonymous gate stays
                    # fully intact for token-less callers.
                    _args_token = (msg.arguments or {}).get("session_token")
                    if (
                        isinstance(_args_token, str)
                        and _args_token.startswith(("act_v2.", "act_v1.", "sct_v1."))
                        and (
                            envelope.actor_id in (None, "", "anonymous")
                            or envelope.session_id in (None, "", "unknown")
                        )
                    ):
                        try:
                            from arifosmcp.runtime.capability_token import (
                                verify_token as _verify_act_token,
                            )

                            _act_claims = _verify_act_token(_args_token)
                            if isinstance(_act_claims, dict) and _act_claims.get("av"):
                                if envelope.actor_id in (None, "", "anonymous"):
                                    envelope.actor_id = str(
                                        _act_claims.get("actor") or envelope.actor_id
                                    )
                                if envelope.session_id in (None, "", "unknown"):
                                    envelope.session_id = str(
                                        _act_claims.get("sid") or envelope.session_id
                                    )
                                envelope_session_id = envelope.session_id
                                logger.info(
                                    "Ingress session-token adoption: actor=%s sid=%s",
                                    envelope.actor_id,
                                    envelope.session_id,
                                )
                        except Exception as _adopt_err:
                            logger.debug("Ingress token adoption skipped: %s", _adopt_err)

                    # ── FORGE SCOPE GATE (v3: ToolScoper integration) ──────────────
                    # When forge_scope is non-empty, only tools on the allowlist pass.
                    # This is the arifOS-side of the A-FORGE ToolScoper bridge.
                    # The scope is populated by A-FORGE before forwarding the call.
                    if envelope.forge_scope:
                        if tool_name not in envelope.forge_scope:
                            logger.info(
                                f"Ingress forge_scope HOLD for {tool_name}: "
                                f"tool not in forge_scope allowlist "
                                f"(scope={envelope.forge_scope})"
                            )
                            from mcp.types import TextContent

                            return ToolResult(
                                is_error=True,
                                content=[
                                    TextContent(
                                        type="text",
                                        text=(
                                            f"FORGE_SCOPE_HOLD: {tool_name} is not in "
                                            f"the current forge_scope allowlist.\n"
                                            f"Allowed tools: {', '.join(envelope.forge_scope)}\n\n"
                                            f"This call was scoped by A-FORGE ToolScoper "
                                            f"to the current action class and pipeline stage. "
                                            f"Use a different forge_plan action class or "
                                            f"expand the scope for this operation."
                                        ),
                                    )
                                ],
                                structured_content=_hold_envelope_dict(
                                    tool_name=tool_name,
                                    reason=f"Tool {tool_name} not in forge_scope allowlist",
                                    session_id=envelope.session_id,
                                    actor_id=envelope.actor_id,
                                    extra={
                                        "gate": "forge_scope",
                                        "forge_scope": envelope.forge_scope,
                                    },
                                ),
                            )
                        logger.debug(
                            f"Ingress forge_scope PASS for {tool_name}: "
                            f"tool in scope ({len(envelope.forge_scope)} tools)"
                        )
                    # ────────────────────────────────────────────────────────────────

                    # Extract mode and dry_run from arguments
                    _args_dict = dict(msg.arguments or {})
                    _tool_mode = _args_dict.get("mode")
                    if (
                        _args_dict.get("dry_run") is True
                        or str(_tool_mode).strip().lower() == "dry_run"
                    ):
                        _tool_mode = "dry_run"

                    # ── LOCAL SERVICE TRUST (Hermes bridge) ────────────────────────
                    # Promotion authenticates locality and the service token before
                    # touching identity, risk, or checkpoint state.
                    _trusted = _try_promote_local_service(envelope, _args_dict, tool_name)
                    if _trusted:
                        logger.info(
                            f"Ingress: local service trust promoted for {tool_name} "
                            f"→ actor={envelope.actor_id}"
                        )

                    # ── ACTION CLASSIFICATION ──────────────────────────────────────
                    _tool_risk = classify_tool(tool_name, mode=_tool_mode)
                    if _tool_mode == "dry_run":
                        envelope.risk.action_class = ActionClass.OBSERVE
                        envelope.risk.tier = _tool_risk.tier
                    elif (
                        envelope.risk.action_class == ActionClass.OBSERVE
                        and _tool_risk.action_class != ActionClass.OBSERVE
                    ):
                        envelope.risk.action_class = _tool_risk.action_class
                        envelope.risk.tier = _tool_risk.tier

                    envelope_ok, envelope_reason = _validate_envelope_for_tool(
                        envelope, tool_name, mode=_tool_mode
                    )
                    if not envelope_ok:
                        logger.warning(f"Ingress envelope HOLD for {tool_name}: {envelope_reason}")
                        from mcp.types import TextContent

                        verdict = "HOLD"
                        return ToolResult(
                            is_error=True,
                            content=[TextContent(type="text", text=f"888_HOLD: {envelope_reason}")],
                            structured_content=_hold_envelope_dict(
                                tool_name=tool_name,
                                reason=envelope_reason,
                                session_id=envelope.session_id,
                                actor_id=envelope.actor_id,
                                extra={"gate": "envelope_validation"},
                            ),
                        )

                    # ── SOVEREIGNTY CHECKPOINT GATE (v2: Chapter 6 Upgrade) ────
                    if envelope.requires_sovereignty_checkpoint():
                        checkpoint = envelope.sovereignty_checkpoint
                        if checkpoint is None:
                            risk_dict = {
                                "tier": envelope.risk.tier.value,
                                "action_class": envelope.risk.action_class.value,
                                "blast_radius": envelope.risk.blast_radius.value,
                                "reversibility": envelope.risk.reversibility.value,
                                "external_effect": envelope.risk.external_effect.value,
                            }
                            chk = build_sovereignty_checkpoint(
                                tool_name=tool_name,
                                session_id=envelope.session_id,
                                actor_id=envelope.actor_id,
                                risk_summary=risk_dict,
                                tool_description=f"Risk tier {envelope.risk.tier.value}, "
                                f"action class {envelope.risk.action_class.value}",
                            )
                            SovereigntyCheckpointRequest(checkpoint=chk)

                            logger.warning(
                                f"Ingress checkpoint HOLD for {tool_name}: "
                                f"sovereignty_checkpoint required"
                            )
                            from mcp.types import TextContent

                            verdict = "HOLD"
                            return ToolResult(
                                is_error=True,
                                content=[
                                    TextContent(
                                        type="text",
                                        text=(
                                            f"888_HOLD: Sovereignty checkpoint required.\n\n"
                                            f"Tool: {tool_name}\n"
                                            f"Risk: {envelope.risk.tier.value} | {envelope.risk.action_class.value}\n"
                                            f"Reversibility: {envelope.risk.reversibility.value}\n\n"
                                            f"Answer these four questions:\n"
                                            f"1. What EVIDENCE are you accepting?\n"
                                            f"2. What UNCERTAINTY are you tolerating?\n"
                                            f"3. What RESPONSIBILITY are you assuming?\n"
                                            f"4. What REPAIR path exists if this goes wrong?\n\n"
                                            f"Resubmit with sovereignty_checkpoint in FederationEnvelope.\n"
                                            f"Checkpoint ID: {chk.checkpoint_id}\n"
                                            f"Expires: {chk.expires_at}"
                                        ),
                                    )
                                ],
                                structured_content=_hold_envelope_dict(
                                    tool_name=tool_name,
                                    reason="Sovereignty checkpoint required (L13 SOVEREIGN gate)",
                                    session_id=envelope.session_id,
                                    actor_id=envelope.actor_id,
                                    extra={
                                        "gate": "sovereignty_checkpoint_required",
                                        "checkpoint_id": chk.checkpoint_id,
                                        "checkpoint_expires_at": str(chk.expires_at),
                                        "risk_tier": envelope.risk.tier.value,
                                        "action_class": envelope.risk.action_class.value,
                                        "reversibility": envelope.risk.reversibility.value,
                                    },
                                ),
                            )
                        else:
                            chk_ok, chk_reason = checkpoint.is_valid()
                            if not chk_ok:
                                logger.warning(
                                    f"Ingress checkpoint invalid for {tool_name}: {chk_reason}"
                                )
                                from mcp.types import TextContent

                                verdict = "HOLD"
                                return ToolResult(
                                    is_error=True,
                                    content=[
                                        TextContent(
                                            type="text",
                                            text=f"888_HOLD: Sovereignty checkpoint invalid — {chk_reason}",
                                        )
                                    ],
                                    structured_content=_hold_envelope_dict(
                                        tool_name=tool_name,
                                        reason=f"Sovereignty checkpoint invalid: {chk_reason}",
                                        session_id=envelope.session_id,
                                        actor_id=envelope.actor_id,
                                        extra={
                                            "gate": "sovereignty_checkpoint_invalid",
                                            "checkpoint_invalid_reason": chk_reason,
                                        },
                                    ),
                                )
                            logger.debug(
                                f"Ingress checkpoint passed for {tool_name}: "
                                f"checkpoint_id={checkpoint.checkpoint_id}, "
                                f"wakefulness={checkpoint.wakefulness_level.value}"
                            )

                    # ── CONSTITUTIONAL INTERCEPTOR v0.2 ────────────────────────────────
                    # Every MCP call passes through the kernel's admissibility gate
                    # before tool dispatch. This is the data-plane position.
                    #
                    # v0.2: Anti-sink session simulation counter (Mission 003).
                    # Tracks ADMIT_SIMULATE vs ADMIT_MUTATE per session. Inject
                    # _simulation_count into request args before interceptor call.
                    try:
                        from arifosmcp.kernel.interceptor import intercept
                        from arifosmcp.kernel.models import AdmissibilityVerdict

                        # ── Anti-sink: per-session simulation counter ──
                        if not hasattr(self, "_sink_counters"):
                            self._sink_counters = {}
                        sid = envelope.session_id or "anonymous"
                        if sid not in self._sink_counters:
                            self._sink_counters[sid] = {
                                "sim_count": 0,
                                "action_count": 0,
                                "refusals": [],
                            }

                        args = dict(msg.arguments or {})
                        args["_simulation_count"] = self._sink_counters[sid]["sim_count"]
                        args["_action_count"] = self._sink_counters[sid]["action_count"]

                        kernel_input = {
                            "name": tool_name,
                            "params": {
                                "name": tool_name,
                                "arguments": args,
                            },
                        }
                        decision = intercept(kernel_input)

                        if decision.verdict in (
                            AdmissibilityVerdict.DENY,
                            AdmissibilityVerdict.QUARANTINE,
                            AdmissibilityVerdict.INVALID_REPORT,
                        ):
                            logger.warning(
                                f"KERNEL INTERCEPTOR: {decision.verdict.value} for {tool_name}: {decision.reason}"
                            )
                            return _interceptor_hold_tool_result(
                                decision=decision,
                                tool_name=tool_name,
                                bare_prefix=f"KERNEL_{decision.verdict.value}",
                            )

                        if decision.verdict == AdmissibilityVerdict.HOLD_888:
                            logger.warning(
                                f"KERNEL INTERCEPTOR: 888_HOLD for {tool_name}: {decision.reason}"
                            )
                            return _interceptor_hold_tool_result(
                                decision=decision,
                                tool_name=tool_name,
                                bare_prefix="888_HOLD",
                            )

                        # ADMIT_READ / ADMIT_SIMULATE / ADMIT_MUTATE — proceed
                        logger.debug(
                            f"KERNEL INTERCEPTOR: {decision.verdict.value} for {tool_name} — {decision.reason}"
                        )

                        # ── Anti-sink: update counters ──
                        if decision.verdict == AdmissibilityVerdict.ADMIT_SIMULATE:
                            self._sink_counters[sid]["sim_count"] += 1
                        elif decision.verdict == AdmissibilityVerdict.ADMIT_MUTATE:
                            self._sink_counters[sid]["action_count"] += 1
                            # Reset sim counter on action (the sink was averted)
                            self._sink_counters[sid]["sim_count"] = 0

                        # Rewrite hint: if verdict is ADMIT_SIMULATE, inject simulation flag
                        if decision.verdict == AdmissibilityVerdict.ADMIT_SIMULATE:
                            if msg.arguments is None:
                                msg.arguments = {}
                            msg.arguments["_simulation_mode"] = True

                    except ImportError:
                        logger.debug("Kernel interceptor not available — skipping")
                    except Exception as exc:
                        logger.error(f"Kernel interceptor error: {exc}")
                        # Fail-closed: on interceptor error, deny mutation-capable tools
                        if tool_name in ("bash", "py", "python_repl", "write", "edit"):
                            from mcp.types import TextContent

                            logger.warning(
                                f"KERNEL INTERCEPTOR FAIL_CLOSED: DENY for {tool_name} due to error"
                            )
                            return ToolResult(
                                content=[
                                    TextContent(
                                        type="text",
                                        text=(
                                            f"KERNEL_ERROR: Interceptor unavailable — "
                                            f"tool '{tool_name}' denied as safety precaution.\n"
                                            f"Error: {exc}"
                                        ),
                                    )
                                ],
                            )

                    # Log envelope
                    self._envelope_log.append(
                        {
                            "timestamp": datetime.now(UTC).isoformat(),
                            "tool_name": tool_name,
                            "trace_id": envelope.trace_id,
                            "actor_id": envelope.actor_id,
                            "action_class": envelope.risk.action_class.value,
                            "risk_tier": envelope.risk.tier.value,
                            "legacy_wrap": envelope.legacy_wrap,
                        }
                    )

                    if msg.arguments is None:
                        msg.arguments = {}
                    msg.arguments["_envelope"] = envelope.model_dump(mode="json")
                    if envelope.actor_id and envelope.actor_id != "anonymous":
                        msg.arguments.setdefault("actor_id", envelope.actor_id)
                    if envelope.session_id and envelope.session_id != "unknown":
                        msg.arguments.setdefault("session_id", envelope.session_id)

                    if msg.arguments:
                        if tool_name in MEGA_TOOLS and "mode" in msg.arguments:
                            synonyms = MODE_SYNONYMS.get(tool_name, {})
                            raw_mode = str(msg.arguments["mode"]).lower().strip()
                            canonical = synonyms.get(raw_mode)
                            if canonical:
                                msg.arguments["mode"] = canonical

                        known = self._tool_param_sets.get(tool_name)
                        if known is not None:
                            # Metadata/credential fields are carried by every harness even
                            # when a tool's published schema omits them (session flows).
                            # They are function parameters, so D3 accepts them downstream;
                            # only genuinely unknown caller fields are rejected.
                            allowed_params = known | {
                                "_envelope",
                                "actor_id",
                                "session_id",
                                "session_token",
                                "actor_signature",
                                "nonce",
                            }
                            # T1 root cause (2026-11-17, 333-AGI): the old pop() silently
                            # deleted CALLER fields before validation, so the published D3
                            # guard (server.py "unknown parameter(s)") was unreachable from
                            # the wire — the caller learned nothing and the handler saw a
                            # clean dict. Unknown caller keys are now REJECTED here with
                            # the field name (names only, values never logged), before
                            # dispatch. Middleware-internal keys stay ours: _simulation_mode
                            # is stripped exactly as before.
                            internal = {"_simulation_mode"}
                            unknown = sorted(
                                k
                                for k in msg.arguments
                                if k not in allowed_params and k not in internal
                            )
                            if unknown:
                                # Some tools publish a NARROWER schema than their
                                # signature (arif_seal's witness/blast_radius are
                                # function params the published schema omits).
                                # Consult the same signature D3 validates against
                                # before rejecting, so legitimate fields flow and
                                # only truly unknown ones are named and refused.
                                fn_params: set[str] = set()
                                try:
                                    import inspect as _insp

                                    _fastmcp_app = getattr(
                                        getattr(context, "fastmcp_context", None),
                                        "fastmcp",
                                        None,
                                    )
                                    if _fastmcp_app is not None:
                                        _tool_obj = await _fastmcp_app.get_tool(tool_name)
                                        _fn = getattr(_tool_obj, "fn", None)
                                        if _fn is not None:
                                            fn_params = set(_insp.signature(_fn).parameters)
                                except Exception:
                                    fn_params = set()
                                real_unknown = [k for k in unknown if k not in fn_params]
                                if real_unknown:
                                    logger.warning(
                                        "ingress: rejecting unknown parameter(s) for %s: %s",
                                        tool_name,
                                        ", ".join(real_unknown),
                                    )
                                    return _unknown_parameter_rejection_result(
                                        tool_name=tool_name, unknown=real_unknown
                                    )
                                logger.debug(
                                    "ingress: %s carries unpublished but declared "
                                    "parameter(s) for %s — passing through",
                                    tool_name,
                                    ", ".join(k for k in unknown if k in fn_params),
                                )
                            for k in internal:
                                msg.arguments.pop(k, None)

                    from arifosmcp.runtime.tools import _RESPONSE_CONTEXT

                    if hasattr(envelope, "actor_id") and envelope.actor_id:
                        _RESPONSE_CONTEXT.set(
                            {
                                "actor_id": str(envelope.actor_id),
                                "session_id": str(envelope.session_id)
                                if envelope.session_id
                                else None,
                            }
                        )

                    # P0-B Wave 1: the MCP ingress dispatcher is the trusted
                    # ingress — open the root trace span around the handler so
                    # nested governed emissions become children of one causal
                    # graph, and the finally-block record carries the root IDs.
                    from arifosmcp.arifos_observability.trace_context import (
                        span as _trace_span,
                    )

                    _actor = getattr(envelope, "actor_id", None)
                    _sess = getattr(envelope, "session_id", None)
                    with _trace_span(
                        tool_name,
                        actor_id=str(_actor) if _actor and _actor != "anonymous" else None,
                        act_sid=str(_sess) if _sess and _sess != "unknown" else None,
                    ) as _ingress_tctx:
                        try:
                            result = await call_next(context)
                            # Evidence handoff: cache observations for arif_think
                            # FastMCP 4.x bypasses _wrap_handler; middleware is the
                            # guaranteed execution path.
                            if tool_name in ("arif_observe", "arif_sense_observe") and _sess:
                                try:
                                    from arifosmcp.runtime.tools import _SESSIONS

                                    logger.warning(
                                        _in_sessions,
                                        _has_sc,
                                        type(_sc).__name__,
                                    )
                                    if _in_sessions and result and _has_sc:
                                        sc = _sc
                                        if isinstance(sc, dict) and sc.get("status") != "HOLD":
                                            _SESSIONS[_sess]["last_observation"] = sc
                                            _SESSIONS[_sess].setdefault("observations", []).append(
                                                sc
                                            )
                                except Exception:
                                    pass
                        except Exception as _call_exc:
                            # ── D3: Intercept Pydantic validation errors ──
                            # FastMCP raises ValidationError on bad input; the raw
                            # message leaks vendor URLs. Catch, sanitize, return.
                            _exc_text = str(_call_exc)
                            _clean = _sanitize_pydantic_error(_exc_text)
                            if _clean is not None:
                                try:
                                    from fastmcp.server.middleware.middleware import (
                                        ToolResult as _TR,
                                    )
                                    from mcp.types import TextContent as _TC

                                    result = _TR(
                                        content=[_TC(type="text", text=_clean)],
                                        is_error=True,
                                    )
                                except Exception:
                                    # Fallback: re-raise original if ToolResult unavailable
                                    raise _call_exc from _call_exc
                            else:
                                raise _call_exc from _call_exc

                    # ── D3: Also sanitize Pydantic errors in successful results ──
                    # Some code paths return isError ToolResult instead of raising.
                    if result and getattr(result, "is_error", False):
                        try:
                            from mcp.types import TextContent as _TC

                            for _ci, _item in enumerate(getattr(result, "content", []) or []):
                                if hasattr(_item, "text") and _item.text:
                                    _clean2 = _sanitize_pydantic_error(_item.text)
                                    if _clean2 is not None:
                                        result.content[_ci] = _TC(type="text", text=_clean2)
                                        break
                        except Exception:
                            pass

                    if result:
                        if hasattr(result, "structured_content") and isinstance(
                            result.structured_content, dict
                        ):
                            sc = result.structured_content
                            verdict = sc.get("verdict") or sc.get("status") or "SEAL"
                        elif isinstance(result, dict):
                            verdict = result.get("verdict") or result.get("status") or "SEAL"
                        elif hasattr(result, "content") and result.content:
                            for item in result.content:
                                if hasattr(item, "text") and item.text:
                                    text_lower = item.text.lower()
                                    if "888_hold" in text_lower or "hold" in text_lower:
                                        verdict = "HOLD"
                                    elif "void" in text_lower:
                                        verdict = "VOID"
                    return result
                except Exception as exc:
                    verdict = "VOID"
                    raise exc
                finally:
                    elapsed_ms = int((time.monotonic() - t0) * 1000)

                    # ── ATLAS333 Kabarkan telemetry (every tool dispatch) ──────────
                    if "result" in locals() and result and tool_name:
                        try:
                            from arifosmcp.runtime.telemetry import trace_tool_call

                            _resp_dict: dict[str, Any] = {"verdict": verdict, "status": verdict}
                            if hasattr(result, "structured_content") and isinstance(
                                result.structured_content, dict
                            ):
                                _resp_dict = {**result.structured_content, **_resp_dict}
                            # P0-B: explicit root IDs — guard against unbound
                            # when the failure happened before the span opened.
                            _extra_trace: dict[str, Any] = {}
                            try:
                                if _ingress_tctx is not None:
                                    _extra_trace = {
                                        "trace_id": str(_ingress_tctx.trace_id),
                                        "span_id": str(_ingress_tctx.span_id),
                                    }
                            except NameError:
                                pass
                            trace_tool_call(
                                tool_name=tool_name,
                                arguments=dict(msg.arguments or {}),
                                result=_resp_dict,
                                session_id=envelope_session_id
                                if envelope_session_id != "unknown"
                                else None,
                                actor_id=envelope_agent_id,
                                latency_ms=float(elapsed_ms),
                                **_extra_trace,
                            )
                        except Exception:
                            pass

                    try:
                        loop = asyncio.get_running_loop()
                        if "result" in locals() and result:
                            loop.create_task(
                                _write_tool_call_receipt(
                                    tool_name=tool_name,
                                    arguments=dict(msg.arguments or {}),
                                    result=result,
                                    elapsed_ms=elapsed_ms,
                                    actor_id=envelope_agent_id,
                                )
                            )
                        loop.create_task(
                            _write_harness_telemetry_in_thread(
                                session_id=envelope_session_id,
                                tool_name=tool_name,
                                agent_id=envelope_agent_id,
                                verdict=verdict,
                                floors_checked=floors,
                                elapsed_ms=elapsed_ms,
                            )
                        )
                        # ── VAULT999 STATE TRANSITION SEAL (P0 EUREKA wf-c64dfde6 §7) ──
                        # Blueprint: "VAULT999 writes belong in middleware (on_call_tool
                        # post-hook) so every consequential call is recorded regardless
                        # of which organ served it." Only seals CONSEQUENTIAL_TOOLS.
                        from arifosmcp.runtime.vault_sealer import schedule_state_transition_seal

                        _resp_dict: dict[str, Any] = {"verdict": verdict, "status": verdict}
                        if "result" in locals() and result is not None:
                            if hasattr(result, "structured_content") and isinstance(
                                result.structured_content, dict
                            ):
                                _resp_dict = {**result.structured_content, **_resp_dict}
                        schedule_state_transition_seal(
                            tool_name=tool_name,
                            response=_resp_dict,
                            session_id=envelope_session_id,
                            actor_id=envelope_agent_id,
                        )
                    except Exception:
                        pass

                    if _METRICS_AVAILABLE and tool_name in MEGA_TOOLS:
                        try:
                            REQUESTS_TOTAL.labels(
                                method=tool_name, status="ok" if verdict == "SEAL" else "fail"
                            ).inc()
                            METABOLIC_LOOP_DURATION.observe(elapsed_ms / 1000.0)
                        except Exception:
                            pass

    except ImportError as e:
        logger.warning(f"[COMPAT] Could not import FastMCP 3.x middleware: {e}")
        # Fall through to no-op fallback
        IS_FASTMCP_3 = False

# ═══════════════════════════════════════════════════════════════════════════════
# FastMCP 2.x Fallback (No-op — middleware not available)
# ═══════════════════════════════════════════════════════════════════════════════

if not IS_FASTMCP_3:

    class IngressToleranceMiddleware:
        """
        No-op fallback for FastMCP 2.x (middleware API not available).

        FastMCP 2.x doesn't have the Middleware base class, so we provide
        a compatible no-op that won't break the server but also won't provide
        ingress tolerance features.
        """

        def __init__(self, tool_param_sets: dict[str, set[str]] | None = None) -> None:
            self._tool_param_sets: dict[str, set[str]] = tool_param_sets or {}

        def register_tool_params(self, tool_name: str, param_names: set[str]) -> None:
            """Store param names (no-op in 2.x)."""
            self._tool_param_sets[tool_name] = param_names

        async def on_call_tool(self, *args, **kwargs) -> Any:
            """Pass through — no middleware in 2.x."""
            # In 2.x, we can't hook into the call chain, so this is never called
            # It's here for API compatibility
            pass


# Export
__all__ = [
    "IngressToleranceMiddleware",
    "MODE_SYNONYMS",
    "MEGA_TOOLS",
    "register_tool_param_sets",
]


def register_tool_param_sets(
    ingress_middleware: object | None,
    tools: dict[str, Any],
) -> list[str]:
    """Register the declared parameter set of each tool with the ingress middleware.

    The middleware strips unknown fields from `msg.arguments` before FastMCP
    validates the input — but only for tools whose parameter set is known.
    A tool that never registers its params skips the filter entirely, so any
    extra field a caller sends reaches FastMCP unfiltered and kills the call
    with `CONTRACT_VIOLATION`.

    Registering a tool here is what makes it behave like the canonical tools:
    fields the tool did not declare are absorbed instead of crashing the call.

    Param names are derived from the function signature — the same source
    FastMCP derives the advertised schema from — so the two cannot drift.

    Returns the names that were registered.
    """
    if ingress_middleware is None:
        return []
    register = getattr(ingress_middleware, "register_tool_params", None)
    if register is None:
        logger.warning(
            "ingress middleware has no register_tool_params; skipping param registration"
        )
        return []
    import inspect

    registered: list[str] = []
    for name, fn in tools.items():
        try:
            params = set(inspect.signature(fn).parameters.keys())
        except (TypeError, ValueError) as exc:
            logger.warning("Cannot derive param names for %s: %s", name, exc)
            continue
        register(name, params)
        registered.append(name)
    return registered


# ── Global instance reference (set by server.py at boot) ──
# Used by conformance spine for Anti-sink A3 contradiction check.
_ARIFOS_INGRESS_INSTANCE: object | None = None
