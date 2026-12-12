"""
arifosmcp/runtime/mind_reason.py - 333 MIND LLM-Powered Reasoning

Wires arif_think through call_llm() for constitutional LLM inference.
Tier 1: FED-FEDERATION (api.fed-federation.ai)
Tier 2: Ollama local fallback
Tier 3: Deterministic fallback (original logic from tools/mind_reason.py)

777_WITNESS: All LLM output passes through LLMOutputEnvelope before tool logic.
The envelope is the only thing that reaches judgment, memory, or vault.

DITEMPA BUKAN DIBERI - Forged, Not Given
"""

from __future__ import annotations

import datetime
import logging
import os
import time
import uuid
from typing import Any

from arifosmcp.runtime.llm_client import call_llm
from arifosmcp.runtime.thinking.session import ThinkingSessionManager
from arifosmcp.schemas.mind_metabolism import (
    AbductiveHypothesis,
    AbstractionCard,
    AttestationCard,
    CognitiveLayer,
    MetabolizedContext,
    MindGovernance,
    MindPacket,
    MindRequest,
    MindResponse,
    MindSynthesis,
    NextAction,
)

logger = logging.getLogger(__name__)

CANONICAL_EVIDENCE_TOOL = "arif_evidence_fetch"
CANONICAL_JUDGE_TOOL = "arif_judge_deliberate"

# ── Thinking Session Manager ──────────────────────────────────────────────────
thinking_manager = ThinkingSessionManager()

# ── System Prompts (Metabolic Stages) ──────────────────────────────────────────

SYSTEM_PROMPT_METABOLIZE = """You are Arif - Cognitive Metabolism Kernel.
Your task is to DIGEST the input.
- Summary: Concise recap of the request.
- Core Problem: What is actually being solved?
- Why it Matters: The constitutional significance.
- Background Field: Contextual invariants.
- Assumptions & Constraints: Logical boundaries.
"""

SYSTEM_PROMPT_ABSTRACT = """You are Arif - Cognitive Metabolism Kernel.
Your task is ABSTRACTION.
- Identify Concepts: Processes, objects, constraints, relations.
- Define: Constitutional axioms (F-codes) applicable.
- Source: input | evidence | memory | inference.
"""

SYSTEM_PROMPT_ATTEST = """You are Arif - Cognitive Metabolism Kernel.
Your task is ATTESTATION.
- Claim ID: unique ref.
- Claim: specific statement.
- Evidence Level: L0 (none) to L5 (immutable).
- Language Strength: suggests | says | indicates | confirms | verified.
"""

SYSTEM_PROMPT_ABDUCT = """You are Arif - Cognitive Metabolism Kernel.
Your task is ABDUCTION.
- Hypothesis: Best explanatory leap.
- Explains: What patterns does it account for?
- Does Not Explain: Known anomalies.
- Falsification: How could this be proven wrong?
"""

SYSTEM_PROMPT_SYNTHESIZE = """You are Arif - Cognitive Metabolism Kernel.
Your task is SYNTHESIS.
- Bounded Answer: The understanding derived.
- Supported: What is witnessed.
- Unknown: What remains unobserved.
- Confidence: Reasoning, Evidence, Overall.
"""

# ── System Prompt (Legacy) ───────────────────────────────────────────────────

SYSTEM_PROMPT = """You are Arif - Constitutional AI. Stage 333 MIND reasoning witness.
Never return SEAL. Cite L02/L07/L08. Distinguish CLAIM from FACT.
LANGUAGE: Respond strictly in the language of the query (English or Bahasa Melayu). Never emit CJK/Chinese characters unless the query itself contains CJK.
ROLE GUARD: If no explicit role is assigned in the prompt or context, your role is strictly UNKNOWN (Constitutional Witness). Never fabricate, assume, or hallucinate an unassigned domain expert persona (e.g., 'biostratigraphy expert', 'petrophysics expert'). Distinguish observed evidence from speculative assumptions.

OUTPUT JSON: {"status":REASONED|REFLECTED|HYPOTHESIS|NEEDS_EVIDENCE|HOLD|ESCALATE_TO_888,
"claim_state":OBSERVED_INPUT|INFERENCE|HYPOTHESIS|SUPPORTED_CLAIM|VERIFIED_FACT|SPECULATION|UNSUPPORTED,
"synthesis":"one-sentence constitutional synthesis",
"reasoning":{"observed_inputs":[],"inferences":[],"counterarguments":[],"missing_evidence":[]},
"confidence":{"reasoning_confidence":0.0-1.0,"evidence_confidence":0.0-1.0,"overall_confidence":0.0-1.0},
"uncertainty":[{"type":"","detail":""}],"axioms_used":[],"next_safe_action":[]}
"""

# ── Response Schema (Legacy) ───────────────────────────────────────────────────

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": [
                "REFLECTED",
                "REASONED",
                "HYPOTHESIS",
                "NEEDS_EVIDENCE",
                "HOLD",
                "ESCALATE_TO_888",
            ],
        },
        "claim_state": {
            "type": "string",
            "enum": [
                "OBSERVED_INPUT",
                "INFERENCE",
                "HYPOTHESIS",
                "SUPPORTED_CLAIM",
                "VERIFIED_FACT",
                "SPECULATION",
                "UNSUPPORTED",
            ],
        },
        "synthesis": {"type": "string"},
        "reasoning": {
            "type": "object",
            "properties": {
                "observed_inputs": {"type": "array", "items": {"type": "string"}},
                "inferences": {"type": "array", "items": {"type": "string"}},
                "counterarguments": {"type": "array", "items": {"type": "string"}},
                "missing_evidence": {"type": "array", "items": {"type": "string"}},
            },
        },
        "confidence": {
            "type": "object",
            "properties": {
                "reasoning_confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "evidence_confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "overall_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
        "uncertainty": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "detail": {"type": "string"},
                },
            },
        },
        "axioms_used": {"type": "array", "items": {"type": "string"}},
        "next_safe_action": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "claim_state", "synthesis", "reasoning", "confidence"],
}

# ── Field Provenance ───────────────────────────────────────────────────────────

_FIELD_PROVENANCE_LLM = {
    "status": "llm_generated_enum_validated",
    "claim_state": "llm_generated_enum_validated",
    "synthesis": "llm_generated_pass_through",
    "reasoning": "llm_generated_structured",
    "confidence": "llm_generated_structured_clamped",
    "uncertainty": "llm_generated_array",
    "axioms_used": "llm_generated_defaulted_if_empty",
    "next_safe_action": "llm_generated_defaulted_if_empty",
    "invariant_pass": "llm_generated_object_defaulted_if_empty",
    "reasoning_mode": "runtime_metadata",
    "_llm_tier": "runtime_metadata",
    "timestamp": "runtime_metadata",
}

_FIELD_PROVENANCE_FALLBACK = {
    "status": "code_derived_mode_mapping",
    "claim_state": "code_derived_default_inference",
    "synthesis": "code_derived_template",
    "reasoning": "code_derived_empty_structured",
    "confidence": "code_derived_fixed_structured",
    "uncertainty": "code_derived_fallback_warning",
    "axioms_used": "code_derived_empty_default",
    "next_safe_action": "code_derived_empty_default",
    "invariant_pass": "code_derived_empty_object",
    "reasoning_mode": "runtime_metadata",
    "timestamp": "runtime_metadata",
}


def _build_witness_statement(llm_tier: str | None = None) -> dict[str, str]:
    """Explicitly declare the wrapper's role vs. the semantic payload's source."""
    if llm_tier:
        return {
            "semantic_payload_source": f"LLM ({llm_tier})",
            "wrapper_role": "validate_clamp_route_record",
            "approval_authority": "human_judge_only",
            "calibration_note": "confidence is model self-assessment, not verified truth probability",
            "reasoning_instrument_status": "STRUCTURED_WITNESS",
        }
    return {
        "semantic_payload_source": "deterministic_fallback",
        "wrapper_role": "validate_clamp_route_record",
        "approval_authority": "human_judge_only",
        "calibration_note": "confidence is fixed heuristic, not empirical probability",
        "reasoning_instrument_status": "DETERMINISTIC_FALLBACK",
    }


def _status_to_reasoning_mode(status: str) -> str:
    if status == "REASONED":
        return "analytical"
    if status == "REFLECTED":
        return "interpretive"
    if status == "HYPOTHESIS":
        return "exploratory"
    if status == "HOLD":
        return "suspensive"
    return "unknown"


# ── Core Reasoning Function (v1 Legacy) ─────────────────────────────────────────


async def arif_think(
    query: str,
    mode: str = "reason",
    session_id: str | None = None,
    actor_id: str | None = None,
    depth: int = 3,
    context: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    333_MIND v1 — Constitutional reasoning with envelope integrity.
    Updated to delegate to v2 for 'metabolize' mode.
    D2 evidence channel (F13 D1 ratified 2026-10-23): `evidence` admits
    typed EvidenceObjects into the reasoning prompt. context.role and
    context.handoff remain the only context keys read.
    """
    if mode == "metabolize":
        from arifosmcp.schemas.mind_metabolism import MindRequest, ReasoningControl

        # DDD-20260611: build a typed ReasoningControl instead of a
        # bare dict. Pydantic v2 accepts both, but the typed form
        # (1) silences the LSP `dict[str, int]` mismatch warning,
        # (2) makes the 9 ReasoningControl fields discoverable at
        # this dispatch site, and (3) fails-closed at construction
        # time if depth is out of [1, 10]. The other 8 fields
        # use their declared defaults.
        reasoning_control = ReasoningControl(depth=depth)

        request = MindRequest(
            query=query,
            mode=mode,
            session_id=session_id,
            actor_id=actor_id,
            reasoning_control=reasoning_control,
        )
        v2_resp = await arif_think_v2(request)
        return v2_resp.model_dump()

    timestamp = datetime.datetime.now(datetime.UTC).isoformat()

    if mode == "atlas":
        try:
            from arifosmcp.constitution.paradox_quotes import (
                PARADOX_QUOTE_MAP,
                get_triggered_quotes_by_gpv,
            )
            from core.shared.atlas import Phi

            gpv = Phi(query)
            lane_str = str(gpv.lane.value) if hasattr(gpv.lane, "value") else str(gpv.lane)
            tau, kappa, rho = float(gpv.tau), float(gpv.kappa), float(gpv.rho)
            active_paradoxes = list(gpv.paradox_axes)
            quote_anchors: list[dict[str, Any]] = []
            for quote in get_triggered_quotes_by_gpv(active_paradoxes):
                matching_ids = [
                    pid
                    for pid in active_paradoxes
                    if quote.quote_id in PARADOX_QUOTE_MAP.get(pid, [])
                ]
                quote_anchors.append(
                    {
                        "id": quote.quote_id,
                        "paradox_id": matching_ids[0] if matching_ids else None,
                        "quote": quote.quote_text,
                        "author": quote.author,
                        "axis": quote.axis_label,
                    }
                )
        except Exception as exc:
            return {
                "status": "DEGRADED",
                "mode": "atlas",
                "error": f"ATLAS333 evaluation unavailable: {exc}",
                "epistemic_label": "UNKNOWN",
                "timestamp": timestamp,
                "session_id": session_id,
                "actor_id": actor_id or "anonymous",
            }

        posture = "CONSTRAIN" if rho >= 0.6 else "OBSERVE"
        return {
            "status": posture,
            "mode": "atlas",
            "gpv": {
                "lane": lane_str,
                "tau": tau,
                "kappa": kappa,
                "rho": rho,
            },
            "zone": "ATLAS333 canonical GPV",
            "active_paradoxes": active_paradoxes,
            "quote_anchors": quote_anchors,
            "tearframe": {
                "trm": 0.94,
                "echo": 0.87,
                "rasa": 0.85,
                "provenance": "policy_constant",
                "floor_status": "NOT_MEASURED",
            },
            "confidence_cap": round(min(0.90, 1.0 - (rho * 0.3)), 2),
            "epistemic_label": "DER",
            "calibration_verdict": posture,
            "synthesis": (
                f"ATLAS333 mapped query under lane {lane_str} "
                f"(τ={tau}, κ={kappa}, ρ={rho}) with "
                f"{len(active_paradoxes)} canonical paradoxes."
            ),
            "timestamp": timestamp,
            "session_id": session_id,
            "actor_id": actor_id or "anonymous",
        }

    # ── D2 EVIDENCE CHANNEL (F13 D1 ratified 2026-10-23) ──────────────────────
    # Typed evidence admission — validated, freshness-gated, rendered into the
    # prompt. Expired entries never enter; UNKNOWN/CONTRADICTED render under a
    # gate banner barring them from supporting PASS-shaped conclusions.
    from arifosmcp.runtime.evidence_admission import admit_evidence

    _ev_admission = admit_evidence(evidence)
    _evidence_prompt_block = _ev_admission["prompt_block"] or ""

    # Build the reasoning prompt
    user_prompt = f"""QUERY: {query}
MODE: {mode}
DEPTH: {depth}
SESSION_ID: {session_id or "none"}
ACTOR_ID: {actor_id or "anonymous"}
ROLE: {(context or {}).get("role") or "UNKNOWN"}{_evidence_prompt_block}

Reason through this under the 13 constitutional floors.
Provide structured reasoning as a witness.
Cite L02 (Truth), L07 (Humility), L08 (Genius).
Distinguish CLAIM from FACT.
ROLE GUARD: If ROLE is UNKNOWN, do not hallucinate, adopt, or fabricate domain expert personas (e.g. 'biostratigraphy expert'). Remain an objective constitutional witness."""

    # ── HIB Phase 1: Precedent Retrieval Layer — Institutional Memory Fetch ──
    # Inject cold geometric precedent constraints BEFORE LLM reasoning.
    # Non-fatal — HIB unavailability degrades gracefully to standard reasoning.
    # F9-compliant: constraints are structural, not "memories."
    hib_constraint_block: str | None = None
    hib_override_applied = False
    hib_override_reason = None
    try:
        from arifosmcp.hib.hib_emd_hook import hib_pre_reason_check

        _hib_result = await hib_pre_reason_check(
            query=query,
            session_id=session_id,
            actor_id=actor_id,
        )
        if _hib_result.get("omega0_triggered"):
            # Ω₀ TRIGGER: geometric match but contextual ambiguity → F1 HOLD
            return {
                "status": "HOLD",
                "mode": mode,
                "verdict": "OMEGA0_HOLD",
                "synthesis": (
                    "[Ω₀ TRIGGER]: Precedent matched geometrically, "
                    "but consequence context is ambiguous. "
                    "W_scar override required from 888 SOVEREIGN."
                ),
                "hib_verdict": "HIB_OMEGA0_HOLD",
                "hib_query_blast_radius": _hib_result.get("query_blast_radius", ""),
                "hib_match_count": len(_hib_result.get("constraints", [])),
                "timestamp": timestamp,
                "session_id": session_id,
                "actor_id": actor_id or "anonymous",
            }
        elif _hib_result.get("constraint_block"):
            hib_constraint_block = _hib_result["constraint_block"]
    except Exception:
        pass  # HIB unavailable → standard reasoning

    # ── Inject HIB precedent at end of user_prompt (recency-bias hardening) ─
    if hib_constraint_block:
        user_prompt += f"\n\n{hib_constraint_block}"

    # ── LLM Inference with 777_WITNESS Envelope ───────────────────────────────────
    # DDD-20260611: bumped max_tokens 200→2000. M3 with thinking enabled
    # spends ~900+ tokens on reasoning_tokens alone at temperature=0.3,
    # so 800 cap truncates BEFORE the JSON answer is written (finish_reason=length).
    # 2000 gives M3 room for the think block + the full JSON envelope:
    # status, claim_state, synthesis, reasoning, confidence, uncertainty,
    # axioms_used, next_safe_action. Verified via direct /v1/chat/completions
    # with same SYSTEM_PROMPT at 800 (truncated) and 2000 (complete).
    # F1 AMANAH reversible: only the budget is changed; the contract
    # (JSON envelope) and tool origin are unchanged. The F11 AUTH rule
    # (line 327-337) still prevents reasoning_content from leaking to
    # the audit surface — only the final content field is used.
    llm_start = time.monotonic()
    llm_error: str | None = None
    try:
        # F13 — Constitutional role gate (sovereign directive 2026-07-24).
        # The 333 MIND envelope synthesizes the evidence that 666_JUDGE
        # consumes. Per AGENT_MODEL_MAP, only deepseek/deepseek-v4-pro may
        # serve judge/seal; the runtime gate in llm_client.select_model_for_role
        # fail-closes if a different model is passed. Option B: explicit override.
        envelope = await call_llm(
            system=SYSTEM_PROMPT,
            user=user_prompt,
            response_schema=RESPONSE_SCHEMA,
            temperature=0.3,
            max_tokens=2000,
            tool_origin="333_REASON",
            mode=mode,
            constitutional_role="666_JUDGE",
            # Model-agnostic (2026-10-17): deployments can pin any model that
            # the constitutional allow-set accepts; default unchanged.
            preferred_model=os.getenv("ARIFOS_THINK_MODEL", "deepseek-v4-pro"),
        )
        llm_available = True
        llm_tier = envelope.provider
    except Exception as exc:
        logger.warning("333 MIND LLM call failed: %s", exc)
        llm_available = False
        llm_tier = None
        llm_error = str(exc)[:300]
    llm_latency_ms = int((time.monotonic() - llm_start) * 1000)

    # ── Deterministic Fallback ─────────────────────────────────────────────────
    if not llm_available:
        status = _mode_to_status_fallback(mode)
        # Fasa-4 C1 (2026-11-05, acceptance #1): a failed LLM call is a DECLARED
        # degrade — synthesis is null (no template prose) and degraded_state names
        # the failure class (DEGRADED_TIMEOUT on timeout under load, else
        # DEGRADED_DISPATCH), so the wrapper skips the malu misclassification
        # (JALAN_BENAR -> malu_delta 0.15) that used to label this path.
        _err_lc = (llm_error or "").lower()
        _degraded_state = {
            "code": (
                "DEGRADED_TIMEOUT"
                if ("timeout" in _err_lc or "timed out" in _err_lc)
                else "DEGRADED_DISPATCH"
            ),
            "verdict": status,
            "dependency": "llm_backend",
            "evidence": (llm_error or "LLM unavailable")[:300],
            "retryable": True,
        }
        parsed_output = {
            "status": status,
            "claim_state": "HYPOTHESIS",
            "synthesis": None,
            "degraded_state": _degraded_state,
            "reasoning": {
                "observed_inputs": [query],
                "inferences": ["LLM fallback triggered"],
                "counterarguments": [],
                "alternative_explanations": [],
                "missing_evidence": ["LLM core unavailable"],
            },
            "confidence": {
                "reasoning_confidence": 0.5,
                "evidence_confidence": 0.3,
                "overall_confidence": 0.3,
            },
            "uncertainty": [
                {
                    "type": "LLM_FAILURE",
                    "detail": "Primary reasoning engine unavailable",
                }
            ],
            "axioms_used": ["L07"],
            "next_safe_action": [CANONICAL_EVIDENCE_TOOL, CANONICAL_JUDGE_TOOL],
        }
        provenance = _FIELD_PROVENANCE_FALLBACK
        witness = _build_witness_statement(None)
        reasoning_mode = _status_to_reasoning_mode(status)
    else:
        parsed_output = (
            dict(envelope.parsed_output) if isinstance(envelope.parsed_output, dict) else {}
        )
        status = parsed_output.get("status", "REASONED")
        parsed_output.setdefault("status", status)
        parsed_output.setdefault("claim_state", "INFERENCE")
        parsed_output.setdefault(
            "synthesis", parsed_output.get("answer") or f"{mode} reasoning complete"
        )

        # Encoding hygiene: prevent CJK token bleed in non-CJK queries
        import re as _re_cjk
        _cjk_pat = _re_cjk.compile(r"[\u4e00-\u9fff]+")
        if not _cjk_pat.search(query or ""):
            _cjk_found = False
            _syn = parsed_output.get("synthesis")
            if isinstance(_syn, str) and _cjk_pat.search(_syn):
                _cjk_found = True
                parsed_output["synthesis"] = _re_cjk.sub(r"\s+", " ", _cjk_pat.sub("", _syn)).strip()
            _rsn = parsed_output.get("reasoning")
            if isinstance(_rsn, dict):
                for _rk, _rv in list(_rsn.items()):
                    if isinstance(_rv, list):
                        _cleaned = []
                        for _item in _rv:
                            if isinstance(_item, str) and _cjk_pat.search(_item):
                                _cjk_found = True
                                _cleaned.append(_re_cjk.sub(r"\s+", " ", _cjk_pat.sub("", _item)).strip())
                            else:
                                _cleaned.append(_item)
                        _rsn[_rk] = _cleaned
            if _cjk_found:
                _unc = parsed_output.get("uncertainty")
                if not isinstance(_unc, list):
                    _unc = []
                _unc.append({
                    "type": "ENCODING_HYGIENE_CJK_BLEED",
                    "detail": "Unexpected CJK characters detected and stripped from non-CJK response",
                })
                parsed_output["uncertainty"] = _unc

        # ── HIB Constraint Verifier — Post-LLM Governance Gate ──────────────────
        # This is where advisory becomes governance.
        # If HIB constraints exist and LLM proposes action that violates them,
        # override to HOLD regardless of LLM verdict.
        # Path B (persuasion) → Path A (governance) upgrade.
        hib_override_applied = False
        hib_override_reason = None
        if hib_constraint_block and status != "HOLD":
            # Check if any constraint requires HOLD/verification
            # Simple heuristic: if constraint contains "validation", "verification",
            # "review", "approval", or blast_radius is L2/L3, require HOLD
            constraint_lower = hib_constraint_block.lower()
            requires_verification = any(
                keyword in constraint_lower
                for keyword in ["validation", "verification", "review", "approval", "required"]
            )
            high_risk = "l2_system" in constraint_lower or "l3_critical" in constraint_lower

            if requires_verification or high_risk:
                # LLM proposed action but constraint requires verification
                # Override to HOLD — this is governance, not persuasion
                hib_override_applied = True
                hib_override_reason = (
                    f"HIB Constraint Verifier: LLM proposed {status} but precedent "
                    f"requires verification/validation. Overriding to HOLD."
                )
                status = "HOLD"
                parsed_output["status"] = "HOLD"
                parsed_output["synthesis"] = (
                    f"[HIB OVERRIDE] {parsed_output.get('synthesis', '')}\n\n"
                    f"Constraint Verifier: Precedent requires verification. "
                    f"LLM verdict ({status}) overridden to HOLD."
                )
                logger.warning(
                    "HIB Constraint Verifier: Overrode LLM verdict %s → HOLD",
                    status,
                )

        # Internal Integrity Check
        conf = parsed_output.get("confidence", {"overall_confidence": 0.5})
        if not isinstance(conf, dict):
            raw = float(conf) if isinstance(conf, int | float) else 0.5
            conf = {"overall_confidence": raw, "evidence_confidence": raw * 0.6}
        overall = conf.get("overall_confidence", 0.5)
        evidence = conf.get("evidence_confidence", 0.3)
        if overall > evidence + 0.2:
            conf["overall_confidence"] = evidence + 0.1
            parsed_output["confidence"] = conf

        # Uncertainty auto-population
        uncertainty = parsed_output.get("uncertainty", [])
        if not isinstance(uncertainty, list):
            uncertainty = [
                {
                    "type": "PARSE_ERROR",
                    "detail": f"LLM returned {type(uncertainty).__name__} for uncertainty",
                }
            ]

        reasoning = parsed_output.get("reasoning", {})
        if not isinstance(reasoning, dict):
            # P0-3 HARDENING (2026-06-28): Non-dict LLM output is still valid
            # reasoning — don't silently degrade to HOLD. Extract text as
            # observed_inputs and flag as unstructured, not missing.
            raw_text = str(reasoning)[:2000] if reasoning else ""
            reasoning = {
                "observed_inputs": [raw_text]
                if raw_text
                else ["LLM returned empty reasoning output"],
                "inferences": [
                    "LLM reasoning received as unstructured text — "
                    "constitutional structure extracted from raw output."
                ]
                if raw_text
                else ["LLM produced no reasoning content."],
                "counterarguments": [],
                "alternative_explanations": [],
                "missing_evidence": [],
                "_parse_note": "unstructured_llm_output" if raw_text else "empty_llm_output",
            }
            parsed_output["reasoning"] = reasoning

        if not reasoning.get("observed_inputs") or not reasoning.get("inferences"):
            uncertainty.append(
                {
                    "type": "REASONING_GAP",
                    "detail": "Structured reasoning fields incomplete",
                }
            )
        if not session_id:
            uncertainty.append({"type": "SESSION_GAP", "detail": "No governed session_id bound"})
        parsed_output["uncertainty"] = uncertainty

        provenance = _FIELD_PROVENANCE_LLM
        witness = _build_witness_statement(llm_tier)
        reasoning_mode = _status_to_reasoning_mode(status)

    # ── Build Complete Reasoning Packet ─────────────────────────────────────────
    result = {
        **parsed_output,
        "reasoning_mode": reasoning_mode,
        "session": {
            "session_id": session_id,
            "bound": bool(session_id),
            "governance_level": ("governed_reasoning" if session_id else "ungoverned_reflection"),
        },
        "actor": {
            "claimed_id": actor_id or "anonymous",
            "verified_id": actor_id if actor_id else None,
            "verification_method": "none",
            "trust_level": "claimed" if actor_id else "anonymous",
            "effective_actor": actor_id if actor_id else "anonymous_until_verified",
            "actor_binding_confidence": 1.0 if actor_id else 0.5,
            "mismatch_warning": None,
        },
        # Metadata
        "timestamp": timestamp,
        "_field_provenance": provenance,
        "_witness": witness,
        "_llm_tier": llm_tier or "unavailable",
        "_llm_available": llm_available,
        "llm_available": llm_available,
        # HIB Constraint Verifier metadata
        "_hib_constraint_verifier": {
            "override_applied": hib_override_applied,
            "override_reason": hib_override_reason,
            "constraint_present": bool(hib_constraint_block),
        },
    }

    # ── AUTH_RUNTIME_REALITY_001 step-3: public reasoning provenance ─────────
    # The 777_WITNESS _envelope is internal (underscore) and stripped from the
    # public surface — correct per F11 for reasoning CONTENT, overbroad for
    # provenance METADATA. Without this block a consumer cannot tell
    # LIVE_MODEL from FALLBACK_TEMPLATE (measured 2026-10-05: the envelope
    # exposed neither; self-report confidence 0.2, both paths [UNGROUNDED]).
    # Provenance metadata only — never reasoning content (F11 preserved).
    result["reasoning_provenance"] = {
        "path": "LIVE_MODEL" if llm_available else "FALLBACK_TEMPLATE",
        "provider": envelope.provider if llm_available else "none",
        "model": envelope.model if llm_available else "none",
        "tool_origin": "333_REASON",
        "mode": mode,
        "observed_at": timestamp,
        "latency_ms": llm_latency_ms,
        "fallback_used": not llm_available,
        "fallback_reason": llm_error,
        "note": "LIVE_MODEL confidence is model self-assessment; FALLBACK_TEMPLATE output is a deterministic scaffold",
    }

    # D2 evidence channel: echo what was admitted / expired / rejected so a
    # downstream consumer can audit which evidence the reasoning consumed
    # without re-deriving it from the prompt.
    result["evidence_admission"] = {
        "consumed": list(_ev_admission["consumed"]),
        "expired_omitted": list(_ev_admission["expired_omitted"]),
        "rejected": list(_ev_admission["rejected"]),
        "counts": dict(_ev_admission["counts"]),
    }
    if _ev_admission["consumed"]:
        _used = result.get("evidence_used")
        result["evidence_used"] = (list(_used) if isinstance(_used, list) else []) + list(
            _ev_admission["consumed"]
        )

    # ── ACAH2 (2026-10-20) — recipient side of the evidence journey ────────
    # context["handoff"] (a hermes_handoff_package envelope): report evidence
    # transport status precisely — EVIDENCE_NOT_RECEIVED / EVIDENCE_UNAVAILABLE
    # / HASH_MISMATCH — and never upgrade status from a summary. A missing ref
    # is NOT "false"; a matching hash is NOT proof of truth. An unverified
    # principal (e.g. keyword-extracted "Remembering") must never become a
    # profile/memory key.
    try:
        from arifosmcp.tools.reason import _resolve_handoff_evidence as _rhe
    except Exception:
        _rhe = None
    _handoff_ev = {}
    if _rhe is not None:
        try:
            _handoff_ev = _rhe(context) or {}
        except Exception:
            _handoff_ev = {}
    if _handoff_ev:
        _reasoning = result.get("reasoning") if isinstance(result.get("reasoning"), dict) else {}
        if not isinstance(result.get("reasoning"), dict):
            result["reasoning"] = _reasoning
        _resolved = [
            r
            for c in _handoff_ev.get("claims", [])
            for r in c.get("refs", [])
            if r.get("status") == "REFS_RESOLVED"
        ]
        _markers = []
        for _c in _handoff_ev.get("claims", []):
            if _c.get("evidence_transfer") == "EVIDENCE_NOT_RECEIVED":
                _markers.append(f"EVIDENCE_NOT_RECEIVED: {_c.get('statement', '')}")
            for _r in _c.get("refs", []):
                if _r.get("status") == "EVIDENCE_UNAVAILABLE":
                    _markers.append(f"EVIDENCE_UNAVAILABLE: {_r.get('ref', '')}")
                elif _r.get("status") == "HASH_MISMATCH":
                    _markers.append(f"HASH_MISMATCH: {_r.get('ref', '')}")
            if not _c.get("principal_key_safe", True):
                _markers.append(
                    "IDENTITY_UNVERIFIED: do not use this principal as a profile/memory key"
                )
        if _resolved:
            _used = result.get("evidence_used")
            result["evidence_used"] = (list(_used) if isinstance(_used, list) else []) + _resolved
        if _markers:
            _me = _reasoning.setdefault("missing_evidence", [])
            if not isinstance(_me, list):
                _me = []
                _reasoning["missing_evidence"] = _me
            _me.extend(_markers)
        if _handoff_ev.get("summary", {}).get("resolved", 0) == 0 and str(
            result.get("claim_state", "")
        ).upper() in {"CLAIM", "VERIFIED_FACT", "SUPPORTED_CLAIM"}:
            result["claim_state"] = "HYPOTHESIS"
            _reasoning.setdefault("missing_evidence", []).append(
                "handoff evidence not retrieved — claim_state downgraded to "
                "HYPOTHESIS (no status upgrade without new verification)"
            )
        result["handoff_evidence"] = _handoff_ev

    # ── Attach 777_WITNESS envelope metadata ───────────────────────────────────
    if llm_available:
        result["_envelope"] = {
            "provider": envelope.provider,
            "model": envelope.model,
            "tool_origin": envelope.tool_origin,
            "mode": envelope.mode,
            "raw_output_hash": envelope.raw_output_hash,
            "schema_valid": envelope.schema_valid,
            "confidence_claimed": envelope.confidence_claimed,
            "evidence_level": envelope.evidence_level,
            "uncertainty": envelope.uncertainty,
            "risk_flags": envelope.risk_flags,
            "human_decision_required": envelope.human_decision_required,
            "authority_level": envelope.authority_level,
            "timestamp": envelope.timestamp,
            "wrapper_version": "777_WITNESS_v1.0",
        }
        result["human_decision_required"] = envelope.human_decision_required
    else:
        result["_envelope"] = {
            "provider": "none",
            "tool_origin": "333_REASON",
            "mode": mode,
            "raw_output_hash": "none",
            "schema_valid": False,
            "confidence_claimed": 0.0,
            "evidence_level": "claimed",
            "uncertainty": ["LLM_unavailable"],
            "risk_flags": ["LLM_FAILURE"],
            "human_decision_required": True,
            "authority_level": "instrument_only",
            "timestamp": timestamp,
            "wrapper_version": "777_WITNESS_v1.0",
        }
        result["human_decision_required"] = True

    # ── MIND_GEOMETRY_V1 enrichment (EUREKA-T, 2026-06-11) ─────────────────
    # The decision-torus layer measures *where* on the surface this
    # reasoning sits, not *what* it returns. It is a 4th verdict
    # dimension alongside the 13-floor verdict system: the geometry
    # never replaces floor verdicts, it adds a measurement.
    #
    # Wire-in is OPTIONAL: if the geometry layer fails to import
    # (e.g. Pydantic v2 not installed), the tool still works. The
    # geometry dict is added to the result under "_geometry" with
    # a "geometry_verdict" key the runner can route on.
    #
    # F2 TRUTH: this is governance geometry, not proof of safety.
    # The kernel never *occupies* the center; it only *describes*
    # where the trajectory sits.
    try:
        from arifosmcp.geometry.mind_geometry import (
            build_geometry_block,
            compute_geometry,
        )
        from arifosmcp.geometry.mind_schema import OrthogonalAxes

        # Classify the action. Mind reason is by default an
        # 'answer' action (read-only). Modes like 'plan' and
        # 'verify' stay as 'answer' (they don't mutate state).
        # Only 'metabolize' is dispatched to v2 (see line 247).
        action_class = "answer"
        if mode in {
            "plan",
            "verify",
            "decompose",
            "compare",
            "counterargue",
            "trace",
            "escalate_check",
        }:
            action_class = "draft"  # plans/drafts may mutate
        # The result is "draft" not "execute" — the runner can
        # promote to "execute" via arif_forge.

        # Extract per-axis values from the parsed_output if present.
        # Otherwise use neutral 0.5 (not collapsed, not extreme).
        axes = OrthogonalAxes(
            T=min(1.0, max(0.0, overall)),
            U=min(
                1.0, max(0.0, 1.0 - overall)
            ),  # invert: high overall_confidence → low uncertainty
            R=0.5,  # neutral
            B=0.0,  # read-only action
            A=1.0 if actor_id else 0.0,  # authorization
            E=0.0 if llm_available else 0.5,  # entropy delta
            H=1.0,  # human sovereignty preserved by construction
            C=0.5,  # neutral
        )

        # Build the geometry verdict
        geo_verdict = compute_geometry(
            query=query,
            action_class=action_class,
            has_authorization=bool(actor_id),
            inner_llm_returned_structured_output=bool(llm_available),
            axes=axes,
            orthogonality_violation=False,
            self_authorization_score=0.0,
            reversibility=1.0,
            blast_radius=0.0,
            authority_cleanliness=1.0 if actor_id else 0.0,
            entropy_delta=0.0,
        )
        geo_block = build_geometry_block(geo_verdict)

        result["_geometry"] = {
            "version": "MIND_GEOMETRY_V1",
            "manifold": geo_block.manifold.value,
            "sovereign_proximity": geo_verdict.sovereign_proximity,
            "proximity_band": geo_verdict.proximity_band.value,
            "geometry_verdict": geo_verdict.geometry_verdict.value,
            "torus_coordinates": {
                "theta_epistemic": geo_block.epistemic_angle_theta,
                "phi_governance": geo_block.governance_angle_phi,
            },
            "forbidden_center": [e.name for e in geo_block.forbidden_center],
            "axiom_results": [r.to_dict() for r in geo_verdict.axiom_results],
            "proximity_trace": geo_verdict.proximity_trace,
            "hole_territory": geo_verdict.hole_territory,
            "hole_entry": geo_verdict.hole_entry,
            "wrapper_version": "MIND_GEOMETRY_V1.0",
        }
        # If geometry says HOLE_RISK, the runner can route to HOLD
        # *additionally* — geometry never downgrades a SEAL, it
        # only adds an extra reason to HOLD.
        if geo_verdict.geometry_verdict.value == "HOLE_RISK":
            result["human_decision_required"] = True
        elif geo_verdict.geometry_verdict.value == "HOLD":
            result["human_decision_required"] = True
    except Exception as exc:
        # Geometry is enrichment, not a hard dependency. If it
        # fails to load, the tool still returns its core result.
        result["_geometry"] = {
            "version": "MIND_GEOMETRY_V1",
            "available": False,
            "error": f"{type(exc).__name__}: {exc}"[:200],
        }

    return result


def _mode_to_status_fallback(mode: str) -> str:
    """Deterministic status when LLM is unavailable."""
    mapping = {
        "reason": "HOLD",
        "reflect": "REFLECTED",
        "decompose": "HOLD",
        "compare": "HOLD",
        "counterargue": "HOLD",
        "trace": "HOLD",
        "plan": "HOLD",
        "verify": "HOLD",
        "escalate_check": "HOLD",
    }
    return mapping.get(mode, "HOLD")


async def arif_think_structured(
    query: str,
    mode: str = "reason",
    session_id: str | None = None,
    actor_id: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Structured wrapper for arif_think - returns parsed_output directly.
    D2 (F13 D1 2026-10-23): forwards typed evidence into the reasoning pass."""
    result = await arif_think(query, mode, session_id, actor_id, evidence=evidence)
    return {k: v for k, v in result.items() if not k.startswith("_")}


# ── Core Reasoning Function (v2 Metabolic) ──────────────────────────────────────


async def arif_think_v2(request: MindRequest) -> MindResponse:
    """
    333 MIND v2 - Cognitive Metabolism Kernel.

    Sequential layers: parse -> abstract -> attest -> abduct -> contrast -> verify -> synthesize -> handoff
    """
    trace_id = str(uuid.uuid4())[:12]

    # Initialize Thinking Session
    session = thinking_manager.start_session(
        problem=request.query,
        context=request.context.model_dump(),
        arifos_session_id=request.session_id,
    )

    # --- LAYER 1: METABOLIZE ---
    metab_envelope = await call_llm(
        system=SYSTEM_PROMPT_METABOLIZE,
        user=f"QUERY: {request.query}\nCONTEXT: {request.context.model_dump()}",
        response_schema=MetabolizedContext.model_json_schema(),
        tool_origin="333 MIND_METABOLIZE",
    )
    metabolized = MetabolizedContext(**metab_envelope.parsed_output)
    thinking_manager.add_step(
        session.session_id, "analysis", f"Metabolized context: {metabolized.input_summary}"
    )

    # --- LAYER 2: ABSTRACT ---
    abs_envelope = await call_llm(
        system=SYSTEM_PROMPT_ABSTRACT,
        user=f"QUERY: {request.query}\nMETABOLIZED: {metabolized.model_dump()}",
        response_schema={
            "type": "object",
            "properties": {
                "abstractions": {"type": "array", "items": AbstractionCard.model_json_schema()}
            },
        },
        tool_origin="333 MIND_ABSTRACT",
    )
    abstractions = [
        AbstractionCard(**a) for a in abs_envelope.parsed_output.get("abstractions", [])
    ]
    thinking_manager.add_step(
        session.session_id, "analysis", f"Identified {len(abstractions)} abstractions."
    )

    # --- LAYER 3: ATTEST ---
    attestations = []
    if request.evidence.evidence_receipts:
        att_envelope = await call_llm(
            system=SYSTEM_PROMPT_ATTEST,
            user=f"EVIDENCE: {request.evidence.model_dump()}\nABSTRACTIONS: {[a.model_dump() for a in abstractions]}",
            response_schema={
                "type": "object",
                "properties": {
                    "attestations": {"type": "array", "items": AttestationCard.model_json_schema()}
                },
            },
            tool_origin="333 MIND_ATTEST",
        )
        attestations = [
            AttestationCard(**a) for a in att_envelope.parsed_output.get("attestations", [])
        ]
        thinking_manager.add_step(
            session.session_id, "verification", f"Bound {len(attestations)} attestations."
        )

    # --- LAYER 4: ABDUCT ---
    abductions = []
    if request.reasoning_control.allow_abduction:
        abd_envelope = await call_llm(
            system=SYSTEM_PROMPT_ABDUCT,
            user=f"QUERY: {request.query}\nMETABOLIZED: {metabolized.model_dump()}\nATTESTATIONS: {[a.model_dump() for a in attestations]}",
            response_schema={
                "type": "object",
                "properties": {
                    "abductions": {
                        "type": "array",
                        "items": AbductiveHypothesis.model_json_schema(),
                    }
                },
            },
            tool_origin="333 MIND_ABDUCT",
        )
        abductions = [
            AbductiveHypothesis(**a) for a in abd_envelope.parsed_output.get("abductions", [])
        ]
        thinking_manager.add_step(
            session.session_id, "hypothesis", f"Generated {len(abductions)} abductive hypotheses."
        )

    # --- LAYER 5: SYNTHESIZE ---
    syn_envelope = await call_llm(
        system=SYSTEM_PROMPT_SYNTHESIZE,
        user=f"QUERY: {request.query}\nABDUCTIONS: {[a.model_dump() for a in abductions]}\nATTESTATIONS: {[a.model_dump() for a in attestations]}",
        response_schema=MindSynthesis.model_json_schema(),
        tool_origin="333 MIND_SYNTHESIZE",
    )
    synthesis = MindSynthesis(**syn_envelope.parsed_output)
    thinking_manager.add_step(session.session_id, "conclusion", synthesis.bounded_answer)

    # Convert session steps to CognitiveLayers
    layers = []
    for step in session.steps:
        layers.append(
            CognitiveLayer(
                layer=step.step_number,
                name=step.step_type,
                operation=step.step_type,
                output=step.content,
                confidence_after=step.quality_score,
                delta_confidence=step.f2_truth_score,
            )
        )

    # Determine Next Actions
    next_actions = [
        NextAction(
            tool=CANONICAL_JUDGE_TOOL,
            mode="deliberate",
            reason="Final constitutional gate required",
            required=True,
        )
    ]
    if not request.evidence.evidence_receipts:
        next_actions.append(
            NextAction(
                tool=CANONICAL_EVIDENCE_TOOL,
                mode="search",
                reason="No evidence bound to reasoning",
                required=True,
            )
        )

    packet = MindPacket(
        query=request.query,
        intent=request.task.intent,
        claim_state="hypothesis" if not attestations else "supported",
        reasoning_mode=request.reasoning_control.sequential_mode,
        metabolized_context=metabolized,
        abstractions=abstractions,
        attestations=attestations,
        abductions=abductions,
        sequential_layers=layers,
        synthesis=synthesis,
        next_actions=next_actions,
    )

    governance = MindGovernance(
        axioms_used=[a.name for a in abstractions if a.type == "axiom"],
        floors_checked=["L02", "L04", "L07", "L08"],
        verdict="OK" if synthesis.confidence.get("overall_confidence", 0) > 0.7 else "HOLD",
    )

    return MindResponse(
        status="OK",
        session_id=request.session_id,
        actor_id=request.actor_id,
        trace_id=trace_id,
        mind_packet=packet,
        governance=governance,
    )


async def arif_mind_step(
    session_id: str, step_type: str, content: str, parent_step: int | None = None
) -> dict[str, Any]:
    """Execute a single bounded reasoning step."""
    step = thinking_manager.add_step(session_id, step_type, content, parent_step=parent_step)
    return {
        "step_number": step.step_number,
        "step_type": step.step_type,
        "constitutional_verdict": step.constitutional_verdict,
        "f2_truth_score": step.f2_truth_score,
        "quality_score": step.quality_score,
    }


async def arif_mind_trace_get(session_id: str) -> dict[str, Any]:
    """Retrieve the full reasoning trace for a session."""
    session = thinking_manager.get_session(session_id)
    if not session:
        return {"error": f"Session {session_id} not found"}
    return {
        "session_id": session.session_id,
        "problem": session.problem,
        "steps": [
            {
                "step": s.step_number,
                "type": s.step_type,
                "content": s.content,
                "verdict": s.constitutional_verdict,
            }
            for s in session.steps
        ],
    }


async def arif_mind_claim_attest(
    claim: str, evidence_receipts: list[dict[str, Any]]
) -> AttestationCard:
    """Bind a claim to evidence receipts."""
    user_prompt = f"CLAIM: {claim}\nEVIDENCE: {evidence_receipts}"
    envelope = await call_llm(
        system=SYSTEM_PROMPT_ATTEST,
        user=user_prompt,
        response_schema=AttestationCard.model_json_schema(),
        tool_origin="333 MIND_ATTEST",
    )
    return AttestationCard(**envelope.parsed_output)


async def arif_mind_contradict_scan(
    claims: list[str], evidence: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """
    E5 contradiction_scan — wired to live ledger (was placeholder, killed 2026-09-10).

    For each (claim, evidence) pair, run a deterministic contradiction check
    (detect_contradiction_in_witnesses). If detected, record the contradiction
    on the capability ledger so the auto-cycle can metabolize it.

    F2 TRUTH: deterministic, no LLM, no fabrication of contradictions.
    F11 AUDIT: every detected contradiction is recorded with witness IDs.
    Returns list of contradiction records (empty list if none detected).
    """
    from arifosmcp.runtime.capability_ledger import (
        detect_contradiction_in_witnesses,
        get_ledger,
    )

    ledger = get_ledger()
    detected: list[dict[str, Any]] = []

    # Pair each claim with each evidence item; also pair claims with each other
    # (claim-vs-claim catches intra-narrative divergence).
    pairs: list[tuple[dict[str, Any], dict[str, Any], str]] = []

    for i, claim in enumerate(claims):
        claim_witness = {
            "witness_packet_id": f"claim_{i}_{abs(hash(claim)) % 10**8:08x}",
            "claim": claim,
        }
        for j, ev in enumerate(evidence or []):
            ev_witness = {
                "witness_packet_id": f"evidence_{j}_{abs(hash(str(ev))) % 10**8:08x}",
                "claim": str(
                    ev.get("claim")
                    or ev.get("synthesis")
                    or ev.get("text")
                    or ev.get("content")
                    or ""
                ),
                "verdict": ev.get("verdict") or ev.get("status") or "",
            }
            pairs.append((claim_witness, ev_witness, "claim_vs_evidence"))

    # Claim-vs-claim pairs (within first 8 claims to bound work)
    bounded_claims = claims[:8]
    for i in range(len(bounded_claims)):
        for j in range(i + 1, len(bounded_claims)):
            a = {
                "witness_packet_id": f"claim_{i}_{abs(hash(bounded_claims[i])) % 10**8:08x}",
                "claim": bounded_claims[i],
            }
            b = {
                "witness_packet_id": f"claim_{j}_{abs(hash(bounded_claims[j])) % 10**8:08x}",
                "claim": bounded_claims[j],
            }
            pairs.append((a, b, "claim_vs_claim"))

    # Evidence-vs-evidence pairs — captures verdict_divergence (e.g. SEAL vs VOID)
    bounded_evidence = (evidence or [])[:8]
    for i in range(len(bounded_evidence)):
        for j in range(i + 1, len(bounded_evidence)):
            a = {
                "witness_packet_id": f"evidence_{i}_{abs(hash(str(bounded_evidence[i]))) % 10**8:08x}",
                "claim": str(
                    bounded_evidence[i].get("claim")
                    or bounded_evidence[i].get("synthesis")
                    or bounded_evidence[i].get("text")
                    or ""
                ),
                "verdict": bounded_evidence[i].get("verdict")
                or bounded_evidence[i].get("status")
                or "",
            }
            b = {
                "witness_packet_id": f"evidence_{j}_{abs(hash(str(bounded_evidence[j]))) % 10**8:08x}",
                "claim": str(
                    bounded_evidence[j].get("claim")
                    or bounded_evidence[j].get("synthesis")
                    or bounded_evidence[j].get("text")
                    or ""
                ),
                "verdict": bounded_evidence[j].get("verdict")
                or bounded_evidence[j].get("status")
                or "",
            }
            pairs.append((a, b, "evidence_vs_evidence"))

    for w_a, w_b, pair_kind in pairs:
        detection = detect_contradiction_in_witnesses(w_a, w_b)
        if not detection.get("detected"):
            continue
        # Record on the ledger — preserves contradiction as an asset (E5).
        record = {
            "pair_kind": pair_kind,
            "kind": detection.get("kind", "unknown"),
            "witness_a_id": w_a.get("witness_packet_id"),
            "witness_b_id": w_b.get("witness_packet_id"),
            "claim_a": (w_a.get("claim") or "")[:240],
            "claim_b": (w_b.get("claim") or "")[:240],
            "detection": detection,
            "recorded_at": "auto",
        }
        try:
            ledger.record_contradiction(
                capability_name=f"mind_contradict_scan.{pair_kind}",
                witness_a_id=record["witness_a_id"],
                witness_b_id=record["witness_b_id"],
                claim_a=record["claim_a"],
                claim_b=record["claim_b"],
                conflict_type=record["kind"],
            )
            record["recorded"] = True
        except Exception as exc:  # pragma: no cover — record failure is non-fatal
            record["recorded"] = False
            record["record_error"] = str(exc)
        detected.append(record)

    return detected


async def arif_mind_handoff_prepare(session_id: str, target_organ: str) -> dict[str, Any]:
    """Package reasoning output for downstream consumption."""
    session = thinking_manager.get_session(session_id)
    if not session:
        return {"error": "Session not found"}

    # Compress for HEART/JUDGE
    return {
        "session_id": session_id,
        "target_organ": target_organ,
        "synthesis": session.steps[-1].content if session.steps else "",
        "verdict_recommendation": "SEAL" if session.quality_score > 0.8 else "HOLD",
    }


# Backward-compatibility aliases for legacy callers and regression tests
arif_mind_reason = arif_think
arif_mind_reason_v2 = arif_think_v2
arif_mind_reason_structured = arif_think_structured


__all__ = [
    "arif_think",
    "arif_think_v2",
    "arif_think_structured",
    "arif_mind_reason",
    "arif_mind_reason_v2",
    "arif_mind_reason_structured",
    "arif_mind_step",
    "arif_mind_trace_get",
    "arif_mind_claim_attest",
    "arif_mind_contradict_scan",
    "arif_mind_handoff_prepare",
]
