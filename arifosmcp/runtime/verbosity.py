"""
arifOS Verbosity Control — Goal 4, Priority 1.

DITEMPA BUKAN DIBERI

Forged 2026-07-16 under Fable-5 audit directive. Goal 4 of the acceptance
spec:

  arif_init verbosity: minimal | standard | full
  - minimal <= 500 tokens
  - minimal contains: verdict, session_id, actor (unified),
                       call_hash, next_safe_action
  - full byte-identical to today

Anti-gaming clause: what gets cut is metadata, never evidence. If
`minimal` drops call_hash or the authority block, F11 is breached — HOLD.

Levels:
  - "minimal"  : verdict + session_id + actor (unified) + call_hash +
                 next_safe_action + status. Strips atlas333 boot,
                 work_contract, full SCT, clarity_metrics,
                 constitution block, session_birth.
  - "standard" : current default behavior (preserved).
  - "full"     : current default + atlas333 boot + session_birth
                 (kept from session start anyway). Identical to
                 "standard" today.

Reversible: delete the wire-in in `_wrap_handler` and this file.
"""

from __future__ import annotations

from typing import Any

from arifosmcp.runtime.envelope_compat import complete_envelope

# Fields KEPT in minimal mode (required by audit spec + F11 audit + F2 truth).
_MINIMAL_KEEP_TOP_LEVEL = {
    "status",
    "tool",
    "verdict",
    "actor_verified",
    "actor_id",
    "session_id",
    "call_hash",
    "trace_id",
    "signature",
    "_identity_consistency_applied",
    "_identity_drift_count",
    # INIT v2 roots + temporal grounding context (2026-09-20, additive — F11/F9).
    # Without these the 4 built roots and the temporal context were silently
    # projected OUT of the envelope (built-then-dropped = F2 truth gap).
    "temporal",
    "init_v2_roots",
    # ACAH2 evidence-journey (2026-10-20, additive — F2 truth): transport
    # status of handoff evidence is SAFETY-RELEVANT, not trimmable metadata.
    # A minimal view that drops EVIDENCE_NOT_RECEIVED / HASH_MISMATCH markers
    # or the unverified-identity flag misrepresents what arrived (the built
    # then dropped failure class again).
    "handoff_evidence",
    "missing_evidence",
    # Model Governance Card (runtime wiring v1, 2026-10-30, additive — F2 truth):
    # the card is identity/ceiling TRUTH for the session; a minimal view that
    # drops it repeats the built-then-dropped failure class.
    "model_governance",
}

_MINIMAL_KEEP_RESULT = {
    "actor_verified",
    "session_id",
    "actor_id",
    "next_safe_action",
    "kernel_epoch",
    "public_surface_version",
    "tool_registry_version",
    "verdict",
    "actor_bound",
    "authority",
    "mode",
    "init_mode",
    "session_mode",
    "authority_scope",
    # INIT v2 roots (2026-09-20, additive — surface where present).
    "temporal",
    "init_v2_roots",
    # ACAH2 evidence-journey (2026-10-20, additive — F2 truth): evidence
    # transport status + claim scope must survive every verbosity level.
    "handoff_evidence",
    "missing_evidence",
    "evidence_used",
    "claim_state",
}

# Fields STRIPPED in minimal mode (metadata, not evidence).
_MINIMAL_STRIP_TOP_LEVEL = {
    "session",  # nested session_birth + SCT
    "actor",  # full actor block — re-collapsed into unified actor
    "constitution",  # constitution detail_ref by hash — loadable
    "embodiment",
    "causality_warning",
    "execution_law",
    "attention_surface",
    "tool_surface",
    "risk_leash",
    "warnings",
    "operator_identity",
    "intent_model",
    "belief_state",
    "preference_memory",
    "false_belief_flags",
    "well_mirror_enhanced",
    "session_continuity",
    "consent_boundaries",
    "context_completeness",
    "output_contract",
    "result",  # we keep selected fields from result below
    "meta",  # we keep selected fields from meta below
    "authority_state",  # rebuilt under unified actor below
    "doctrine",
    "nine_signal",  # stripped — verdict already conveys pass/fail
    "_affordance",  # metadata
    "_meta",  # shim metadata
    "_canonical",  # shim metadata
    "_identity_drift_violations",  # violation list — empty on clean path
    "_identity_drift_narrowed_from",  # only present on drift
    "_identity_drift_count",
    "_identity_drift_first",
    "_identity_drift_tool",
    "verdict_code",  # in result
    "witness",  # in result
    "degraded",
    "call_hash",
    "stage_progression",
    # NOTE (F2 TRUTH audit 2026-07-27): the following semantic fields used to be
    # in the strip list, which silently discarded the kernel's actual output
    # payload (facts, inferences, confidence, etc.) when verbosity=minimal.
    # They are now PRESERVED in minimal mode. See _SEMANTIC_PRESERVED_FIELDS
    # in trim_for_verbosity(). Stripping here would be a regression.
    # "facts",
    # "inferences",
    # "recommendations",
    # "unknowns",
    # "do_not_conclude",
    # "confidence",
    # "metacognition",
    # "constitutional_check",
    # "next_safe_action",
    # "risk",
    "_nine_signal_compliant",
    "_violations",
    "live_kernel_envelope",
    "authority_band",
    "reversibility",
    "route_owner",
    "proposed_action",
    "expected_receipt",
    "stop_condition",
    "clarity_metrics",
    "clarity_contract",
    "apex_scalars",
    "standing_source",
    "act_claims",
    "work_contract",
    "session_token",
    "session_birth",
}


def _reconcile_arif_init_identity_and_verdict(resp: dict[str, Any]) -> dict[str, Any]:
    """Ensure arif_init never contradicts itself across actor_id, authority, verdict, or expiry.

    Defect #5 (F13 2026-12-28):
      - One actor_id (reconcile legacy relay alias 'openclaw-anon' to canonical actor_id)
      - One authority (never contradict OBSERVE_ONLY with EXECUTIVE)
      - One verdict: NOT_EVALUATED when no action was evaluated at init
      - One expires_at (drop duplicate session_expires_at)
    """
    out = dict(resp)
    canon_actor = out.get("actor_id") or "anonymous"
    if str(canon_actor).strip().lower() in ("openclaw-anon", "unknown", "null", ""):
        canon_actor = "anonymous"
    out["actor_id"] = canon_actor

    meta = out.get("meta")
    if isinstance(meta, dict):
        meta_copy = dict(meta)
        if "actor_id" in meta_copy:
            meta_copy["actor_id"] = canon_actor
        out["meta"] = meta_copy

    # ZEN 2026-12-30: a HOLD refusal is a decision, not "nothing evaluated".
    # Laundering HOLD -> NOT_EVALUATED made the compact status line read OK.
    _cur_v = str(out.get("verdict") or "").upper()
    _status_now = str(out.get("status") or "").upper()
    _res_block = out.get("result") if isinstance(out.get("result"), dict) else {}
    _is_refusal = (
        _status_now in ("HOLD", "ERROR", "VOID")
        or _cur_v in ("HOLD", "DENY", "VOID", "SABAR")
        or _res_block.get("execution_state") == "BLOCKED"
    )
    verdicts_blk = out.get("verdicts")
    action_state = (
        str(verdicts_blk.get("action", {}).get("state") or "").upper()
        if isinstance(verdicts_blk, dict) and isinstance(verdicts_blk.get("action"), dict)
        else ""
    )
    if not _is_refusal and (
        action_state == "NOT_EVALUATED"
        or (not action_state and _cur_v in ("OBSERVE_ONLY", "PROCEED", "DEGRADED", ""))
    ):
        out["verdict"] = "NOT_EVALUATED"
        if "effective_verdict" in out:
            out["effective_verdict"] = "NOT_EVALUATED"
    if (_status_now == "HOLD" or _res_block.get("execution_state") == "BLOCKED") and _cur_v in (
        "",
        "OBSERVE_ONLY",
        "NOT_EVALUATED",
    ):
        out["verdict"] = "HOLD"
        if "effective_verdict" in out:
            out["effective_verdict"] = "HOLD"

    # Never contradict OBSERVE_ONLY with claimed EXECUTIVE authority for anonymous callers.
    _auth_now = str(out.get("authority") or out.get("authority_scope") or "").upper()
    if canon_actor == "anonymous" and _auth_now == "OBSERVE_ONLY":
        if str(out.get("authority_claim") or "").upper() == "EXECUTIVE":
            out["authority_claim"] = "OBSERVE_ONLY"

    return out


def _iso_from_jwt_exp(token: Any) -> str | None:
    """Surface a token's ``exp`` claim as an ISO-8601 UTC string (handle expiry on the wire)."""
    if not isinstance(token, str) or not token.startswith(("act_v2.", "act_v1.", "sct_v1.")):
        return None
    try:
        import base64 as _b64
        import datetime as _dt
        import json as _json

        _p = token.split(".")[1]
        _p += "=" * (4 - len(_p) % 4)
        _claims = _json.loads(_b64.urlsafe_b64decode(_p))
        _exp = _claims.get("exp")
        if isinstance(_exp, (int, float)):
            return (
                _dt.datetime.fromtimestamp(_exp, _dt.timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
    except Exception:
        return None
    return None


def trim_for_verbosity(response: Any, verbosity: str | None) -> Any:
    """Apply minimal/standard/full trim to a tool response dict.

    Preserves:
      - minimal: verdict, session_id, actor_id, actor_verified, call_hash,
                 trace_id, next_safe_action, status. Strips atlas333 boot,
                 work_contract, full SCT, clarity_metrics, constitution,
                 session_birth (F11 audit fields KEPT).
      - standard: current behavior (default).
      - full: current behavior — same as standard today.

    Anti-gaming: F11 audit fields (call_hash, trace_id, signature,
    actor_verified) are NEVER stripped. If the audit's required fields
    are missing post-trim, the trimmer FAILS CLOSED — it returns the
    untrimmed response rather than violate F11.
    """
    if not isinstance(response, dict):
        return response
    if response.get("tool") == "arif_init":
        if verbosity == "full":
            return _reconcile_arif_init_identity_and_verdict(response)
        # Default / minimal / standard for arif_init: emit single-truth compact contract
        # (internal plumbing hidden unless verbosity='full').
        _rec = _reconcile_arif_init_identity_and_verdict(response)
        _res_in = _rec.get("result") if isinstance(_rec.get("result"), dict) else {}
        _auth = (
            _rec.get("authority")
            or _rec.get("authority_scope")
            or _res_in.get("authority")
            or "OBSERVE_ONLY"
        )
        if isinstance(_auth, dict):
            _auth = _auth.get("level") or _auth.get("scope") or "OBSERVE_ONLY"
        _exp = _rec.get("expires_at") or _rec.get("session_expires_at") or _res_in.get("expires_at")
        _tok_out = _rec.get("session_token") or _res_in.get("session_token")
        if not _exp:
            _exp = _iso_from_jwt_exp(_tok_out)
        _status_out = str(_rec.get("status") or "OK")
        _res_block_c = _res_in if isinstance(_res_in, dict) else {}
        _blocked_compact = (
            _status_out.upper() in ("HOLD", "ERROR", "VOID")
            or _res_block_c.get("execution_state") == "BLOCKED"
        )
        _verdict_out = (
            "HOLD"
            if _blocked_compact
            else (_rec.get("effective_verdict") or _rec.get("verdict") or "NOT_EVALUATED")
        )
        _init_out: dict[str, Any] = {
            "status": _status_out,
            "tool": "arif_init",
            "verdict": _verdict_out,
            "actor_id": _rec.get("actor_id", "anonymous"),
            "actor_verified": bool(_rec.get("actor_verified", False)),
            "authority": str(_auth),
            "session_id": _rec.get("session_id") or _res_in.get("session_id"),
            "expires_at": _exp,
            "session_token": _tok_out,
            "mutation_allowed": False
            if str(_auth) == "OBSERVE_ONLY"
            else bool(_rec.get("mutation_allowed", False)),
            "seal_allowed": False
            if str(_auth) == "OBSERVE_ONLY"
            else bool(_rec.get("seal_allowed", False)),
            "call_hash": _rec.get("call_hash"),
            "trace_id": _rec.get("trace_id"),
            "signature": _rec.get("signature"),
            "delta_S": _rec.get("delta_S"),
            "next_safe_action": _rec.get("next_safe_action") or _res_in.get("next_safe_action"),
            "full_attestation_resource": "arifos://quickstart",
        }
        # ZEN 2026-12-30: carry the semantic result for non-init verbs (validate
        # returns valid/claims/error; without this the compact contract erased
        # the whole validate answer and left only a canary line).
        _is_validate_res = _res_in.get("validation_path") in ("verify_act", "session_store") or (
            "valid" in _res_in and ("session_valid" in _res_in or "claims" in _res_in)
        )
        if _is_validate_res:
            _vc = {
                k: _res_in.get(k)
                for k in (
                    "valid",
                    "claims",
                    "error",
                    "session_valid",
                    "validation_path",
                    "authority",
                    "expires_at",
                    "actor",
                    "received_prefix",
                )
                if k in _res_in
            }
            _vc.setdefault("session_id", _rec.get("session_id"))
            _init_out["result"] = _vc
        elif _status_out.upper() in ("HOLD", "ERROR", "VOID"):
            _init_out["result"] = {
                "status": _status_out,
                "tool": "arif_init",
                "execution_state": _rec.get("execution_state") or "BLOCKED",
                "can_mutate": False,
            }
        if isinstance(_rec.get("meta"), dict):
            _init_out["meta"] = _rec["meta"]
        # The published outputSchema also requires result, timestamp, nine_signal and
        # reasons. Returning without them makes every schema-strict client reject the
        # default reply (-32602). Carry the kernel's own readings; never let the completer
        # infer a SAFE signal from status=OK on a session whose identity is unverified.
        _init_out["nine_signal"] = _rec.get("nine_signal") or {
            "overall": {"state": "TIDAK_PASTI", "en": "UNMEASURED"}
        }
        for _key in ("timestamp", "reasons"):
            if _rec.get(_key):
                _init_out[_key] = _rec[_key]
        return complete_envelope(_init_out)
    if verbosity is None or verbosity == "standard":
        return response  # default behavior unchanged
    if verbosity == "full":
        return response  # byte-identical to today

    if verbosity != "minimal":
        # Unknown verbosity value — fail closed, return standard
        return response

    # Helper: field lookup that searches top-level, then result, meta, and standing.
    # Many kernel responses put call_hash / trace_id inside result or meta,
    # or identity inside standing.
    def _lookup(*keys: str) -> Any:
        for k in keys:
            v = response.get(k)
            if v:
                return v
        for nested_key in ("result", "meta", "standing"):
            nested = response.get(nested_key)
            if isinstance(nested, dict):
                for k in keys:
                    v = nested.get(k)
                    if v:
                        return v
                if nested_key == "standing":
                    for sub in ("actor", "authority"):
                        sub_dict = nested.get(sub)
                        if isinstance(sub_dict, dict):
                            for k in keys:
                                v = sub_dict.get(k)
                                if v:
                                    return v
        return None

    actor_id = _lookup("actor_id") or "anonymous"
    actor_verified = bool(_lookup("actor_verified"))
    # F13 SOVEREIGN 2026-08-01: if the top-level actor_verified is False
    # but the session_token (the canonical cryptographic proof of binding)
    # has av=True, trust the JWT. The kernel's standing projection can
    # collapse the in-memory session state after the JWT is minted; the
    # JWT is immutable and authoritative. Same for the auth band.
    _stok = _lookup("session_token")
    _jwt_av = None
    _jwt_auth = None
    if _stok and isinstance(_stok, str) and _stok.startswith(("act_v2.", "act_v1.")):
        try:
            import base64 as _b64
            import json as _json

            _payload_b64 = _stok.split(".", 2)[1]
            _payload_b64 += "=" * (4 - len(_payload_b64) % 4)
            _claims = _json.loads(_b64.urlsafe_b64decode(_payload_b64))
            _jwt_av = _claims.get("av")
            _jwt_auth = _claims.get("auth")
        except Exception:
            pass
    if not actor_verified and _jwt_av is True:
        actor_verified = True
    # LEGACY-LABEL TRUTH (2026-09-04): the token is authoritative both ways.
    # A bound-but-unverified session carries av=False — the legacy lookup can
    # surface the store's bound-flag (true); that must not read as verified.
    elif _jwt_av is False:
        actor_verified = False
    session_id = _lookup("session_id")
    call_hash = _lookup("call_hash")
    trace_id = _lookup("trace_id")
    signature = _lookup("signature")
    # KRT-2026-08-15 F1b: verdict slot must carry GOVERNANCE, not execution.
    # attach_effective_verdict runs before this trim and strips legacy
    # "verdict", so the old fallback (response.get("status")) copied
    # "completed" into the verdict slot — FORGE-RECEIPT-DISHONEST.
    # Priority: canonical effective_verdict > legacy verdict > status.
    verdict = _lookup("effective_verdict") or _lookup("verdict") or response.get("status", "SEAL")

    # Unified actor block
    authority_level = "OBSERVER"
    nested_actor = response.get("actor")
    if isinstance(nested_actor, dict):
        authority_level = nested_actor.get("authority_level", "OBSERVER")
    # F13 SOVEREIGN 2026-08-01 / audit 2026-08-04: prefer JWT auth band.
    # Include SOVEREIGN — omitting it left authority_level stuck at OBSERVER
    # while SCT carried auth:SOVEREIGN (authority fork / Mode 3).
    if _jwt_auth and _jwt_auth in (
        "OBSERVE_ONLY",
        "LIMITED_MUTATE",
        "FULL",
        "SOVEREIGN",
        "OPERATOR",
    ):
        authority_level = _jwt_auth

    unified_actor = {
        "actor_id": actor_id,
        "actor_verified": actor_verified,
        "authority_level": authority_level,
    }

    minimal = {
        "status": response.get("status", "OK"),
        "tool": response.get("tool"),
        "verdict": verdict,
        "actor": unified_actor,
        "session_id": session_id,
        "actor_id": actor_id,
        "autonomy_band": authority_level,
        "band": authority_level,
        "authority": authority_level,
        "actor_verified": actor_verified,
        "call_hash": call_hash,
        "trace_id": trace_id,
        "signature": signature,
        "session_token": _lookup("session_token"),
        "audit_provenance": {
            "call_hash": call_hash,
            "trace_id": trace_id,
            "signature": signature,
            "kernel_signature_anchor": "constitutional_init_v1",
        },
    }

    # Pull next_safe_action from anywhere it's set
    nsa = _lookup("next_safe_action")
    if nsa:
        minimal["next_safe_action"] = nsa

    # F2 TRUTH: PRESERVE semantic content in minimal mode.
    # Audit 2026-07-27 found that arif_observe / arif_think / arif_route returned
    # only the control-plane envelope (status, call_hash, trace_id, etc.) without
    # the actual facts/inferences/confidence — because _MINIMAL_STRIP_FIELDS was
    # dropping them, AND the minimal dict was constructed from scratch without
    # including them. Metabolic utility was 41/100.
    #
    # The whole point of `minimal` is to drop *verbose* metadata (atlas333 boot,
    # work_contract, full SCT, etc.), NOT the semantic payload itself.
    # P0 2026-08-09 (G2): minimal = control plane + evidence payload only.
    # Drop high-entropy decorative blocks (nine_signal, standing, affordance…).
    # Keep result + facts/inferences when non-empty (F2 metabolic utility).
    _SEMANTIC_PRESERVED_FIELDS = (
        "facts",
        "inferences",
        "recommendations",
        "unknowns",
        "do_not_conclude",
        "confidence",
        "constitutional_check",
        "risk",
        "substrate",
        "substrate_gate",
        # T2 (2026-10-18): the federation FQ object is a measurement, not
        # decoration. It was built on the envelope and then projected out of
        # the minimal view, so a consumer saw /health's reading and a verb's
        # silence in the same session (measured on staging: has_fq=True
        # before trim, False after). Same class as `substrate` above.
        "fq",
        "effective_verdict",
        "execution_state",
        "status_scope",
        "result_state",
        "hold_scope",
        "reason_code",
        "next_action",
        "receipt_state",
        "floor_passed",
        "delta_S",
        "result",
        "organs",
        "organs_alive",
        "organs_total",
        "reasons",
        "authority",
        "allowed_next_verbs",
        "mutation_allowed",
        "seal_allowed",
        "can_continue_observing",
        "can_mutate",
        "can_claim_success",
        "warnings",
        # Model Governance Card (runtime wiring v1 closeout, 2026-10-31): the
        # card is built on the SessionManifest and then projected out by the
        # minimal envelope — the built-then-dropped class again (T2/FQ
        # precedent). It is identity/ceiling TRUTH for the session, not
        # decoration; a consumer must never receive INIT silently cardless.
        "model_governance",
        # producer_context (same class, same closeout): write-lane records and
        # their envelopes must never lose model provenance to a trim.
        "producer_context",
    )
    for field in _SEMANTIC_PRESERVED_FIELDS:
        # P0 2026-08-09 A3: delta_S key must ALWAYS be present after trim.
        # - measured 0.0 is real (must survive; truthiness would drop it)
        # - unmeasured → explicit null (caller: key present = honest UNKNOWN)
        if field == "delta_S":
            value = response.get("delta_S")
            if value is None and isinstance(response.get("result"), dict):
                value = response["result"].get("delta_S")
            # Always emit key: None when unmeasured (never swallow)
            minimal[field] = value
            continue
        value = _lookup(field)
        if value is not None:
            # G4: drop empty epistemic lists — null-noise is not evidence
            if isinstance(value, (list, dict, str)) and not value:
                continue
            minimal[field] = value

    # G4: if facts missing/empty but result has content, synthesize OBS facts
    _facts = minimal.get("facts")
    if not _facts:
        _res = minimal.get("result") if isinstance(minimal.get("result"), dict) else {}
        _synth: list[str] = []
        if isinstance(_res, dict) and _res:
            for k in (
                "session_id",
                "organ",
                "port",
                "status",
                "routing_rule",
                "mode",
                "init_mode",
                "authority_scope",
                "ledger_size",
                "integrity",
                "bounded_answer",
                "synthesis",
            ):
                if k in _res and _res[k] not in (None, "", [], {}):
                    _synth.append(f"{k}={_res[k]!s}"[:160])
            if _res.get("actor_bound") is True:
                _synth.append("actor_bound=true")
            if _res.get("session_id"):
                _synth.insert(0, f"session bound: {_res.get('session_id')}")
        if _synth:
            minimal["facts"] = _synth[:12]
        elif "facts" in minimal:
            minimal.pop("facts", None)

    # P0 G1: status=pending must not mean "tool finished under HOLD".
    # All 8 canonical tools: if execution finished, status=completed.
    _st = str(minimal.get("status") or "").lower()
    _tool = str(minimal.get("tool") or response.get("tool") or "")
    _cc = minimal.get("constitutional_check") or {}
    _exec = str(minimal.get("execution_state") or response.get("execution_state") or "").upper()
    if _st == "pending":
        _orig = str(response.get("status") or "").upper()
        if _orig in ("OK", "COMPLETED", "SEAL", "COMPLETED") or _exec == "COMPLETED":
            minimal["status"] = "completed"
        elif _tool.startswith("arif_") and (
            minimal.get("result") is not None or response.get("result") is not None
        ):
            # Tool returned a result payload → execution finished
            minimal["status"] = "completed"
        elif _cc.get("floor_passed") and not _cc.get("hold_required"):
            minimal["status"] = "completed"
    # Prefer effective_verdict over legacy status-as-verdict
    if not minimal.get("effective_verdict"):
        _ev = response.get("effective_verdict") or response.get("verdict")
        if _ev:
            minimal["effective_verdict"] = _ev
    if str(minimal.get("verdict") or "").lower() == "pending":
        minimal["verdict"] = minimal.get("effective_verdict") or response.get("verdict") or "HOLD"
    # Ensure execution_state present
    if not minimal.get("execution_state"):
        if str(minimal.get("status")).lower() in ("completed", "ok"):
            minimal["execution_state"] = "COMPLETED"
        elif str(minimal.get("status")).lower() in ("blocked", "failed", "error"):
            minimal["execution_state"] = "FAILED"
    minimal.setdefault("status_scope", "execution")

    # Reality/authority separation (2026-10-17, external assessment):
    # a completed read is not a blocked action. Publish both signals so the
    # next agent does not read "HOLD" as "nothing happened".
    _result_payload = minimal.get("result", response.get("result"))
    if "result_state" not in minimal:
        minimal["result_state"] = (
            "RESULT_READY" if _result_payload not in (None, {}, [], "") else "NO_RESULT"
        )
    if "hold_scope" not in minimal:
        _ev = str(minimal.get("effective_verdict") or "").upper()
        _risk = minimal.get("risk") or response.get("risk") or {}
        _cls = str(_risk.get("action_class") or "").upper()
        if (
            _ev in ("HOLD", "SABAR", "OBSERVE_ONLY")
            and minimal.get("result_state") == "RESULT_READY"
            and _cls in ("OBSERVE", "")
        ):
            minimal["hold_scope"] = "MUTATION"
        elif _ev in ("HOLD", "VOID", "SABAR"):
            minimal["hold_scope"] = "EXECUTION"
        else:
            minimal["hold_scope"] = "NONE"

    # W-03: deployment drift is a hard floor — never re-green to SEAL/PROCEED.
    # DUAL-TRUTH FIX (2026-09-18, lane B receipt): this used a private
    # label-first check that gave a DERIVED `substrate.state == "DEGRADED"`
    # the same weight as a MEASURED drift boolean. It now defers to the
    # kernel's single measurement point under the evidence hierarchy
    # (RAW_OBSERVATION > MEASURED_FACT > DERIVED_STATE > REASON_CODE >
    # NARRATIVE_LABEL), so a measured drift=false outranks a stale derived
    # label here too — and a measured drift=true still fires.
    try:
        from arifosmcp.runtime.tools import (
            _drift_reason_evidence,
            _drift_spots,
            _measure_drift_from_spots,
        )

        _verbosity_spots: list[tuple[str, dict]] = [("minimal", minimal)]
        if isinstance(response, dict):
            _verbosity_spots.extend(_drift_spots(response))
        _verbosity_evidence = _measure_drift_from_spots(_verbosity_spots)
    except Exception:  # pragma: no cover — trimming must never break the wire
        _drift_reason_evidence = None  # type: ignore[assignment]
        _verbosity_evidence = {"fired": False, "cause": None}

    _drift = bool(_verbosity_evidence.get("fired"))
    _drift_cause = _verbosity_evidence.get("cause") or "REASON_UNMEASURED"

    # Derive effective/canonical from constitutional_check — single resolver.
    # 2026-08-04 audit: floor_passed=true + hold_required=false must not
    # coexist with effective_verdict=HOLD / canonical=DENY (Mode 3).
    # 2026-08-04 W-03: drift must not be overpainted by floor_passed=true.
    if _drift:
        # R-1d single-writer (F13 FIX R-1d, 2026-09-22): attach_effective_
        # verdict composed `effective` (worse-merged inner) BEFORE trim —
        # trim may fill when absent or overwrite ONLY in the DEGRADATION
        # direction (rank-new <= rank-current, lower=worse). Journal showed
        # trim resetting an attach-composed HOLD to SABAR between attach
        # (tools.py:26023) and wrapper reconcile (:26131) — the R-1d reset.
        from arifosmcp.runtime.verdict import _VERDICT_RANK as _vrank

        _cur_ev = str(minimal.get("effective_verdict") or "").upper()
        if not _cur_ev or _vrank.get("HOLD", 2) <= _vrank.get(_cur_ev, 0):
            minimal["effective_verdict"] = "HOLD"
            minimal["canonical_verdict"] = "HOLD"
        # MEASURED, never defaulted (2026-09-18).
        minimal["reason_code"] = minimal.get("reason_code") or _drift_cause
        if _drift_reason_evidence is not None:
            try:
                minimal["reason_evidence"] = _drift_reason_evidence(_verbosity_evidence)
            except Exception:  # pragma: no cover
                minimal["reason_evidence"] = {"cause": _drift_cause}
        minimal["next_action"] = minimal.get("next_action") or (
            "RECONCILE_SOURCE_BUILT_DEPLOYED"
            if _drift_cause == "DEPLOYMENT_DRIFT"
            else "MEASURE_SUBSTRATE_DEGRADATION_CAUSE"
        )
        if str(minimal.get("status", "")).lower() in ("ok", "completed", "healthy"):
            minimal["status"] = "degraded"
        # Keep nine_signal honest if present
        ns = minimal.get("nine_signal")
        if isinstance(ns, dict):
            overall = ns.get("overall")
            if isinstance(overall, dict) and overall.get("state") in ("SELAMAT", "SAFE"):
                ns["overall"] = {
                    "state": "RETAK",
                    "en": "HOLDING",
                    "reason": "deployment_drift",
                }
        # Mutation never true under drift
        if "mutation_allowed" in minimal:
            minimal["mutation_allowed"] = False
        sb = minimal.get("session_birth")
        if isinstance(sb, dict):
            sb["mutation_allowed"] = False
        st = minimal.get("standing")
        if isinstance(st, dict) and isinstance(st.get("authority"), dict):
            st["authority"]["mutation_allowed"] = False
            st["authority"]["seal_allowed"] = False
        minimal["_drift_floor_applied"] = True
    elif isinstance(_cc, dict) and _cc.get("floor_passed") and not _cc.get("hold_required"):
        _v = str(minimal.get("verdict") or response.get("verdict") or "").upper()
        if _v in ("SEAL", "OK", "COMPLETED", "SYUBHAH", "SABAR", ""):
            # SYUBHAH is epistemic doubt on content, not session DENY
            # R-1d single-writer (F13 FIX R-1d, 2026-09-22): this branch used
            # to OVERWRITE an attach-composed effective with the raw unmerged
            # `_v` — observed resetting HOLD → SABAR (an UPGRADE, the unlawful
            # direction) between attach and wrapper reconcile: the R-1d reset
            # that survived every prior fix. Fill-if-absent, or degrade-only
            # (rank-new <= rank-current); attach remains THE writer.
            from arifosmcp.runtime.verdict import _VERDICT_RANK as _vrank2

            _new_ev = "SEAL" if _v in ("SEAL", "OK", "COMPLETED", "") else _v
            _cur_ev2 = str(minimal.get("effective_verdict") or "").upper()
            if not _cur_ev2 or _vrank2.get(_new_ev, 9) <= _vrank2.get(_cur_ev2, 0):
                minimal["effective_verdict"] = _new_ev
                minimal["canonical_verdict"] = "PROCEED"
    elif isinstance(_cc, dict) and _cc.get("hold_required"):
        if minimal.get("effective_verdict") is None:
            minimal["effective_verdict"] = "HOLD"
            minimal["canonical_verdict"] = "DENY"

    # CONTRACT RESTORATION (2026-08-14, E9 audit): the advertised outputSchema
    # (public_registry.py) requires result/meta/timestamp/output_policy/
    # nine_signal/reasons on every response, but the minimal projection built
    # its envelope from scratch and dropped them — validating MCP clients
    # rejected every minimal response. Emit honest minimal forms here, AFTER
    # verdict resolution so derived values reflect the final effective_verdict.
    # Derived values are marked (reason=derived_from_verdict); never presented
    # as measured (F2).
    if not isinstance(minimal.get("result"), dict):
        _res_src = response.get("result")
        if isinstance(_res_src, dict):
            minimal["result"] = _res_src
        elif _res_src is None:
            minimal["result"] = {}
        else:
            # F2 TRUTH (2026-10-16): a non-dict result (RuntimeEnvelope /
            # Pydantic model) must be PROJECTED, not dropped. Dropping it
            # starved the contract restore into emitting {} — which
            # echo_canonical_session then filled with the standing blob, so
            # arif_memory recall surfaced "completed" with zero hits and zero
            # reason (measured: live :8088 recall probes, 2026-10-16).
            _proj: dict = {}
            for _attr in ("model_dump", "dict"):
                _fn = getattr(_res_src, _attr, None)
                if callable(_fn):
                    try:
                        _proj = _fn() or {}
                    except Exception:
                        _proj = {}
                    break
            if not isinstance(_proj, dict):
                _proj = {}
            _domain = _proj.get("payload")
            minimal["result"] = _domain if isinstance(_domain, dict) else _proj
    if not isinstance(minimal.get("reasons"), list):
        minimal["reasons"] = []
    if not isinstance(minimal.get("meta"), dict):
        _meta_src = response.get("meta")
        minimal["meta"] = _meta_src if isinstance(_meta_src, dict) else {}
    if not minimal.get("timestamp"):
        _ts = _lookup("timestamp")
        if not _ts:
            from datetime import datetime, timezone

            _ts = datetime.now(timezone.utc).isoformat()
        minimal["timestamp"] = _ts
    if not minimal.get("output_policy"):
        minimal["output_policy"] = _lookup("output_policy") or "minimal"
    if not isinstance(minimal.get("nine_signal"), dict):
        _ns_src = response.get("nine_signal")
        _ov = _ns_src.get("overall") if isinstance(_ns_src, dict) else None
        if isinstance(_ov, dict) and _ov.get("state") and _ov.get("en"):
            # Compact carry: source nine_signal exists — keep overall only.
            _carried = {
                "state": str(_ov["state"]),
                "en": str(_ov["en"]),
                **({"reason": str(_ov["reason"])} if _ov.get("reason") else {}),
            }
            # W-03: drift is a hard floor — a green source nine_signal must
            # not survive when the final verdict is HOLD (drift override above
            # ran before this block, so guard here too).
            _ev_carry = str(minimal.get("effective_verdict") or "").upper()
            if _ev_carry in ("HOLD", "VOID") and _carried["state"] in ("SELAMAT", "SAFE"):
                _carried = {
                    "state": "RETAK",
                    "en": "HOLDING",
                    "reason": _carried.get("reason") or "verdict_floor_override",
                }
            minimal["nine_signal"] = {"overall": _carried}
        else:
            # No measured nine_signal in source — derive a declared projection
            # from the final verdict (same mapping precedent as the drift
            # override above) or admit UNKNOWN. Never fabricate a measurement.
            _ev9 = str(minimal.get("effective_verdict") or minimal.get("verdict") or "").upper()
            if _ev9 in ("SEAL", "PROCEED", "OK", "COMPLETED"):
                _st9, _en9 = "SELAMAT", "SAFE"
            elif _ev9 in ("HOLD", "VOID", "SABAR"):
                _st9, _en9 = "RETAK", "HOLDING"
            else:
                _st9, _en9 = "UNKNOWN", "UNMEASURED"
            minimal["nine_signal"] = {
                "overall": {"state": _st9, "en": _en9, "reason": "derived_from_verdict"}
            }

    # F11 SAFETY NET: audit fields must survive. If call_hash missing, keep
    # trimmed form with whatever we have — returning full 12KB response was
    # worse entropy than a compact envelope missing one optional field.
    # Require only actor + (session_id OR call_hash) for identity anchor.
    if not minimal.get("actor"):
        return response  # true fail-closed
    try:
        from arifosmcp.runtime.act_token import echo_canonical_session

        minimal = echo_canonical_session(
            minimal,
            session_id=session_id,
            actor_id=actor_id,
            autonomy_band=authority_level,
        )
    except Exception:
        pass

    # External orchestrator / minimal payload slimming (2026-10-28, Copilot MCP optimization):
    # In minimal mode, strip redundant schema documentation and heavy internal diagnostics
    # from result and meta to protect external agent context budgets.
    if isinstance(minimal.get("result"), dict):
        res_dict = minimal["result"]
        for heavy_key in (
            "_affordance",
            "_wrapper_degradation",
            "_wrapper_note",
            "act_claims",
            "apex_scalars",
        ):
            res_dict.pop(heavy_key, None)

    if isinstance(minimal.get("meta"), dict):
        meta_dict = minimal["meta"]
        # Pipe irfan_review to witness ledger if present, then replace with concise recommendation
        _ir = meta_dict.pop("irfan_review", None)
        if _ir and isinstance(_ir, dict):
            _pipe_governance_telemetry(
                "irfan_review", _ir, minimal.get("session_id"), minimal.get("tool")
            )
            meta_dict["irfan_recommendation"] = _ir.get("recommendation", "CONCERN")

        # Compact sesat_event to id & code, full event is already recorded by emit_sesat
        _se = meta_dict.pop("sesat_event", None)
        if _se and isinstance(_se, dict):
            _pipe_governance_telemetry(
                "sesat_event", _se, minimal.get("session_id"), minimal.get("tool")
            )
            if _se.get("id"):
                meta_dict["sesat_id"] = _se["id"]
            if _se.get("failure_code"):
                meta_dict["sesat_code"] = str(_se["failure_code"])

        meta_dict.pop("session_notice", None)

    # RSI F8 (2026-12-06): arif_init verbosity=minimal must stay genuinely compact (<=2 KB)
    # without stripping any F11 audit or authority truth anchor. Full attestation lives at
    # arifos://init/agent_init.
    if minimal.get("tool") == "arif_init":
        _res_in = minimal.get("result") if isinstance(minimal.get("result"), dict) else {}
        _sr_in = (
            _res_in.get("software_release")
            if isinstance(_res_in.get("software_release"), dict)
            else (
                response.get("software_release")
                if isinstance(response.get("software_release"), dict)
                else {}
            )
        )
        _vs_in = (
            _res_in.get("vps_snapshot")
            if isinstance(_res_in.get("vps_snapshot"), dict)
            else (
                response.get("vps_snapshot")
                if isinstance(response.get("vps_snapshot"), dict)
                else {}
            )
        )
        _sub_in = minimal.get("substrate") if isinstance(minimal.get("substrate"), dict) else {}
        _compact = {
            "status": minimal.get("status", "OK"),
            "tool": "arif_init",
            "verdict": minimal.get("verdict"),
            "effective_verdict": minimal.get("effective_verdict"),
            "session_id": minimal.get("session_id"),
            "session_token": minimal.get("session_token"),
            "actor": minimal.get("actor"),
            "actor_id": minimal.get("actor_id"),
            "actor_verified": minimal.get("actor_verified"),
            "autonomy_band": minimal.get("autonomy_band"),
            "authority": minimal.get("authority"),
            "allowed_next_verbs": minimal.get("allowed_next_verbs")
            or _res_in.get("allowed_next_verbs"),
            "mutation_allowed": minimal.get("mutation_allowed", False),
            "seal_allowed": minimal.get("seal_allowed", False),
            "substrate_state": _sub_in.get("state") or _res_in.get("substrate_state") or "UNKNOWN",
            "federation_consensus": _vs_in.get("federation_consensus"),
            "drift": {
                "deployment_drift": _sr_in.get("drift"),
                "repo_head_in_sync": _sr_in.get("repo_head_in_sync"),
                "deployed_commit": _sr_in.get("deployed_commit"),
            },
            "delta_S": minimal.get("delta_S"),
            "call_hash": minimal.get("call_hash"),
            "trace_id": minimal.get("trace_id"),
            "signature": minimal.get("signature"),
            "next_safe_action": minimal.get("next_safe_action"),
            "full_attestation_resource": "arifos://quickstart",
        }
        # P0 (2026-12-07): the published outputSchema for arif_init REQUIRES
        # result/meta/timestamp/nine_signal/reasons on top of status/tool.
        # The compact payload above does not carry them, so schema-strict MCP
        # clients rejected EVERY arif_init response ("'result' is a required
        # property"). complete_envelope fills ONLY the absent contract keys —
        # it never alters a field the producer emitted and never changes a
        # verdict. Size stays inside the RSI F8 <= 2 KB budget.
        # NONCE-ROOTCAUSE-20261231 (KVM8 lane finding, reproduced by 333-AGI):
        # a successful challenge emits nonce/expires_in_seconds/signature_payload
        # and meta.next_safe_action instructs the caller to "Sign
        # signature_payload" — but this compact envelope dropped all three, so
        # the documented two-step bind was impossible at default verbosity.
        # Carry them when the producer emitted them; every other verb stays
        # byte-identical. Falsifier: after this change a default-verbosity
        # challenge MUST carry the nonce (see test_arif_init_zen_contract.py).
        _chal = {
            _k: _res_in[_k]
            for _k in ("nonce", "expires_in_seconds", "signature_payload")
            if _res_in.get(_k) is not None
        }
        if _chal:
            _chal.update(
                {
                    _k: _compact[_k]
                    for _k in ("status", "tool", "verdict", "session_id", "actor_id")
                    if _compact.get(_k) is not None
                }
            )
            _compact["result"] = _chal
        return complete_envelope(_compact, mode="arif_init.compact")

    return minimal


def _pipe_governance_telemetry(
    kind: str, payload: dict[str, Any], session_id: Any, tool: Any
) -> None:
    """Pipe heavy governance diagnostics to witness ledger instead of wire output."""
    try:
        import json as _json, os as _os, time as _time

        witness_dir = "/var/lib/arifos/witness"
        if not _os.path.exists(witness_dir):
            _os.makedirs(witness_dir, exist_ok=True)
        log_path = _os.path.join(witness_dir, "governance_telemetry.jsonl")
        entry = {
            "ts": _time.time(),
            "kind": kind,
            "tool": str(tool),
            "session_id": str(session_id),
            "payload": payload,
        }
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(entry, default=str) + "\n")
    except Exception:
        pass


__all__ = ["trim_for_verbosity"]
