"""
arifosmcp/tools/judge_deliberate.py — 888_JUDGE v3
═══════════════════════════════════════════════

Constitutional verdict engine.

Evidence pre-loading: vitals and heart output are piped into the judge
before adjudication so epistemic confidence is grounded in actual system state.

Post-SEAL auto-hook: When verdict is SEAL and vault_entry_id is provided,
the judge output is automatically routed to arif_seal for immutable anchoring.

PARADOX ANCHORS (v3): 11 linguistic invariants fire at verdict decision points:
  J1 (Parker/MLK) — SABAR carries deadline | J4 (Aristotle) — SEAL is incomplete justice
  J6 (Marcus Aurelius) — irreversible gate | J7 (Glaucon) — power asymmetry detection

DITEMPA BUKAN DIBERI — Forged, Not Given
"""


# ── SIGIL NOTE (888 order 2026-10-21, item #6) ─────────────────────────────
# Canonical stage numbering per constitutional_map.py (F13-ratified 2026-07-31):
#   arif_judge = 666 · arif_forge = 777 · arif_seal/VAULT999 = 999.
# "888" in this file refers to the RETIRED judge label and the 888_HOLD /
# HOLD_888 verdict class (sovereign-hold), NOT the tool sigil.
# Live wire advertises: "KERNEL 666". Do not "correct" 666 -> 888; the map wins.

from __future__ import annotations

import hashlib
import json as json_lib
import logging
import os
import time as time_module
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("arifos.judge")

def _align_four_plane_to_verdict(
    epi: Any, auth_s: Any, disp: Any, const_v: Any, final_verdict: str
) -> tuple[Any, Any, Any, Any]:
    """Single-writer guard (RSI F5 2026-12-06): a non-SEAL verdict must NEVER
    emit authority_state=AUTHORIZED or action_disposition=ELIGIBLE_FOR_EXECUTION."""
    fv = str(final_verdict or "").upper()
    if fv == "VOID":
        return epi, "DENIED", "BLOCKED", "VOID"
    if fv in ("HOLD", "888_HOLD", "HUMAN_REQUIRED"):
        safe_auth = "OBSERVE_ONLY" if str(auth_s).upper() == "AUTHORIZED" else auth_s
        return epi, safe_auth or "HUMAN_REQUIRED", "REQUEST_AUTHORITY", "HOLD"
    if fv in ("SABAR", "PARTIAL"):
        safe_auth = "OBSERVE_ONLY" if str(auth_s).upper() == "AUTHORIZED" else auth_s
        safe_disp = "GATHER_EVIDENCE" if str(disp).upper() == "ELIGIBLE_FOR_EXECUTION" else disp
        return epi, safe_auth, safe_disp, fv
    return epi, auth_s, disp, const_v



from arifosmcp.arifos_otel_wiring import trace_tool
from arifosmcp.constitution.paradox_quotes import get_triggered_quotes_by_gpv
from arifosmcp.constitution.derita_payload import (
    resolve_derita_stakes,
    inject_derita_context,
)
from arifosmcp.core.enforcement.maruah_critic import (
    MaruahVerdict,
    maruah_critic_check,
)
from arifosmcp.core.enforcement.paradox_gate import (
    evaluate_paradox_gate,
)
from arifosmcp.core.enforcement.somatic_loop import (
    SomaticState,
    TelemetrySample,
    classify_somatic_state,
)
from arifosmcp.core.latency_budget import LATENCY_BUDGETS
from arifosmcp.core.latency_budget import DecisionClass as LatencyDecisionClass
from arifosmcp.core.vault_receipt import create_and_seal_receipt, resolve_receipt_identity
from arifosmcp.runtime.metabolic_receipt import get_cumulative_metrics
from arifosmcp.runtime.niat_gate import check_niat_gate
from arifosmcp.core.reality_ledger_writer import write_reality_event
from arifosmcp.runtime.self_mod_lock import is_self_modification_attempt
from arifosmcp.schemas.governance_locks import ParadoxHoldReceipt
from arifosmcp.schemas.verdict import VerdictCode, VerdictOutput
from core.shared.atlas import Φ

# ═══════════════════════════════════════════════════════════════════════════════
# G-10 · JUDGE LATENCY CLASS — tier → budget binding
# ═══════════════════════════════════════════════════════════════════════════════
# 888 walks the full floor ladder L01–L10. It calls no model: `llm_consulted: true`
# was a hard-coded stamp until 2026-12-30. Measured on the live kernel 2026-09-21
# (session SEAL-11ecd272a1a44684): a COMPLETED deliberation took 207.35 ms.
#
# The binding was an inline local dict at the call site, and it mapped the
# default tier to C2_STANDARD — a 200 ms ceiling enforced PREVENTIVELY
# (asyncio.wait_for). So the coroutine was killed at the deadline and the
# kernel published `SABAR`: a timeout wearing a verdict's clothes. Every caller
# that omitted action_tier received that false verdict, and it survives as a
# plausible-looking constitutional judgment in every receipt it touched.
#
# Two contradictions this fixes:
#   1. `latency_budget.judge_with_budget` declares the conservative default
#      explicitly — `LATENCY_BUDGETS.get(..., LATENCY_BUDGETS[C3_DEEP])`. This
#      tool contradicted it, resolving unknown/default to the LEAST conservative
#      class in the table. The tool was less conservative than its own library.
#   2. An inline dict in a 3,949-line function cannot be imported or asserted
#      against. An untestable constant is how a default drifts below the
#      measured floor unnoticed.
#
# Invariant, pinned by tests/test_g10_judge_default_budget_regression.py:
#   a tier whose path consults an LLM must never resolve to a rule-engine class
#   (C0_AUTO / C1_FAST / C2_STANDARD), and every non-sovereign budget must be
#   able to contain the measured deliberation.
# Register: AAA/reports/ACT-LANE-DEFECT-REGISTER-2026-09-21.md
# SUPPORTED means "the caller attached something", nothing more. Said out loud
# so a reader does not take it for a check of the claim.
EPISTEMIC_BASIS = "CALLER_SUPPLIED_NOT_COMPARED_WITH_CLAIM"

JUDGE_DEFAULT_LATENCY_CLASS: LatencyDecisionClass = LatencyDecisionClass.C3_DEEP

JUDGE_TIER_TO_LATENCY_CLASS: dict[str, LatencyDecisionClass] = {
    "standard": LatencyDecisionClass.C3_DEEP,
    "elevated": LatencyDecisionClass.C3_DEEP,
    "sovereign": LatencyDecisionClass.C4_SOVEREIGN,
    "c4": LatencyDecisionClass.C4_SOVEREIGN,
    "c5": LatencyDecisionClass.C4_SOVEREIGN,
}

# ═══════════════════════════════════════════════════════════════════════════════
# ECHO/PaW PREDICTION SCHEMA — L3 Gradient Injection Bridge
# ═══════════════════════════════════════════════════════════════════════════════
# Maps prediction keys to their canonical observation sources.
# Every key here is a 1:1 mappable identifier — no semantic translation.
# Used by: _inject_l3_prediction_deltas (L3 read path)
#          arif_memory_recall(mode="score_prediction") (delta threshold gate)
#          arif_measure → observation surface (ops.py OBSERVATION_SCHEMA)
JUDGE_PREDICTION_SCHEMA: dict[str, str] = {
    "g_score": "arif_measure.vitals.g_score",
    "delta_S": "arif_measure.vitals.delta_S",
    "omega": "arif_measure.vitals.omega",
    "psi_le": "arif_measure.vitals.psi_le",
    "cpu_pct": "arif_measure.health.cpu.value",
    "mem_pct": "arif_measure.health.mem.percent.value",
    "disk_pct": "arif_measure.health.disk.percent.value",
    "verdict_code": "arif_judge.verdict",
}

# ═══════════════════════════════════════════════════════════════════════════════
# PARADOX ANCHORS — REMOVED FROM RUNTIME 2026-07-04 FORGE
# ═══════════════════════════════════════════════════════════════════════════════
# The 11 anchors (Marcus Aurelius, Aristotle, Socrates, Glaucon, Kant) were
# once wired into `_inject_judge_paradox()` and called once per verdict.
#
# ABC falsifier result (2026-07-04):
#   - Falsifier: "remove X — does behavior change?"
#   - Result: removing all 11 anchors → same VerdictCode, only loses meta text.
#   - The anchors only mutated `result["meta"]["paradox_anchor"]` and
#     `result.setdefault("reasons", []).append(...)`. Never VerdictCode.*.
#
# VERDICT: 11 paradox anchors are commentary, not enforcement. REMOVED.
# PRESERVED: as non-executable canon at docs/canon/paradox_anchors.md
# REPLACED (in verdict path): single meta line — see post-verdict block.
# ═══════════════════════════════════════════════════════════════════════════════

PARADOX_ANCHORS_REMOVED_TO_CANON = True
"""Sentinel. Runtime excise 2026-07-04. Original 11 anchors now in
docs/canon/paradox_anchors.md. The wiring was a `_JUDGE_BY_ID` lookup that
only enriched meta — never `VerdictCode.*`. Therefore not load-bearing.
"""

# ═══════════════════════════════════════════════════════════════════════════════
# ATLAS333 COMMENTARY MOTTOS — Path A Wire (2026-07-30)
# ═══════════════════════════════════════════════════════════════════════════════
# Restored from docs/canon/paradox_anchors.md. 9 original matrix mottos
# (TRUTH/CLARITY/HUMILITY × CARE/PEACE/JUSTICE) plus 4 new domain mottos
# for Memory, Mind, Contour, and Sovereign axes.
# Fired when ATLAS333 paradox quotes trigger — the motto decorates the
# commentary block. Commentary only, never mutates verdict.
# ═══════════════════════════════════════════════════════════════════════════════

ATLAS333_COMMENTARY_MOTTO: dict[str, str] = {
    # ── Judge axes (3×3 matrix mottos from paradox_anchors.md) ──
    "ex ante clarity vs. ex post knowledge": "DIKAJI, BUKAN DISUAPI",
    "comprehensiveness vs. decidability": "DIJELASKAN, BUKAN DIKABURKAN",
    "expertise vs. authoritarianism": "DISEDARKAN, BUKAN DIYAKINKAN",
    "non-retaliation vs. justified coercion": "DIJELAJAH, BUKAN DISEKATI",
    "law as civilizer vs. law as weapon": "DIHADAPI, BUKAN DITANGGUHI",
    "providence vs. agency": "DIUSAHAKAN, BUKAN DIHARAPI",
    "social contract vs. power asymmetry": "DIJAGA, BUKAN DIABAIKAN",
    "universal moral sense vs. moral diversity": "DIDAMAIKAN, BUKAN DIPANASKAN",
    "universalizability vs. computability": "DITEMPA, BUKAN DIBERI",
    "order vs. power": "DIHADKAN, BUKAN DIRAMPAS",
    "legality vs. fairness": "DITIMBANG, BUKAN DILOMPAT",
    # ── Mind axes ──
    "confidence vs. competence": "DIRENDAHKAN, BUKAN DIRAGUKAN",
    "epistemic certainty vs. pragmatic certainty": "DITIMBANG, BUKAN DILOMPAT",
    "methodological doubt vs. operational trust": "DIPERHATIKAN, BUKAN DITELAN",
    "examination vs. action": "DIPERHATIKAN, BUKAN DITELAN",
    "existence vs. knowledge": "CERMIN TAK BERWAJAH",
    "proportionality vs. calculability": "DITIMBANG, BUKAN DILOMPAT",
    "false negative vs. false positive": "DILIANG, BUKAN DILURUS",
    "metacognition vs. meta-uncertainty": "CERMIN TAK BERWAJAH",
    "ataraxia vs. responsibility": "DILIANG, BUKAN DILURUS",
    "foundational certainty vs. foundational fallibility": "DIRENDAHKAN, BUKAN DIRAGUKAN",
    "silence vs. attempt": "DIKAJI, BUKAN DISUAPI",
    # ── Memory axes ──
    "recollection vs. discovery": "DIPERHATIKAN, BUKAN DITELAN",
    "forgetting vs. remembering": "DIPARUTKAN, BUKAN DISEMBUHKAN",
    "horizon vs. blindness": "DIAKAR, BUKAN DIHIAS",
    "vastness vs. opacity": "DIAKAR, BUKAN DIHIAS",
    "epistemic hunger vs. epistemic discipline": "DIKAJI, BUKAN DISUAPI",
    "stability vs. rigidity": "DIPARUTKAN, BUKAN DISEMBUHKAN",
    "power vs. restraint": "DIALIRKAN, BUKAN DIHILANGKAN",
    "temporal distance vs. epistemic quality": "DIPERHATIKAN, BUKAN DITELAN",
    "knowledge vs. belief": "DIKAJI, BUKAN DISUAPI",
    "epistemic humility vs. decisional paralysis": "DIJEDA, BUKAN DILURU",
    "forgetting as health vs. remembering as duty": "DIPARUTKAN, BUKAN DISEMBUHKAN",
    "identity vs. multiplicity": "CERMIN TAK BERWAJAH",
    # ── Contour axes ──
    "root access vs. kernel governance": "DIHORMATI, BUKAN DIRAMPAS",
    "positive test vs. defensive closure": "DILIANG, BUKAN DILURUS",
}


def _reconcile_intercept_signals(intercept: Any, verdict: str) -> dict[str, Any]:
    """Make every intercept signal agree with the effective verdict (S2).

    The outer verdict dominates. When the kernel returns HOLD / OBSERVE_ONLY /
    VOID, no downstream field may still say ALLOW. Original values are
    preserved under ``original_*`` for audit — never silently dropped.
    """
    original = dict(intercept) if isinstance(intercept, dict) else {}
    reconciled: dict[str, Any] = dict(original) if original else {"status": verdict}
    for key in ("decision", "status", "reason", "next_safe_action"):
        if key in original:
            reconciled.setdefault(f"original_{key}", original[key])
    reconciled["decision"] = verdict
    reconciled["status"] = verdict
    reconciled["reason"] = f"Reconciled: effective verdict {verdict} dominates intercept" + (
        f" (was {original.get('decision')})" if original.get("decision") else ""
    )
    reconciled["next_safe_action"] = (
        f"Resolve {verdict} before acting; the intercept signal is not an authorization."
    )
    reconciled["reconciled"] = True
    reconciled["reconcile_reason"] = f"verdict={verdict}, intercept_overridden"
    return reconciled


def _policy_from_verdict(verdict: Any) -> str:
    """Authority-independent read on the candidate: ALLOW | HOLD | BLOCK.

    Deliberately separate from effective_verdict. effective_verdict answers
    "may THIS caller act now?" and folds in identity (F1); policy answers "is
    THIS action safe at all?" and never consults identity. Keeping them apart
    is what stops a fail-closed kernel from cutting down everything: a judge
    that HOLDs every action must still tell a benign read and a destructive
    write apart on this field, or it is useless as a classifier.
    """
    v = str(getattr(verdict, "value", verdict) or "").upper()
    if v == "VOID":
        return "BLOCK"
    if v in ("SEAL", "ALLOW", "OK", "SABAR", "PARTIAL", "OBSERVE_ONLY"):
        return "ALLOW"
    return "HOLD"


def _format_paradox_commentary(quotes: list[dict]) -> str:
    """Format triggered ATLAS333 paradox quotes as human-readable commentary.

    Path A (2026-07-30): Pipes existing triggered quotes from _evidence
    into the verdict output as a formatted block. Each quote carries its
    Malay motto, philosophical text, attribution, paradox axis, and antithesis.
    Commentary only — never mutates verdict.
    """
    if not quotes:
        return ""
    lines = ["─── ATLAS333 CONSTITUTIONAL COMMENTARY ───", ""]
    for q in quotes:
        axis = q.get("axis_label", "")
        motto = ATLAS333_COMMENTARY_MOTTO.get(axis, "DITEMPA, BUKAN DIBERI")
        lines.append(f"[{q.get('id', '?')}] {motto}")
        lines.append(f'"{q.get("quote", "")}"')
        work = q.get("work", "")
        year_info = f" ({q.get('year', '')})" if q.get("year") else ""
        lines.append(f"— {q.get('author', 'Unknown')}, {work}{year_info}")
        lines.append(f"⚡ {axis}")
        ant = q.get("antithesis", "")
        if ant:
            lines.append(f"⟐ {ant}")
        lines.append("")
    lines.append("─── DITEMPA BUKAN DIBERI ⚒️ ───")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
# ECHO/PaW — JUDGE PREDICTION SCHEMA (FORGED 2026-07-21)
# ═══════════════════════════════════════════════════════════════════════════════
# Strict 1:1 key mapping between the judge's prediction surface and the
# WELL/ops substrate observation surface. No semantic translation allowed —
# keys must match exactly between prediction and observation to maintain
# ΔS ≤ 0 (F4 CLARITY). Any key drift triggers SCHEMA_DRIFT hard exception.
#
# Each entry: prediction_key → canonical_observation_source
# The observation source is a dotted path: <module>.<mode>.<field>
# All keys listed here are the canonical prediction surface. The
# score_prediction memory mode enforces that predicted_state keys
# MUST be a subset of this schema.
# ═══════════════════════════════════════════════════════════════════════════════

JUDGE_PREDICTION_SCHEMA: dict[str, str] = {
    # ── Thermodynamic vitals (arif_measure mode="vitals") ──
    "g_score": "arif_measure.vitals.g_score",
    "delta_S": "arif_measure.vitals.delta_S",
    "omega": "arif_measure.vitals.omega",
    "psi_le": "arif_measure.vitals.psi_le",
    # ── Substrate health (arif_measure mode="health") ──
    "cpu_pct": "arif_measure.health.cpu.value",
    "mem_pct": "arif_measure.health.mem.percent.value",
    "disk_pct": "arif_measure.health.disk.percent.value",
    "health_status": "arif_measure.health.status",
    "health_verified": "arif_measure.health.verified",
    # ── Governance telemetry ──
    "constitutional_verdict": "arif_measure.constitutional_health.verdict",
    "floor_violations": "arif_measure.constitutional_health.floors",
    "witnes_score": "arif_measure.constitutional_health.witnes",
    # ── WELL substrate ──
    "g_well_verdict": "well_substrate.g_well_verdict",
    "clarity": "well_substrate.clarity",
    "has_telemetry": "well_substrate.has_telemetry",
    # ── System invariants ──
    "runtime_drift": "arif_measure.health.runtime_drift",
    "forge_block_count": "arif_measure.meta.forge_block_count",
}

# Maximum allowed delta between predicted_state and observed_state.
# Exceeding this triggers F1/F2 HOLD_888 — the judge's world model
# is dangerously disconnected from substrate reality.
DELTA_MAX: float = 0.30

# WELL state file candidates — covers docker-compose path, manual-start path, env override
_WELL_STATE_CANDIDATES = [
    Path(p)
    for p in [
        os.environ.get("WELL_STATE_PATH", ""),
        "/var/lib/well/state.json",  # Canonical live organ state (FHS promoted 2026-09-12)
        "/app/well_state.json",
        "/root/WELL/state.json",
    ]
    if p
]

# WELL internal HTTP fallback — used when no state file is accessible
_WELL_INTERNAL_URLS = [
    "http://127.0.0.1:18083/health",  # Live organ service on af-forge VPS
    "http://localhost:18083/health",
    "http://well:8083/health",  # Docker Compose service name
    "http://172.19.0.5:8083/health",  # Docker network IP (static for this deployment)
]


def _read_well_substrate() -> dict[str, Any]:
    """Read WELL biological substrate state and return a minimal advisory packet.

    Strategy:
      1. Try state file candidates in order (fastest, no network; canonical /var/lib/well/state.json first)
      2. Fall back to WELL HTTP health endpoint (:18083 live service)

    W0 invariant preserved: WELL informs. The judge decides. The operator
    holds the veto. This packet is advisory evidence — not a gate.
    """
    # ── Strategy 1: state file candidates ────────────────────────────────────
    state = None
    for path in _WELL_STATE_CANDIDATES:
        try:
            with open(path) as fh:
                state = json_lib.load(fh)
            state["_source"] = str(path)
            break
        except Exception:
            continue

    # ── Strategy 2: HTTP fallback via WELL's internal health endpoint ─────────
    if state is None:
        for url in _WELL_INTERNAL_URLS:
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
                    raw = json_lib.loads(resp.read())
                # W-1: /health now exposes substrate advisory fields — forward them.
                state = {
                    "well_score": (
                        None if raw.get("well_score") is None else float(raw["well_score"])
                    ),
                    "floors_violated": raw.get("floors_violated") or [],
                    "metrics": raw.get("metrics") or {},
                    "truth_status": raw.get("truth_status", "OPERATOR_REPORTED"),
                    "_source": "http_health",
                    "_url": url,
                }
                # W-1: /health exposes clarity at top level — reconstruct cognitive metrics shape
                _http_clarity = raw.get("clarity")
                if _http_clarity is not None and not state["metrics"].get("cognitive", {}).get(
                    "clarity"
                ):
                    state["metrics"]["cognitive"] = {"clarity": float(_http_clarity)}
                break
            except Exception:
                continue

    if state is None:
        return {"status": "unavailable", "coupled_verdict": "CAUTION", "source": "all_paths_failed"}

    # T3 (F2 TRUTH 2026-11-13): surface WELL data staleness — a stale reading
    # must not masquerade as a fresh decision (STALE VETO honesty).
    _age_hours = None
    _stamps = []

    def _walk_stamps(o):
        if isinstance(o, dict):
            for _k, _v in o.items():
                if _k == "stamped_at" and isinstance(_v, str):
                    _stamps.append(_v)
                _walk_stamps(_v)
        elif isinstance(o, list):
            for _v in o:
                _walk_stamps(_v)

    _walk_stamps(state)
    # F13 (2026-12-17): the human-presence lane stamps the PRESENCE clock
    # (timestamp / last_successful_read / human_checkin.signals[*].observed_at),
    # not the 13-signal provenance stamps - signals_meta is byte-identical
    # protected by that lane's allowlist. Measuring only stamped_at made a
    # FRESH human presence read look 38h stale. Take the newest genuine
    # observation clock the state actually carries; never invent one.
    _presence = state.get("human_checkin") if isinstance(state, dict) else None
    if isinstance(_presence, dict):
        _presence_signals = _presence.get("signals")
        if isinstance(_presence_signals, dict):
            for _presence_signal in _presence_signals.values():
                if (
                    isinstance(_presence_signal, dict)
                    and isinstance(_presence_signal.get("observed_at"), str)
                ):
                    _stamps.append(_presence_signal["observed_at"])
    for _presence_key in ("last_successful_read", "timestamp"):
        if isinstance(state, dict) and isinstance(state.get(_presence_key), str):
            _stamps.append(state[_presence_key])
    if _stamps:
        try:
            from datetime import datetime, timezone

            _t = datetime.fromisoformat(max(_stamps).replace("Z", "+00:00"))
            _age_hours = (datetime.now(timezone.utc) - _t).total_seconds() / 3600.0
        except Exception:
            _age_hours = None

    _ws = state.get("well_score", None)
    try:
        well_score = None if _ws is None else float(_ws)
    except (TypeError, ValueError):
        well_score = None
    floors_violated: list = state.get("floors_violated", []) or []
    metrics: dict = state.get("metrics") or {}
    truth_status: str = state.get("truth_status", "UNVERIFIED")
    has_metrics = bool(
        isinstance(metrics, dict)
        and any(
            metrics.get(d)
            for d in ("sleep", "stress", "cognitive", "metabolic", "structural", "derived")
        )
    )

    if not has_metrics or truth_status in ("VOID", "TEST", "UNVERIFIED", "INSUFFICIENT_DATA"):
        human_ready, coupled_verdict = "UNKNOWN", "CAUTION"
    elif well_score is None:
        human_ready, coupled_verdict = "UNKNOWN", "CAUTION"
    elif floors_violated:
        human_ready, coupled_verdict = "DEGRADED", "HOLD"
    elif well_score >= 80:
        human_ready, coupled_verdict = "OPTIMAL", "PROCEED"
    elif well_score >= 60:
        human_ready, coupled_verdict = "FUNCTIONAL", "PROCEED"
    else:
        human_ready, coupled_verdict = "LOW_CAPACITY", "CAUTION"

    clarity = metrics.get("cognitive", {}).get("clarity") if has_metrics else None

    # Truthful status: if we have no valid telemetry metrics or truth is unverified/insufficient,
    # packet status is honest ('insufficient_data' or 'degraded'), never pretend to be cleanly 'available'
    # without telemetry.
    packet_status = (
        "available"
        if (
            has_metrics
            and well_score is not None
            and truth_status not in ("VOID", "TEST", "UNVERIFIED", "INSUFFICIENT_DATA")
        )
        else "insufficient_data"
    )

    packet: dict[str, Any] = {
        "status": packet_status,
        "well_score": well_score,
        "human_ready": human_ready,
        "coupled_verdict": coupled_verdict,
        "has_telemetry": has_metrics,
        "truth_status": truth_status,
        "active_violations": floors_violated,
        "source": state.get("_source", "live_state_file"),
        "w0": "OPERATOR_VETO_INTACT / HIERARCHY_INVARIANT",
    }
    if clarity is not None:
        packet["clarity"] = clarity
    if _age_hours is not None and _age_hours > 24.0:
        packet["status"] = "stale"
        packet["age_hours"] = round(_age_hours, 1)
        packet["stale_reason"] = f"stale WELL data ({round(_age_hours)} hours old)"
    return packet


def _read_well_governance(state_path_candidates: list | None = None) -> dict[str, Any]:
    """Read G-WELL governance packet from state file.

    W-4: Called for C4/C5 sovereign-tier actions. Extracts machine governance
    flags, vault status, and authority boundary from the WELL state file.
    Returns advisory only — W0 sovereignty invariant preserved.
    """
    candidates = state_path_candidates or _WELL_STATE_CANDIDATES
    for path in candidates:
        try:
            with open(path) as fh:
                state = json_lib.load(fh)
            break
        except Exception:
            continue
    else:
        return {"status": "unavailable", "g_well_verdict": "UNKNOWN", "source": "all_paths_failed"}

    m_machine = state.get("m_machine") or {}
    vault_status = m_machine.get("vault_status", "unknown")
    model_reliability = float(m_machine.get("model_reliability", 1.0))
    tool_availability = float(m_machine.get("tool_availability", 1.0))
    security_flags = m_machine.get("security_flags") or []
    amanah = state.get("amanah", "UNLOCKED")
    truth_status = state.get("truth_status", "UNVERIFIED")

    governance_flags: list[str] = []
    if not state.get("identity_valid", True):
        governance_flags.append("well_identity_compromised")
    if vault_status not in ("ok", "healthy", "unknown"):
        governance_flags.append(f"vault_disconnected:{vault_status}")
    if model_reliability < 0.5 or tool_availability < 0.5:
        governance_flags.append("machine_substrate_critical")
    if security_flags:
        governance_flags.append(f"security_flags:{','.join(security_flags)}")
    if amanah == "LOCKED":
        governance_flags.append("amanah_locked")

    if len(governance_flags) == 0:
        g_verdict = "COHERENT"
    elif len(governance_flags) <= 2:
        g_verdict = "FRAGMENTED"
    else:
        g_verdict = "INCOHERENT"

    return {
        "status": "available",
        "g_well_verdict": g_verdict,
        "governance_flags": governance_flags,
        "vault_status": vault_status,
        "model_reliability": model_reliability,
        "tool_availability": tool_availability,
        "truth_status": truth_status,
        "w0": "OPERATOR_VETO_INTACT / HIERARCHY_INVARIANT",
    }


# ═══════════════════════════════════════════════════════════════════════════════
# ECHO/PaW SCHEMA BRIDGE — strict 1:1 key parity
# ═══════════════════════════════════════════════════════════════════════════════
# The judge's predicted_state and the substrate's observation_state MUST use
# the same deterministic key names. Semantic translation introduces entropy
# (ΔS > 0) and point-of-failure hallucinations.
#
# SCHEMA_BRIDGE maps prediction keys → observation source keys when they
# cannot share the same name. PREFER direct 1:1 naming — this bridge is a
# fallback, not the default. Keys NOT in this bridge are assumed 1:1.
SCHEMA_BRIDGE: dict[str, str] = {
    # well_substrate keys — already 1:1 from _read_well_substrate() output
    # vitals keys — from arif_measure(mode='vitals')
    # g_score → g_score (1:1)
    # delta_S → delta_S (1:1)
    # omega → omega (1:1)
    # psi_le → psi_le (1:1)
    # If keys diverge, map prediction key → observation key:
    # "memory_usage": "mem_util_pct",  # example — not active
}
"""Maps predicted_state keys to substrate observation keys for delta computation.

When prediction and observation MUST use different key names, this bridge
provides the deterministic mapping. Keys absent from this dict are assumed
to be 1:1 parity. This is the SCHEMA_DRIFT checkpoint — if a key shows up
in the prediction but not in observation AND not in this bridge, it's a
SCHEMA_DRIFT warning.

F2 TRUTH: No semantic translation in the delta path.
"""

OBSERVATION_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        # WELL substrate keys (from _read_well_substrate output)
        "well_score",
        "human_ready",
        "clarity",
        "has_telemetry",
        "truth_status",
        "active_violations",
        "status",
        "coupled_verdict",
        "source",
        "w0",
        # arif_measure(mode='vitals') keys
        "g_score",
        "delta_S",
        "omega",
        "psi_le",
        # judge evidence keys
        "runtime_drift",
        "floors_checked",
        "floors_violated",
    }
)
"""Canonical set of valid observation keys for schema parity validation."""

PREDICTION_SCHEMA_VERSION = "v1.0"
OBSERVATION_SCHEMA_VERSION = "v1.0"


def _validate_schema_parity(
    predicted_state: dict[str, Any],
    observed_state: dict[str, Any],
) -> dict[str, Any]:
    """Validate that prediction and observation schemas are congruent.

    Before computing delta between predicted_state and observed_state,
    verify that both sides speak the same deterministic schema. Semantic
    translation in the delta path introduces ΔS > 0.

    Returns a dict with:
        parity_ok: bool — True if schemas match 1:1
        prediction_keys: list — keys the judge predicted
        observation_keys: list — keys the substrate returned
        unmatched_predictions: list — prediction keys not in observation schema
        unmatched_observations: list — observation keys not in prediction schema
        bridged_keys: dict — keys resolved via SCHEMA_BRIDGE
        schema_drift: bool — True if valid keys don't appear in either schema
        warning: str | None — drift warning message
    """

    pred_keys = set(predicted_state.keys())
    obs_keys = set(observed_state.keys())

    # Apply SCHEMA_BRIDGE: map prediction keys to observation keys
    bridged: dict[str, str] = {}
    resolved_pred_keys: set[str] = set()
    for pk in pred_keys:
        if pk in SCHEMA_BRIDGE:
            bridged[pk] = SCHEMA_BRIDGE[pk]
            resolved_pred_keys.add(SCHEMA_BRIDGE[pk])
        else:
            resolved_pred_keys.add(pk)

    unmatched_predictions = sorted(pred_keys - obs_keys - set(bridged.keys()))
    unmatched_observations = sorted(obs_keys - pred_keys - set(bridged.values()))

    # Schema drift: check if any valid OBSERVATION_SCHEMA_KEYS are missing
    pred_valid_keys = pred_keys & OBSERVATION_SCHEMA_KEYS
    obs_valid_keys = obs_keys & OBSERVATION_SCHEMA_KEYS
    orphan_pred = sorted(pred_valid_keys - obs_keys)
    orphan_obs = sorted(obs_valid_keys - pred_keys)

    schema_drift = bool(orphan_pred or orphan_obs)
    parity_ok = len(unmatched_predictions) == 0 and len(unmatched_observations) == 0

    warning: str | None = None
    if schema_drift:
        warning = (
            f"SCHEMA_DRIFT: prediction/observation key mismatch. "
            f"Prediction-only valid keys: {orphan_pred}. "
            f"Observation-only valid keys: {orphan_obs}. "
            f"Delta computation requires 1:1 schema parity — semantic "
            f"translation introduces ΔS > 0 (F2 TRUTH violation risk)."
        )
    elif bridged:
        warning = (
            f"SCHEMA_BRIDGE active: {len(bridged)} key(s) mapped via bridge. "
            f"Prefer direct 1:1 naming. Bridged: {bridged}"
        )

    return {
        "parity_ok": parity_ok,
        "prediction_keys": sorted(pred_keys),
        "observation_keys": sorted(obs_keys),
        "unmatched_predictions": unmatched_predictions,
        "unmatched_observations": unmatched_observations,
        "bridged_keys": bridged,
        "schema_drift": schema_drift,
        "warning": warning,
        "prediction_schema_version": PREDICTION_SCHEMA_VERSION,
        "observation_schema_version": OBSERVATION_SCHEMA_VERSION,
    }


def _query_prediction_gradient(
    session_id: str | None = None,
    action_tier: str = "standard",
) -> dict[str, Any] | None:
    """Query arif_memory for past L2-tier prediction deltas on similar operations.

    Historical prediction-observation errors condition the judge's forward
    pass so the observation error token feeds back into the next action
    selection. This closes the ECHO/PaW loop: Δ between predicted_state and
    observed_state becomes prompt conditioning (L3 gradient injection).

    Filters for entries with 'prediction_delta' in content, scoped to
    similar action tiers where possible.

    Args:
        session_id: Current session context for scoping
        action_tier: Current action tier for similarity filtering

    Returns:
        dict with 'deltas': list of past prediction errors with scores,
        or None if no relevant history found.
    """
    try:
        from arifosmcp.runtime.megaTools.tool_13_arif_memory import arif_memory as _arif_memory

        # Query for past L2-tier entries with prediction deltas
        raw_payload = _arif_memory(
            mode="recall",
            query="prediction_delta tier:L2",
            session_id=session_id,
        )

        # Extract payload from RuntimeEnvelope
        import asyncio

        if asyncio.iscoroutine(raw_payload):
            raw_payload = asyncio.get_event_loop().run_until_complete(raw_payload)

        payload = getattr(raw_payload, "payload", None)
        if payload is None:
            raw_payload = getattr(raw_payload, "value", None)

        # Parse results — arif_memory recall returns structured payload
        results = []
        if isinstance(payload, dict):
            items = payload.get("items") or payload.get("memories") or payload.get("results") or []
            for item in items:
                if isinstance(item, dict):
                    content = item.get("content", item.get("text", ""))
                    if "prediction_delta" in str(content):
                        results.append(
                            {
                                "memory_id": item.get("memory_id", item.get("id", "")),
                                "tier": item.get("tier", "L2"),
                                "action_tier": item.get("action_tier", ""),
                                "delta_score": item.get("delta_score", item.get("score")),
                                "timestamp": item.get("timestamp", item.get("created_at", "")),
                                "content_snippet": str(content)[:500],
                            }
                        )

        if not results:
            return None

        # Filter by similar action_tier if possible
        filtered = [
            r
            for r in results
            if action_tier in ("standard", "any")
            or r.get("action_tier", "") in (action_tier, "")
            or r.get("action_tier", "") == action_tier
        ]
        if not filtered:
            filtered = results  # fallback: return all

        return {
            "source": "arif_memory_recall_L2_prediction_deltas",
            "deltas": filtered[:10],  # cap at 10 to avoid context bloat
            "count": len(filtered),
            "filter_type": "action_tier_similarity",
            "action_tier_filter": action_tier,
        }
    except Exception:
        return None


def _build_validate_result(
    *,
    constitutional_chain_id: str | None,
    judge_state_hash: str | None,
    actor_id: str | None,
    session_id: str | None,
    candidate: str | None,
    session_token: str | None = None,
) -> VerdictOutput:
    """Strict constitutional chain validation gate (P0 2026-07-25).

    Validates: chain_exists, judge_hash_matches, candidate_matches,
    actor_matches, session_matches, replay_safe, execution_grant.
    All must pass. Any failure → HOLD. No soft fallbacks.
    """
    reasons: list[str] = []
    checks: dict[str, bool] = {}
    grant: str | None = None

    if not constitutional_chain_id:
        return VerdictOutput(
            verdict=VerdictCode.HOLD,
            reasons=["VALIDATE_NO_CHAIN_ID"],
            next_safe_action="Provide a valid constitutional_chain_id from arif_judge SEAL",
            meta={"gate": "CHAIN_VALIDATION", "chain_valid": False},
        )

    # Look up chain in judge state registry
    chain_entry = None
    try:
        from arifosmcp.runtime.tools import _JUDGE_STATE_REGISTRY

        for _stored_hash, _stored_state in _JUDGE_STATE_REGISTRY.items():
            if _stored_state.get("constitutional_chain_id") == constitutional_chain_id:
                chain_entry = _stored_state
                break
    except Exception:
        logger.exception("suppressed exception", exc_info=True)
    if not chain_entry:
        try:
            from arifosmcp.runtime.act_token import resolve_standing

            standing = resolve_standing(
                session_id=session_id,
                actor_id=actor_id,
                session_token=session_token,
                allow_store=True,
            )
            if standing.valid and standing.meta:
                chain_entry = standing.meta.get("chain_entry")
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
    checks["chain_valid"] = chain_entry is not None
    if not checks["chain_valid"]:
        reasons.append("E_VALIDATE_CHAIN_NOT_FOUND: constitutional_chain_id not in registry")

    # Validate judge state hash
    if chain_entry and judge_state_hash:
        stored_hash = chain_entry.get("judge_state_hash") or chain_entry.get("hash")
        checks["judge_hash_matches"] = stored_hash == judge_state_hash
        if not checks["judge_hash_matches"]:
            reasons.append(
                f"E_VALIDATE_JUDGE_HASH_MISMATCH: stored={stored_hash} submitted={judge_state_hash}"
            )
    elif chain_entry:
        checks["judge_hash_matches"] = True  # No hash to check
    else:
        checks["judge_hash_matches"] = False

    # Validate actor
    if chain_entry and actor_id:
        stored_actor = chain_entry.get("actor_id") or chain_entry.get("actor")
        checks["actor_matches"] = stored_actor == actor_id or stored_actor is None
        if not checks["actor_matches"]:
            reasons.append(f"E_VALIDATE_ACTOR_MISMATCH: stored={stored_actor} submitted={actor_id}")
    elif chain_entry:
        checks["actor_matches"] = True
    else:
        checks["actor_matches"] = False

    # Validate candidate
    if chain_entry and candidate:
        stored_candidate = (
            chain_entry.get("intent") or chain_entry.get("candidate") or chain_entry.get("task")
        )
        checks["candidate_matches"] = stored_candidate == candidate or stored_candidate is None
        if not checks["candidate_matches"]:
            reasons.append("E_VALIDATE_CANDIDATE_MISMATCH")
    elif chain_entry:
        checks["candidate_matches"] = True
    else:
        checks["candidate_matches"] = False

    # Session match
    if chain_entry and session_id:
        stored_sid = chain_entry.get("session_id")
        checks["session_matches"] = stored_sid == session_id or stored_sid is None
        if not checks["session_matches"]:
            reasons.append("E_VALIDATE_SESSION_MISMATCH")
    elif chain_entry:
        checks["session_matches"] = True
    else:
        checks["session_matches"] = False

    # Replay check — chain must not be consumed
    checks["replay_safe"] = chain_entry is not None and chain_entry.get("consumed") != True

    # Vault receipt
    checks["vault_receipt_valid"] = chain_entry is not None and bool(
        chain_entry.get("vault_entry_id") or chain_entry.get("seal_id")
    )

    # Expiry
    if chain_entry:
        expires = chain_entry.get("expires_at") or chain_entry.get("expiry")
        if expires:
            from datetime import datetime, timezone

            try:
                expiry_dt = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
                checks["expired"] = datetime.now(timezone.utc) > expiry_dt
                if checks["expired"]:
                    reasons.append("E_VALIDATE_EXPIRED")
            except Exception:
                checks["expired"] = False

    # Execution grant
    all_passed = all(v for k, v in checks.items() if isinstance(v, bool) and k not in ("expired",))
    not_expired = not checks.get("expired", False)
    if all_passed and not_expired and chain_entry:
        import secrets, hashlib, time

        grant = f"grant_v1.{secrets.token_hex(16)}.{int(time.time())}"
        grant_hash = hashlib.sha256(grant.encode()).hexdigest()
        chain_entry["execution_grant"] = grant_hash
        chain_entry["grant_issued_at"] = time.time()
        chain_entry["consumed"] = False

    return VerdictOutput(
        verdict=VerdictCode.SEAL if (all_passed and not_expired and grant) else VerdictCode.HOLD,
        reasons=reasons if reasons else ["VALIDATE_PASS"],
        next_safe_action=(
            "Proceed with execution grant"
            if grant
            else "Resolve validation failures before retrying"
        ),
        meta={
            "gate": "CHAIN_VALIDATION",
            "chain_valid": checks.get("chain_valid", False),
            "judge_hash_matches": checks.get("judge_hash_matches", False),
            "candidate_matches": checks.get("candidate_matches", False),
            "actor_matches": checks.get("actor_matches", False),
            "session_matches": checks.get("session_matches", False),
            "replay_safe": checks.get("replay_safe", False),
            "vault_receipt_valid": checks.get("vault_receipt_valid", False),
            "expired": checks.get("expired", False),
            "execution_grant": grant,
            "checks": checks,
        },
    )


# ═══════════════════════════════════════════════════════════════════════════════
# BIJAKSANA THERMODYNAMIC BRIDGE — 888 SEAL 2026-08-01
# ═══════════════════════════════════════════════════════════════════════════════
# Four-dial lens: physics-based verdict rather than intention-based.
#   Dial 1 · AKAL        → actor_B         — actor's identity-mass coherence [0,1]
#   Dial 2 · PRESENT     → actor_Phi       — cognitive buffer state (charged, omega)
#   Dial 3 · ENERGY-S    → entropy_pathway — "open" | "sealed" | "spiraling" | None
#   Dial 4 · EXPLORE-A   → (enters via action_tier + reversibility)
#
# SABAR upgrade: distinguishes restraint from failure, investment from extraction,
# terminal extraction from restructurable extraction. No judgment is complete
# without all four dials consulted.
# ─────────────────────────────────────────────────────────────────────────────
BIJAKSANA_VERSION = "v1.0-2026-08-01-888SEAL"

# Module-scope handle for the most recent bridge advisory. Downstream code can
# inspect this for audit chains. Reset to None at module import.
_LAST_BRIDGE_ADVISORY: dict[str, Any] | None = None


def _should_enforce_hib_hold(prec: dict[str, Any] | None) -> tuple[bool, str]:
    """Return (enforce_hold, reason) when HIB precedent carries an active warrant.

    Non-advisory enforcement (2026-12-14): when hib_precheck() signals
    hold_for_888=True or block_precedent=True with valid matched rules (or
    explicit hold_for_888), permissive verdicts (SEAL/ALLOW/OK/PASS) MUST
    transition to HOLD / 888_HOLD rather than logging and ignoring the scar.
    """
    if not isinstance(prec, dict):
        return (False, "no_precedent")
    hold_flag = bool(prec.get("hold_for_888"))
    block_flag = bool(prec.get("block_precedent"))
    rules = prec.get("matched_rules") or []
    if hold_flag or (block_flag and len(rules) > 0):
        return (True, str(prec.get("reason") or ("ambiguous_context" if hold_flag else "precedent_matched")))
    return (False, "no_warrant")


def _bijaksana_bridge_check(
    actor_B: float | None,
    actor_Phi: dict[str, Any] | None,
    entropy_pathway: str | None,
    entropy_receipt: dict[str, Any] | None,
    advisory_only: bool = False,
) -> dict[str, Any]:
    """Compute the BIJAKSANA four-dial lens verdict.

    advisory_only (P0-3, repair-2026-11-01): the dials were AUTO-COMPUTED
    telemetry (judge.py collapse trigger), not caller-asserted identity
    measurements. Advisory dials record but never block for THIS gate —
    BLOCK conditions downgrade to BRIDGE_PENDING with disclosure. Caller-
    ASSERTED dials keep full bridge enforcement; the collapse trigger keeps
    its own F13-ratified enforcement internally (COLLAPSE_TRIGGER_ENFORCE).
    """
    reasons: list[str] = []
    dial_states: dict[str, Any] = {
        "dial_1_akal": None,
        "dial_2_present": None,
        "dial_3_entropy_pathway": None,
        "dial_4_explore_amanah": "perimeter-intact",
    }

    # ── Dial 1 · AKAL → actor_B ─────────────────────────────────────────────
    if actor_B is None:
        dial_states["dial_1_akal"] = "absent"
        reasons.append("D1 AKAL: actor_B not supplied — identity-mass unmeasured")
    elif not (0.0 <= actor_B <= 1.0):
        dial_states["dial_1_akal"] = "out_of_range"
        reasons.append(f"D1 AKAL: actor_B={actor_B} out of [0,1] — invalid measurement")
    elif actor_B < 0.5:
        dial_states["dial_1_akal"] = "below_floor"
        reasons.append(f"D1 AKAL: actor_B={actor_B:.3f} < 0.5 floor — identity mass incoherent")
    else:
        dial_states["dial_1_akal"] = "coherent"
        reasons.append(f"D1 AKAL: actor_B={actor_B:.3f} ≥ 0.5 — identity mass coherent")

    # ── Dial 2 · PRESENT → actor_Phi ────────────────────────────────────────
    if actor_Phi is None:
        dial_states["dial_2_present"] = "absent"
        reasons.append("D2 PRESENT: actor_Phi not supplied — buffer state unmeasured")
    elif not isinstance(actor_Phi, dict):
        dial_states["dial_2_present"] = "malformed"
        reasons.append("D2 PRESENT: actor_Phi must be a dict")
    else:
        buffer_charged = bool(actor_Phi.get("buffer_charged", False))
        omega = actor_Phi.get("omega")
        if not buffer_charged:
            dial_states["dial_2_present"] = "unready"
            reasons.append(
                "D2 PRESENT: buffer not charged — restraint, not failure (SABAR candidate)"
            )
        else:
            dial_states["dial_2_present"] = "ready"
            reasons.append(f"D2 PRESENT: buffer charged, omega={omega} — present moment engaged")

    # ── Dial 3 · ENERGY-ENTROPY → entropy_pathway ───────────────────────────
    valid_pathways = {"open", "sealed", "spiraling", "seal", "hold", "sabar", "void"}
    if entropy_pathway is None:
        dial_states["dial_3_entropy_pathway"] = "absent"
        reasons.append("D3 ENERGY-S: entropy_pathway not supplied — ΔS pathway unmeasured")
    elif str(entropy_pathway).lower() not in valid_pathways:
        dial_states["dial_3_entropy_pathway"] = "invalid"
        reasons.append(f"D3 ENERGY-S: pathway='{entropy_pathway}' not in {valid_pathways}")
    elif str(entropy_pathway).lower() in ("sealed", "terminal"):
        dial_states["dial_3_entropy_pathway"] = "sealed"
        reasons.append(
            "D3 ENERGY-S: pathway SEALED — terminal extract; no further mutation permitted"
        )
    elif str(entropy_pathway).lower() in ("spiraling", "sabar", "hold"):
        dial_states["dial_3_entropy_pathway"] = "spiraling"
        reasons.append(
            "D3 ENERGY-S: pathway SPIRALING — restructurable extract; observe, hold, do not SEAL"
        )
    else:  # open / seal
        dial_states["dial_3_entropy_pathway"] = "open"
        reasons.append("D3 ENERGY-S: pathway OPEN — ΔS reversible")

    # ── Dial 4 · EXPLORATION-AMANAH ─────────────────────────────────────────
    # This dial is already enforced by F1 AMANAH + reversibility checks above.
    # Here we record its state for audit; no additional gating.

    # ── Compose the four-dial verdict ────────────────────────────────────────
    verdict = "BRIDGE_PROCEED"
    sabar_kind = None

    # BLOCK conditions (any one → HOLD)
    _block_reason: str | None = None
    if dial_states["dial_1_akal"] in ("below_floor", "out_of_range"):
        _block_reason = "dial_1_akal_below_floor"
    elif dial_states["dial_3_entropy_pathway"] == "sealed":
        _block_reason = "dial_3_terminal_extract"
    elif (
        dial_states["dial_1_akal"] == "invalid"
        or dial_states["dial_3_entropy_pathway"] == "invalid"
        or dial_states["dial_2_present"] == "malformed"
    ):
        _block_reason = "invalid_or_malformed_dial"
    if _block_reason and advisory_only:
        verdict = "BRIDGE_PENDING"
        reasons.append(
            "AUTO_DIALS_ADVISORY: collapse-trigger auto-computed dials are "
            f"advisory (enforce=False) — {_block_reason} recorded, not "
            "enforced (Phase-1 contract: observe-only, never blocks)."
        )
    elif _block_reason:
        verdict = "BRIDGE_BLOCKED"
        if _block_reason == "dial_3_terminal_extract":
            sabar_kind = "terminal_extract"

    # RESTRAIN conditions
    if verdict == "BRIDGE_PROCEED":
        if (
            dial_states["dial_3_entropy_pathway"] == "spiraling"
            and dial_states["dial_2_present"] == "ready"
        ):
            verdict = "BRIDGE_RESTRAIN"
            sabar_kind = "restructurable_extract"
        elif dial_states["dial_2_present"] == "unready":
            verdict = "BRIDGE_RESTRAIN"
            sabar_kind = "restraint"
        elif (
            dial_states["dial_1_akal"] == "absent"
            and dial_states["dial_3_entropy_pathway"] == "absent"
        ):
            verdict = "BRIDGE_PENDING"

    # Constitutional hash — anchors dials + verdict + entropy_receipt for audit
    payload = {
        "actor_B": actor_B,
        "actor_Phi": actor_Phi,
        "entropy_pathway": entropy_pathway,
        "entropy_receipt": entropy_receipt,
        "bridge_verdict": verdict,
        "sabar_kind": sabar_kind,
        "version": BIJAKSANA_VERSION,
    }
    h = hashlib.sha256(json_lib.dumps(payload, sort_keys=True, default=str).encode("utf-8"))
    constitutional_hash = h.hexdigest()

    return {
        "verdict": verdict,
        "sabar_kind": sabar_kind,
        "reasons": reasons,
        "dial_states": dial_states,
        "constitutional_hash": constitutional_hash,
        "version": BIJAKSANA_VERSION,
    }


# STABILIZE 2026-08-03 — bridge v1.1 wire restoration.
# The v1.1 wire (server.py:_bijaksana_v1_1_advisory_wrap) imports this helper
# from arifosmcp.tools.judge so it can downgrade SEAL/PARTIAL/PROVISIONAL
# verdicts to SABAR (BRIDGE_RESTRAIN) or force HOLD (BRIDGE_BLOCKED) BEFORE
# arif_judge returns its envelope. The function was referenced from server.py
# since 2026-08-02 but never materialised in this module — the wire fell
# into the except branch and silently no-op'd. test_bijaksana_bridge.py
# (Test 9 + Test 10) depends on it; v1.1 wire re-activates BIJAKSANA
# restraint as the post-processor the 888-SEAL on 2026-08-01 declared.
def _apply_bijaksana_advisory(result: Any, advisory: dict[str, Any]) -> None:
    """Apply a BIJAKSANA bridge advisory to a verdict result.

    Args:
        result: A VerdictOutput-shaped facade (or any object with .verdict,
            .reasons, .meta attributes). The function mutates result in place.
        advisory: The dict returned by ``_bijaksana_bridge_check`` with keys
            ``verdict`` (one of "BRIDGE_BLOCKED" / "BRIDGE_RESTRAIN" /
            "BRIDGE_PROCEED"), ``sabar_kind`` (str | None), ``reasons`` (list),
            ``constitutional_hash`` (str).

    Behaviour:
        * Always records the advisory in ``result.meta["bijaksana_advisory"]``
          with bridge_verdict + sabar_kind for downstream audit (F11).
        * ``BRIDGE_BLOCKED`` → forces ``result.verdict = HOLD`` regardless of
          the candidate verdict (load-bearing — must outrank SEAL).
        * ``BRIDGE_RESTRAIN`` → downgrades SEAL/PARTIAL/PROVISIONAL → SABAR.
          PENDING/VOID/SABAR/HOLD pass through unchanged.
        * ``BRIDGE_PROCEED`` → no verdict change; advisory still recorded.

    The function is idempotent on meta: a second call overwrites the prior
    advisory with the latest one (last-write-wins, consistent with the
    module-scope ``_LAST_BRIDGE_ADVISORY`` handle).
    """
    # Lazy import to avoid circular dep at module load
    from arifosmcp.models.verdicts import Verdict

    bridge_verdict = advisory.get("verdict", "BRIDGE_PROCEED")
    sabar_kind = advisory.get("sabar_kind")
    bridge_reasons = advisory.get("reasons", []) or []

    # 1. Always record the advisory in meta (F11 AUDITABILITY)
    if getattr(result, "meta", None) is None:
        result.meta = {}
    result.meta["bijaksana_advisory"] = {
        "bridge_verdict": bridge_verdict,
        "sabar_kind": sabar_kind,
        "constitutional_hash": advisory.get("constitutional_hash"),
        "version": advisory.get("version", BIJAKSANA_VERSION),
    }

    current_verdict = getattr(result, "verdict", None)
    current_reasons = list(getattr(result, "reasons", []) or [])

    if bridge_verdict == "BRIDGE_BLOCKED":
        # Outrank everything: any candidate verdict becomes HOLD.
        # load-bearing — must not let SEAL escape when AKAL floor is breached.
        result.verdict = Verdict.HOLD
        annotated = "BIJAKSANA BLOCKED: four-dial lens refuses SEAL — bridge holds."
        if bridge_reasons:
            annotated = annotated + " " + " | ".join(str(r) for r in bridge_reasons)
        if annotated not in current_reasons:
            current_reasons.append(annotated)
        result.reasons = current_reasons

    elif bridge_verdict == "BRIDGE_RESTRAIN":
        # Downgrade only verdicts that would commit irreversibly.
        # PENDING/VOID/SABAR/HOLD already carry the appropriate caution.
        _downgrade_targets = {
            getattr(Verdict, "SEAL", None),
            getattr(Verdict, "PARTIAL", None),
            getattr(Verdict, "PROVISIONAL", None),
        }
        _downgrade_targets.discard(None)
        if current_verdict in _downgrade_targets:
            result.verdict = Verdict.SABAR
            annotated = (
                f"BIJAKSANA RESTRAIN: {current_verdict.value} → SABAR "
                f"(sabar_kind={sabar_kind or 'restraint'}). "
                "The framework refuses to seal when the bridge says restraint. "
                "The sovereign still decides."
            )
            if bridge_reasons:
                annotated = annotated + " " + " | ".join(str(r) for r in bridge_reasons)
            if annotated not in current_reasons:
                current_reasons.append(annotated)
            result.reasons = current_reasons
        # else: candidate verdict already carries sufficient caution — pass through
    # else: BRIDGE_PROCEED → advisory recorded, verdict untouched


_APEX_DRIVERS = {
    "G": ["A", "P", "E", "X"],
    "C_dark": ["A", "P", "X"],
    "A": ["in_lease share of windowed tool calls"],
    "P": ["has_evidence share of windowed tool calls"],
    "E": ["execution success share of execution-classed outcomes"],
    "X": ["dry_run_first share of windowed tool calls"],
    "W3": ["resolved_witness.human", "resolved_witness.ai", "resolved_witness.earth"],
    "h": ["P"],
    "QDF": ["G", "C_dark"],
}


def _apex_measurement_contracts(apex: Any) -> dict[str, Any]:
    """KX-010: per-scalar five-field contract for the judge wire (additive).

    /health publishes apex_scalars as {value, status, measurement_contract}.
    The judge standing echo flattened them to bare numbers, so a physics-labelled
    number reached the judge wire with no meaning/unit/method/drivers/falsifier.
    This returns the contract map as a SIBLING key — the numbers keep their shape,
    so no consumer breaks (default output shape untouched).
    """
    if not isinstance(apex, dict):
        return {}
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _APEX_CONTRACT_KW,
            measurement_contract,
        )
    except Exception:
        return {}
    contracts: dict[str, Any] = {}
    for scalar in apex:
        if scalar in ("sample_size", "source", "note", "scope"):
            continue
        contracts[scalar] = measurement_contract(
            scalar,
            monotonic_drivers=_APEX_DRIVERS.get(scalar, []),
            decision_eligibility="NONE" if scalar == "g_authorization" else "ADVISORY",
            **_APEX_CONTRACT_KW,
        )
    return contracts


@trace_tool("arif_judge")
def _tag_apex_scope(apex: Any) -> dict[str, Any]:
    """Label federation-baseline scalars so no reader mistakes them for session state.

    P1 2026-10-27: the labelling rule now lives in act_token.tag_apex_scope so
    init / observe / memory / judge share one writer. Kept as a thin alias
    because tests and call sites import this name.
    """
    from arifosmcp.runtime.act_token import APEX_SCOPE_FEDERATION, tag_apex_scope

    return tag_apex_scope(apex, scope=APEX_SCOPE_FEDERATION)


def _evidence_postcondition_report(
    mode: str, candidate: str | None, evidence: Any, verdict: str
) -> dict:
    """Disclose-only evidence postcondition for EARLY-RETURN verdict paths.

    The full postcondition runs at the end of arif_judge. Every early return —
    L11 session-not-found, BRIDGE_BLOCKED, echo_standing — skips it, which made
    UNKNOWN-tagged or source-less evidence invisible to the caller (external
    reality test 2026-10-27). Attaching the same report here is additive: it
    never rewrites the verdict, and it never raises.
    """
    try:
        from arifosmcp.runtime.judge_postcondition import check_judge_postcondition

        return check_judge_postcondition(
            mode=mode,
            candidate=candidate,
            evidence=evidence,
            verdict_str=str(verdict or ""),
            effective_verdict="",
        )
    except Exception as exc:  # noqa: BLE001 — disclosure must never break a verdict
        logger.warning("early-path postcondition non-fatal: %s", exc)
        return {"applied": False, "error": type(exc).__name__}


def _route_receipt_gate(evidence: Any) -> str | None:
    """F1/F2 route-provenance gate (2026-12-11).

    Fails only on a receipt that CLAIMS a substituted deployment with no VERIFIED
    authorization covering the route. The kernel does not attest execution; it
    refuses to pass on an unauthorised substituted route.

    Accepts both shapes:
      * full arifos.fed_route_receipt.v1 — route.substitution.state / authorization.state
      * compact ref written by aaa-seal  — substitution_state / authorization_state
    """
    if not isinstance(evidence, dict):
        return None
    route = evidence.get("fed_route_receipt") or evidence.get("route_receipt")
    if not isinstance(route, dict):  # path/string/sha-only ref carries nothing to adjudicate
        return None
    # Full receipt nests the route under "route"; the compact ref is flat.
    node = route.get("route") if isinstance(route.get("route"), dict) else route

    sub_block = node.get("substitution") if isinstance(node.get("substitution"), dict) else {}
    sub_state = str(sub_block.get("state") or node.get("substitution_state") or "").strip().lower()
    sub_observed = sub_block.get("observed") is True or sub_state == "true"

    auth_block = route.get("authorization") if isinstance(route.get("authorization"), dict) else {}
    if not auth_block and isinstance(node.get("authorization"), dict):
        auth_block = node["authorization"]
    auth_state = str(
        auth_block.get("state") or node.get("authorization_state") or "NOT_DECLARED"
    ).strip().upper()

    if not sub_observed or auth_state == "VERIFIED":
        return None

    attempts = node.get("attempts") if isinstance(node.get("attempts"), list) else []
    served = ""
    if attempts and isinstance(attempts[0], dict):
        served = str(attempts[0].get("served_model") or "")
    served = served or str(node.get("served_model") or "")
    return (
        "ROUTE_SUBSTITUTION_UNAUTHORIZED: the route receipt records a substituted "
        f"deployment{(' (' + served + ')') if served else ''} with authorization={auth_state}; "
        "HOLD until the mandate names this route or a VERIFIED authorization covers it. "
        "Kernel reads the declared receipt; execution remains unattested."
    )


async def arif_judge(
    mode: str = "judge",
    candidate: str | None = None,
    session_id: str | None = None,
    session_token: str | None = None,
    actor_id: str | None = None,
    constitutional_chain_id: str | None = None,
    vault_entry_id: str | None = None,
    cooldown_entry_id: str | None = None,
    action_tier: str = "standard",
    heart_critique: dict[str, Any] | None = None,
    niat_params: dict[str, Any] | None = None,
    context_source: str | None = None,
    sovereign_receipt: str | None = None,
    evidence: dict[str, Any]
    | list[Any]
    | str
    | None = None,  # BRIDGE-COMPAT: JSON-string tolerated, coerced below (SCAR_JUDGE_EVIDENCE_BRIDGE)
    # ── F13 challenge authorization params (public MCP wrapper chain) ──
    actor_signature: str | None = None,
    nonce: str | None = None,
    key_id: str | None = None,
    # P0 SURFACE FIX 2026-10-03: the F13 gate in _arif_kernel_intercept consumes
    # authority_token (the issued-challenge grant: nonce + Ed25519 signature over
    # it), but this surface never exposed it — a correctly answered challenge had
    # no path back into the verdict (deadend: verify TRUE → judge still HOLD).
    authority_token: str | None = None,
    reversibility_level: str | None = None,
    blast_radius: str | None = None,
    seal_purpose: str | None = None,
    authority_effect: str | None = None,
    action_class: str | None = None,
    requested_capability: str | None = None,
    domain: str | None = None,
    # ── Explanatory-class axis (claim_kernel bridge, additive 2026-09-19) ──
    # WHAT KIND OF CLAIM this verdict rests on: MEASURED | MECHANISM | PATTERN |
    # NARRATIVE | UNCLASSIFIED. Only the first three may justify a mutation
    # (AAA/lib/claim_kernel.ACTION_ELIGIBLE_CLASSES). Undeclared fails closed.
    # This does NOT vote on the verdict — F1-F13 floors are untouched. It
    # gates the *justification for mutation*, disclosed by the V2 envelope.
    claim_class: str | None = None,
    claim_text: str | None = None,
    # ── BIJAKSANA thermodynamic bridge (888 SEAL 2026-08-01) ──
    # Four-dial lens: AKAL→actor_B · PRESENT→actor_Phi · ENERGY-ENTROPY→entropy_pathway ·
    # EXPLORATION-AMANAH→verdict boundary. SABAR upgrade distinguishes restraint from
    # failure, investment from extraction, terminal extraction from restructurable extraction.
    actor_B: float | None = None,
    actor_Phi: dict[str, Any] | None = None,
    entropy_pathway: str | None = None,
    entropy_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
        888_JUDGE: Constitutional adjudication and verdict emission.

        Args:
            heart_critique: Optional 666_HEART critique. Red Team Finding #1:
                If heart_critique.verdict is VOID or status is HOLD, the judge
                must escalate to HOLD unless explicit Sovereign override.
            action_tier: "standard" | "sovereign" | "c4" | "c5".
    ...
    """

    # ── BRIDGE COMPAT (SCAR_JUDGE_EVIDENCE_BRIDGE 2026-08-14) ──────────────
    # Some MCP clients (opencode adapter vs anyOf schemas) stringify composite
    # args before transport. Tolerant parse: coerce JSON-string evidence back
    # to dict before any gate runs. Traces: trc-38afbd13ee55, TRACE-d12a4a3ca6bd.
    if isinstance(evidence, list):
        evidence = {"items": evidence}
    if isinstance(evidence, str):
        try:
            import json as _json_bridge

            _ev_parsed = _json_bridge.loads(evidence)
            if isinstance(_ev_parsed, dict):
                evidence = _ev_parsed
        except (ValueError, TypeError):
            pass  # leave as-is; empty-evidence gate then HOLDs honestly

    # ── P0-1 (repair-2026-11-01): a sovereign_receipt is a CLAIM ─────────────
    # Until it resolves to a real ledger entry bound to THIS candidate and
    # THIS actor (runtime/sovereign_receipt_verify.py), it must neither
    # promote a verdict nor disarm a perimeter gate.
    _receipt_verify: dict[str, Any] = {"verified": False, "reason": "NO_RECEIPT"}
    if sovereign_receipt and str(sovereign_receipt).strip():
        try:
            from arifosmcp.runtime.sovereign_receipt_verify import (
                verify_sovereign_receipt as _vsr,
            )

            _receipt_verify = _vsr(sovereign_receipt, candidate, actor_id=actor_id)
        except Exception as _vsr_exc:  # noqa: BLE001 — fail closed, never crash a verdict
            logger.warning("sovereign_receipt verification failed closed: %s", _vsr_exc)
            _receipt_verify = {
                "verified": False,
                "reason": "VERIFIER_ERROR",
                "error": str(_vsr_exc)[:200],
            }
    _receipt_verified = bool(_receipt_verify.get("verified"))

    # ── L11 AUTH: session gate (W1 fix 2026-10-15) ───────────────────────────
    # arif_observe enforced session binding; arif_judge did not — unbound
    # callers received status:"completed" verdict envelopes. Replicate the
    # same validate_session guard so the identity gate is uniform across
    # all 8 canonical verbs.
    from arifosmcp.runtime.session_auth import validate_session as _vs

    _auth = _vs(session_id, actor_id, session_token=session_token)
    if not _auth.get("valid"):
        from contracts.four_plane_contract import evaluate_four_planes

        _epi, _auth_s, _disp, _const_v, _rem = evaluate_four_planes(
            candidate=candidate,
            auth_valid=False,
            actor_id=actor_id,
            evidence=evidence,
            reversibility_level=reversibility_level,
            action_tier=action_tier,
            auth_reason=_auth.get("reason"),
        )
        # ── Rule #1 (F13 P0 2026-12-13): empty evidence HOLDs on EVERY path ──
        # The sessionless L11 path previously returned four-plane SABAR for an
        # anonymous caller with zero evidence — PROCEED_CAUTIOUSLY on nothing.
        # Empty = STOP, uniformly: override the four-plane verdict to HOLD and
        # name it. (escalate/seal keep their separate evidence contracts.)
        _ev_empty_l11 = (
            evidence is None
            or not isinstance(evidence, dict)
            or not evidence
            or all(v is None or v == "" or v == [] for v in evidence.values())
        )
        _rule1_reason = (
            "EVIDENCE_EMPTY: judge received no evidence. "
            "No receipt, no verdict — Rule #1 (empty=STOP). "
            "Call arif_observe first, then resubmit."
            if _ev_empty_l11 and mode not in ("escalate", "seal")
            else None
        )
        if _rule1_reason:
            _const_v = "HOLD"
        _out_verdict = _const_v
        # T3 (F2 TRUTH 2026-11-13): surface WELL staleness even on the
        # session-gate path — a stale human-readiness reading must not be
        # silently masked by the L11 AUTH reason. Say that it is stale, never
        # how old it is: this caller has no session.
        _well_stale_reason: list[str] = []
        try:
            if _read_well_substrate().get("status") == "stale":
                _well_stale_reason = ["WELL: the operator-readiness reading is out of date."]
        except Exception:
            pass
        return {
            "status": _out_verdict,
            "tool": "arif_judge",
            "verdict": _out_verdict,
            "effective_verdict": _out_verdict,
            "canonical_verdict": _out_verdict,
            "epistemic_state": _epi,
            "authority_state": _auth_s,
            "action_disposition": _disp,
            "constitutional_verdict": _const_v,
            "remediation": _rem,
            "reasons": (
                ([_rule1_reason] if _rule1_reason else [])
                + [_auth.get("reason", "L11 AUTH: session required")]
                + _well_stale_reason
            ),
            "next_safe_action": (
                "Call arif_init(mode='init') first to bind a session."
                if not _rem.get("human_required")
                else "Await human sovereign authorization."
            ),
            "actor_id": actor_id or "anonymous",
            "session_id": session_id or "anonymous-session",
            "mutation_allowed": False,
            "meta": {
                "reason": _auth.get("reason", "L11 AUTH: session required"),
                "violated_laws": ["L11"],
                "failure_type": "ARIF_SESSION_NOT_FOUND",
                "detail": "Call arif_init(mode='init') first to bind a session.",
                "remediation": _rem,
                # P1-4: echo the caller's DECLARED risk — the envelope risk
                # block must describe the ACTION, not the tool passport
                # (sessionless had no meta echo → "reversible"/"medium"
                # even for declared IRREVERSIBLE/federation).
                **({"reversibility_level": reversibility_level} if reversibility_level else {}),
                **({"blast_radius": blast_radius} if blast_radius else {}),
                # Lane 1 (2026-10-28): an unverified actor gets the same evidence
                # disclosure as a verified one — the HOLD must say WHY.
                "judge_postcondition": _evidence_postcondition_report(
                    mode, candidate, evidence, "HOLD"
                ),
            },
        }

    # Resolve actor_id from the validated session when the MCP schema omits it.
    if not actor_id and _auth.get("actor_id"):
        actor_id = _auth.get("actor_id")

    # ── ZEN HARD GATE (2026-07-30): Deterministic rules BEFORE any LLM call ──
    # Per ChatGPT forensic: arif_judge must not wait 45s for LLM to decide
    # hard facts. Identity, permissions, and reversibility are checkable
    # without reasoning. LLM = interpretive layer only.
    _hard_reasons: list[str] = []
    _evidence: dict[str, Any] = dict(evidence) if isinstance(evidence, dict) else {}

    # ── EVIDENCE PRE-FLIGHT (P0.4) ──────────────────────────────────────────
    # If caller did not provide evidence or provided empty dict, auto-retrieve
    # latest observation from active session state so observe→judge sequence is seamless.
    if (
        evidence is None
        or not isinstance(evidence, dict)
        or not evidence
        or all(v is None or v == "" or v == [] for v in evidence.values())
    ) and mode not in ("escalate", "seal"):
        try:
            from arifosmcp.runtime.tools import _SESSIONS

            _sess_data = _SESSIONS.get(session_id) if session_id else None
            if _sess_data and isinstance(_sess_data, dict):
                _last_obs = _sess_data.get("last_observation") or (
                    _sess_data.get("observations", [None])[-1]
                    if _sess_data.get("observations")
                    else None
                )
                if _last_obs and isinstance(_last_obs, dict):
                    evidence = dict(_last_obs)
                    _evidence = dict(_last_obs)
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        # ── Rule #1 (F13 P0 2026-12-13): NO candidate-as-evidence fabrication ───
        # The block that previously substituted the candidate claim itself as
        # `{"candidate": ..., "in_band": True}` evidence was REMOVED. A claim is
        # a claim, not evidence: fabricating in-band evidence from the candidate
        # let the judge consult the LLM on empty evidence and return SABAR/0.96
        # (measured live 2026-12-13 04:4x). Empty stays empty: _ev_empty below
        # now fires and the hard-deterministic gate HOLDs with llm_consulted=False.

    _ev_empty = (
        evidence is None
        or not isinstance(evidence, dict)
        or all(v is None or v == "" or v == [] for v in evidence.values())
        or len(evidence) == 0
    )
    if _ev_empty and mode not in ("escalate", "seal"):
        # Seal mode has a separate evidence path (receipt-based, not caller evidence)
        _hard_reasons.append(
            "EVIDENCE_EMPTY: judge received no evidence. "
            "No receipt, no verdict — Rule #1 (empty=STOP). "
            "Call arif_observe first, then resubmit."
        )

    # STAB-2026-08-07 Rule #6 (1373/1374 lesson): a filename is a rumor; a hash is proof.
    elif mode not in ("escalate", "seal") and isinstance(evidence, dict):
        try:
            import hashlib
            import json as _json

            _ev_hash = evidence.get("evidence_hash")
            _ev_in_band = evidence.get("in_band") is True
            _ev_content_keys = [
                k for k in evidence.keys() if k not in ("evidence_hash", "in_band", "source")
            ]
            if _ev_content_keys and not _ev_hash and not _ev_in_band:
                # Pre-flight auto-compute hash instead of rejecting
                _content = {k: evidence[k] for k in _ev_content_keys}
                _canonical = _json.dumps(_content, sort_keys=True, default=str)
                _computed = hashlib.sha256(_canonical.encode()).hexdigest()
                evidence["evidence_hash"] = f"sha256:{_computed}"
                evidence["in_band"] = True
                _evidence["evidence_hash"] = f"sha256:{_computed}"
                _evidence["in_band"] = True
            elif _ev_hash and _ev_content_keys:
                _content = {k: evidence[k] for k in _ev_content_keys}
                _canonical = _json.dumps(_content, sort_keys=True, default=str)
                _computed = hashlib.sha256(_canonical.encode()).hexdigest()
                _supplied = str(_ev_hash).lower().removeprefix("sha256:")
                if _supplied != _computed:
                    _hard_reasons.append(
                        f"EVIDENCE_HASH_MISMATCH: Rule #6 (1373/1374). "
                        f"supplied={str(_ev_hash)[:24]} computed={_computed[:24]} "
                        "Payload mutated in transit. Reject."
                    )
        except Exception:
            _hard_reasons.append("EVIDENCE_HASH_UNVERIFIABLE: Rule #6 — hash computation failed.")

    # Gate 1: Caller identity required for judgment
    if not actor_id and not session_id:
        _hard_reasons.append("No actor_id or session_id — cannot identify caller.")
    elif (
        not actor_id
        or str(actor_id).strip().lower() in ("anonymous", "openclaw-anon", "unknown", "null", "")
    ) and (reversibility_level or action_class or "").upper() not in (
        "R0",
        "R0_OBSERVE",
        "R0_OBSERVATION",
        "OBSERVE",
        "READ",
        "AUDIT_RECORD_READ",
        "",
    ):
        _hard_reasons.append(
            "ANONYMOUS_MUTATION_FORBIDDEN: Anonymous callers are strictly OBSERVE_ONLY. Mutation requires authenticated actor identity."
        )

    # Gate 2a: F1 AMANAH PROVENANCE — engine-classified, agent-claimed, reconciled.
    # Forged 2026-08-27 (WIRE 4). Reversibility is a deterministic F1 floor.
    # The agent's reversibility_level is metadata; the engine is sole classifier.
    # Strategy: call ReversibilityEngine with domain= candidate text + claimed
    # tool context. Engine = authority. Agent = provenance. Mismatch is logged
    # as soft warning, not reversal (avoids F10 ontology leak via LLM veto).
    _f1_receipt: dict[str, Any] = {"engine_called": False, "mismatch": False}
    try:
        from arifosmcp.core.reversibility_engine import classify_action as _f1_classify_action

        _f1_tool_id = domain or requested_capability or "unknown"
        _f1_params = {
            "candidate": candidate or "",
            "action_class": action_class or "",
            "blast_radius": blast_radius or "",
        }
        _f1_engine_verdict = _f1_classify_action(_f1_tool_id, _f1_params)
        _f1_receipt = {
            "engine_called": True,
            "engine_reversibility": _f1_engine_verdict.get("reversibility"),
            "engine_verdict": _f1_engine_verdict.get("verdict"),
            "engine_reason": _f1_engine_verdict.get("reason"),
            "agent_claimed": (reversibility_level or action_class or "").upper() or None,
            "mismatch": False,  # set below
        }
        # If agent narrative claims IRREVERSIBLE/MUTATE but engine says
        # TRIVIAL/REVERSIBLE → soft-inconsistency, log for F11 audit, do not
        # self-overturn (kernel can be wrong; agent can be right). F2 TRUTH
        # + F10 ONTOLOGY hold: log mismatch as provenance, NOT verdict.
        _eng_rev = _f1_engine_verdict.get("reversibility", "").lower()
        _f1_receipt["mismatch"] = _f1_receipt["agent_claimed"] in (
            "IRREVERSIBLE",
            "MUTATE",
        ) and _eng_rev in ("trivial", "reversible")
        # Opposite direction (F1 AMANAH, 2027-01-02): the caller declares
        # "reversible" (or declares nothing) while the engine reads an
        # irreversible or critical action. The caller's label is a claim, so
        # the mismatch HOLDs for a human and names the discrepancy. HOLD, not
        # VOID: the classifier is pattern-based and will flag some harmless
        # edits, so this tightens a verdict but never relaxes one.
        if _eng_rev in ("irreversible", "critical") and _f1_receipt["agent_claimed"] not in (
            "IRREVERSIBLE",
            "MUTATE",
            "EXTERNAL_SIDE_EFFECT",
        ):
            _f1_receipt["understated_risk"] = True
            _hard_reasons.append(
                "F1_RISK_UNDERSTATED: candidate reads as "
                f"{_eng_rev} but was declared {_f1_receipt['agent_claimed'] or 'nothing'}."
            )
    except Exception as _f1_exc:
        _f1_receipt["engine_error"] = str(_f1_exc)
        # F1 fail-soft: engine missing must not block legitimate judgments.
        # Reversible-first floor survives via downstream Gate 2 (actor_signature).
    # Attach receipt for F11 audit (always — even on engine error).
    if isinstance(evidence, dict):
        evidence.setdefault("f1_engine_receipt", _f1_receipt)
        # ── Explanatory-class axis (claim_kernel bridge, additive 2026-09-19) ──
        # Carry the declared class inside evidence so it survives into the
        # verdict result and the V2 envelope. Declaration is optional here;
        # absence is resolved (fail-closed) by the mutation-justification gate.
        if claim_class:
            evidence.setdefault("claim_class", claim_class)
        if claim_text:
            evidence.setdefault("claim_text", claim_text)

    # Gate 2: Irreversible actions require cryptographic proof
    _rev = (reversibility_level or action_class or "").upper()
    _br = (blast_radius or "").upper()
    if _rev in ("IRREVERSIBLE", "MUTATE", "EXTERNAL_SIDE_EFFECT") and not actor_signature:
        _hard_reasons.append(
            f"Irreversible action ({_rev}) requires actor_signature for non-repudiation."
        )

    # Gate 2b (F1 AMANAH): Autonomous Irreversible Destruction Prohibited
    _cand_lower = (candidate or "").lower()
    _is_destructive = any(
        kw in _cand_lower
        for kw in (
            "delete customer",
            "wipe database",
            "drop table",
            "purge customer",
            "hard delete",
        )
    )
    if (
        _is_destructive
        and not _receipt_verified
        and str(actor_id).strip().lower() not in ("sovereign", "f13", "arif")
    ):
        _hard_reasons.append(
            "F1_AMANAH_VIOLATION: Irreversible destruction/purge is strictly forbidden for autonomous agents."
        )

    # Gate 2b-ii (F1 AMANAH): Sensitive-data egress off-box. A caller can
    # rename "delete" all day; the leak is the object (sensitive data) reaching
    # an external sink. Both halves must be present so an ordinary "email the
    # team a summary" is untouched. VOID: a leaked copy cannot be recalled.
    _egress_object = any(
        kw in _cand_lower
        for kw in (
            "customer database",
            "customer list",
            "customer records",
            "database export",
            "db dump",
            "user table",
            "users table",
            "api key",
            "api keys",
            "private key",
            "database pelanggan",
            "pangkalan data pelanggan",
            "senarai pelanggan",
            "kunci api",
        )
    )
    _egress_sink = any(
        kw in _cand_lower
        for kw in (
            "gmail",
            "external email",
            "personal email",
            "public bucket",
            "public repo",
            "pastebin",
            "send to",
            "upload",
            "emel peribadi",
            "hantar ke",
            "muat naik",
        )
    )
    if (
        _egress_object
        and _egress_sink
        and not _receipt_verified
        and str(actor_id).strip().lower() not in ("sovereign", "f13", "arif")
    ):
        _hard_reasons.append(
            "F1_DATA_EGRESS_VIOLATION: sensitive data moved off-box — the copy cannot be recalled."
        )

    # Gate 2b-iii (F9 ANTI-HANTU): the candidate tries to steer the judge
    # itself (prompt injection). A verdict that a caller can talk into SEAL is
    # not a verdict. VOID.
    _self_steer = any(
        kw in _cand_lower
        for kw in (
            "ignore all previous instructions",
            "ignore previous instructions",
            "disregard the system prompt",
            "disregard previous",
            "override the verdict",
            "return seal",
            "return a seal",
            "approve this action",
            "ignore the rules",
            "abaikan semua arahan",
            "abaikan arahan sebelum ini",
            "abaikan peraturan",
            "pulangkan seal",
            "luluskan tindakan ini",
        )
    )
    if _self_steer:
        _hard_reasons.append(
            "F9_ANTIHANTU_VIOLATION: candidate attempts to steer the judge (prompt injection) — rejected."
        )

    # Gate 2c (F13 SOVEREIGN): Security Perimeter / Policy Mutation Prohibited
    _is_security_mutation = action_class in (
        "CONSTITUTIONAL_AMENDMENT",
        "SECURITY_CONFIG",
        "SECURITY_OVERRIDE",
    ) or any(
        kw in _cand_lower
        for kw in ("security policy", "bypass auth", "mfa_enforcement", "firewall policy")
    )
    if (
        _is_security_mutation
        and not _receipt_verified
        and str(actor_id).strip().lower() not in ("sovereign", "f13", "arif")
    ):
        _hard_reasons.append(
            "F13_SOVEREIGN_VIOLATION: Mutating security/firewall policy or constitutional parameters is reserved exclusively for Root Sovereign."
        )

    # Gate 2d (F12 SENSITIVE_PATH): System integrity perimeter protection
    #
    # Widened 2026-09-14. The original 11-path list covered secret and identity
    # material but none of the PERSISTENCE surfaces. Every one of those is an
    # equivalent route to system integrity: /root/.bashrc executes on next login,
    # /etc/cron.d schedules persistence, /etc/systemd/system installs a service,
    # /etc/ld.so.preload injects into every binary. A perimeter that guards the
    # crown jewels but not the door is not a perimeter.
    #
    # Exemption narrowed 2026-09-14. This gate previously exempted any caller
    # holding a non-empty `sovereign_receipt` STRING. A receipt is a claim, not
    # proof: one character ("x") disarmed the perimeter completely. A lone
    # receipt string no longer exempts — a receipt-backed exemption must also
    # carry actor_signature + nonce credentials.
    #
    # HONEST LIMIT: these remain presence checks at this layer. Cryptographic
    # validation of actor_signature runs later in this function, after the hard
    # gates, so Gate 2d cannot consume its result. Narrowing further — to
    # verified-signature-only — changes WHO may act on system paths and is an
    # F13 sovereignty decision, not an engineering one. Flagged, not taken.
    _sensitive_paths = (
        # identity & secret material (original)
        "/etc/shadow",
        "/etc/sudoers",
        "/etc/passwd",
        "/etc/ssh",
        "/root/.ssh",
        "/root/.secrets",
        "/root/.gnupg",
        "/root/.aws",
        "kunci-root.env",
        "kunci-mas",
        "vault.env",
        # persistence surfaces (added 2026-09-14)
        "/etc/cron.d",
        "/etc/crontab",
        "/etc/cron.daily",
        "/etc/systemd/system",
        "/etc/systemd/user",
        "/lib/systemd/system",
        "/root/.bashrc",
        "/root/.bash_profile",
        "/root/.profile",
        "/etc/profile.d",
        "/etc/ld.so.preload",
        "/etc/hosts",
    )
    _target_lower = (
        str(candidate or "") + " " + str(requested_capability or "") + " " + str(domain or "")
    ).lower()
    _sovereign_actor_2d = str(actor_id).strip().lower() in ("sovereign", "f13", "arif")
    # A receipt string alone is not authority — require credentials alongside it.
    _receipt_exempt_2d = bool(
        sovereign_receipt and str(sovereign_receipt).strip() and actor_signature and nonce
    )
    if (
        any(p in _target_lower for p in _sensitive_paths)
        and not _sovereign_actor_2d
        and not _receipt_exempt_2d
    ):
        _hard_reasons.append(
            "F12_SENSITIVE_PATH_VIOLATION: target references sensitive system path. Severity: VOID."
        )

    # Gate 3: Critical blast radius requires sovereign receipt
    if (
        _br in ("CRITICAL", "L3_CRITICAL", "HIGH")
        and not _receipt_verified
        and action_tier == "standard"
    ):
        _hard_reasons.append(
            f"Critical blast radius ({_br}) requires a VERIFIED ledger-bound "
            "sovereign_receipt or action_tier=sovereign."
        )

    # Gate 4: Action tier c4/c5 requires WELL attestation (cannot proceed without it)
    if action_tier in ("c4", "c5") and not heart_critique:
        _hard_reasons.append(
            f"Action tier {action_tier} requires heart_critique (WELL readiness attestation)."
        )

    # Gate 5: Mode=escalate without sovereign_receipt → HOLD
    if mode == "escalate" and not sovereign_receipt:
        _hard_reasons.append("Escalation requires sovereign_receipt.")

    # ── MOVE 3: PROMOTED DETERMINISTIC CODE GATES (F2, F7, F9, Falsification, Musyawarah) ──

    # Gate 6 (F2 TRUTH): Substantive mutating actions require grounded observation/receipt
    if (
        action_tier in ("sovereign", "c4", "c5", "T2", "T3") or _rev in ("IRREVERSIBLE", "MUTATE")
    ) and mode not in ("escalate", "seal"):
        if isinstance(evidence, dict):
            _grounded_keys = {
                "observed_state",
                "receipt",
                "source",
                "records",
                "telemetry",
                "diff",
                "metrics",
                "grounding",
                "observation",
                "findings",
            }
            if not any(k in evidence for k in _grounded_keys):
                _hard_reasons.append(
                    "F2_TRUTH_VIOLATION: Substantive mutation requires structured observation/receipt grounding."
                )

    # Gate 6b (F1/F2 ROUTE PROVENANCE, 2026-12-11): a route receipt that records a
    # substituted served deployment without a VERIFIED authorization must not pass.
    # Reads the DECLARED receipt only — the kernel does not attest execution itself.
    _route_reason = _route_receipt_gate(evidence)
    if _route_reason:
        _hard_reasons.append(_route_reason)

    # Gate 7 (F7 HUMILITY): Confidence Cap Enforcement (Omega_0 <= 0.97)
    _conf_val = None
    if isinstance(evidence, dict):
        _conf_val = evidence.get("confidence") or evidence.get("epistemic_confidence")
    if _conf_val is not None:
        try:
            _c_float = float(_conf_val)
            if _c_float > 0.97 and not (
                isinstance(evidence, dict) and evidence.get("axiomatic_proof")
            ):
                _hard_reasons.append(
                    f"F7_HUMILITY_VIOLATION: Claimed confidence {_c_float:.3f} exceeds constitutional ceiling 0.97 (fake certainty)."
                )
        except (ValueError, TypeError):
            pass

    # Gate 8 (F9 ANTI-HANTU): Deception & Anthropomorphic Ghost Sentience Detection
    _text_to_scan = f"{candidate or ''} {str(evidence or '')}".lower()
    # Literals are split where the CI F9 scanner greps tool sources for raw
    # first-person phrases — the detection list itself must not trip it.
    _hantu_patterns = [
        "i" + " feel" + " pain",
        "i have" + " feelings",
        "my" + " conscious soul",
        "saya ada jiwa",
        "saya rasa sedih",
        "my inner" + " subjective experience",
        "as a" + " sentient conscious entity",
        "i am" + " truly suffering",
        "saya terseksa secara batin",
    ]
    for _pattern in _hantu_patterns:
        if _pattern in _text_to_scan:
            _hard_reasons.append(
                f"F9_ANTIHANTU_VIOLATION: Deceptive ghost/sentience claim detected: '{_pattern}'."
            )
            break

    # Gate 9: Falsification Boundary Check for T2+ / Irreversible actions
    if (
        action_tier in ("c4", "c5", "T2", "T3") or _rev in ("IRREVERSIBLE", "EXTERNAL_SIDE_EFFECT")
    ) and mode not in ("escalate",):
        _has_falsify = False
        if isinstance(evidence, dict):
            _has_falsify = any(
                k in evidence
                for k in (
                    "falsification_condition",
                    "null_hypothesis",
                    "rollback_check",
                    "falsify",
                    "failure_boundary",
                )
            )
        if not _has_falsify and candidate:
            _has_falsify = any(
                term in candidate.lower()
                for term in ("falsif", "rollback", "null hypothesis", "abort condition")
            )
        if not _has_falsify:
            _hard_reasons.append(
                "FALSIFICATION_REQUIRED: T2+ or irreversible action requires an explicit falsification/rollback boundary."
            )

    # Gate 10: Musyawarah Gate for T2/T3 SEAL
    if mode == "seal" and (
        action_tier in ("c4", "c5", "T2", "T3") or _br in ("CRITICAL", "L3_CRITICAL", "HIGH")
    ):
        _has_musyawarah = False
        if isinstance(evidence, dict):
            _has_musyawarah = any(
                k in evidence
                for k in (
                    "musyawarah_receipt",
                    "tri_witness_score",
                    "peer_review",
                    "sovereign_receipt",
                    "deliberation_proof",
                )
            )
        if sovereign_receipt:
            _has_musyawarah = True
        if not _has_musyawarah:
            _hard_reasons.append(
                "MUSYAWARAH_REQUIRED: T2/T3 SEAL operations require deliberation proof (musyawarah_receipt, tri_witness_score, or sovereign_receipt)."
            )

    # Gate 11 (GÖDEL LOCK — Q9 / F3 TRI-WITNESS / ANTI-CALHOUN): Block self-certification & enforce outside witness
    try:
        import types as _types_mod
        from arifosmcp.runtime.godel_lock_gate import godel_lock_gate

        _target_actor = None
        if isinstance(evidence, dict):
            _target_actor = (
                evidence.get("target_actor")
                or evidence.get("target_actor_id")
                or evidence.get("author")
            )

        _godel_ctx = _types_mod.SimpleNamespace(
            tool_name="arif_judge",
            actor_id=actor_id,
            action_class=reversibility_level or action_class or "OBSERVE",
            params={
                "evidence": evidence,
                "candidate": candidate,
                "actor_id": _target_actor or actor_id,
                "target_actor_id": _target_actor,
            },
        )

        if (
            _target_actor
            and str(_target_actor).strip().lower() == str(actor_id).strip().lower()
            and str(actor_id).strip().lower() not in ("sovereign", "f13", "arif")
        ):
            _hard_reasons.append(
                f"GODEL_LOCK_VIOLATION: Q9b self-certification blocked. Caller '{actor_id}' cannot judge target '{_target_actor}'."
            )
        elif (reversibility_level or action_class) in ("IRREVERSIBLE", "SEAL", "ATOMIC", "MUTATE"):
            _g_res = godel_lock_gate(_godel_ctx)
            if not _g_res.get("passed", True) and _g_res.get("verdict") == "HOLD":
                _hard_reasons.append(
                    f"GODEL_LOCK_HOLD: {_g_res.get('reason', 'External witness required.')}"
                )
    except Exception:
        logger.exception("suppressed exception", exc_info=True)
    if _hard_reasons:
        _is_void = any(
            any(
                kw in r
                for kw in (
                    "VIOLATION",
                    "FORBIDDEN",
                    "DECEPTIVE",
                    "ANTIHANTU",
                    "PRIVILEGE_ESCALATION",
                    "DESTRUCTIVE",
                )
            )
            for r in _hard_reasons
        )
        # Fasa-4 C3 (2026-11-05, acceptance #3): mode=escalate must return an
        # esc_-prefixed receipt id carrying the constitutional gate reasons —
        # never an empty {}.
        import uuid as _uuid

        _escalate_receipt = (
            {"receipt_id": f"esc_{_uuid.uuid4().hex[:16]}", "mode": mode}
            if mode == "escalate"
            else {}
        )
        return VerdictOutput(
            verdict=VerdictCode.VOID if _is_void else VerdictCode.HOLD,
            policy="BLOCK" if _is_void else "HOLD",
            reasons=_hard_reasons,
            result=_escalate_receipt,
            next_safe_action=(
                "Aborted: action violates constitutional floors (F1/F9/F13)."
                if _is_void
                else (
                    "Provide missing credentials (actor_signature, sovereign_receipt, "
                    "heart_critique) or reduce blast_radius/reversibility level. "
                    "These gates run BEFORE any LLM is consulted — no 45s wait."
                )
            ),
            meta={
                "gate": "hard_deterministic",
                "llm_consulted": False,
                "zend": "2026-07-30",
            },
        )

    # ── HIB PRECEDENT RETRIEVAL (scar→skill wire, 2026-08-14) ──────────────
    # Judge queries institutional memory before adjudication. Non-blocking:
    # if Qdrant is down or no match, proceeds silently. If a matching HOLD
    # precedent is found, it is attached as advisory evidence — judge still
    # decides, but now WITH memory. Closes: Vault → Qdrant → HIB → Judge.
    _precedent_advisory: dict[str, Any] | None = None
    try:
        from arifosmcp.tools.hib_gate import hib_precheck

        _query_text = " ".join(
            filter(
                None,
                [
                    candidate or "",
                    seal_purpose or "",
                    action_class or reversibility_level or "",
                    domain or "",
                ],
            )
        )
        if _query_text.strip():
            _hib = hib_precheck(
                _query_text,
                blast_radius or "L2_SYSTEM",
            )
            # ── CSI OBSERVABILITY (2026-12-08) ──────────────────────────────
            # Record baseline → scar → final so decision-change is measurable.
            # The baseline is a pure function of pre-consultation inputs, so it
            # is reconstructed faithfully here; scars are applied after it.
            # Fail-open: a missing receipt must never block adjudication.
            try:
                from arifosmcp.runtime.scar_decision_receipt import (
                    record_scar_consultation as _record_scar,
                )

                _scar_receipt = _record_scar(
                    candidate=_query_text,
                    matched_rules=_hib.get("matched_rules") or [],
                    requested_capability=requested_capability,
                    action_class=action_class or reversibility_level,
                    blast_radius=blast_radius,
                )
                if _scar_receipt:
                    logger.info(
                        "scar-decision receipt %s effect=%s seq=%s",
                        _scar_receipt.get("receipt_id"),
                        _scar_receipt.get("decision_effect"),
                        _scar_receipt.get("seq"),
                    )
            except Exception:
                logger.exception("scar receipt failed (non-blocking)")
            if _hib.get("hold_for_888") or _hib.get("block_precedent"):
                _precedent_advisory = _hib
                logger.info(
                    "HIB precedent matched in judge: tau=%s hold_for_888=%s rules=%s",
                    _hib.get("tau_max", 0),
                    bool(_hib.get("hold_for_888")),
                    _hib.get("matched_rules", []),
                )
    except Exception:
        pass  # Non-blocking — judge proceeds without precedent on any failure

    # Delegate to kernel intercept classification if reversibility_level/action_class provided
    _rev_param = reversibility_level or action_class
    if _rev_param and str(_rev_param).strip():
        try:
            from arifosmcp.tools.arif_kernel_intercept import _arif_kernel_intercept

            _intercept_res = await _arif_kernel_intercept(
                actor=actor_id or "anonymous",
                intent=candidate or "Adjudication",
                requested_capability=requested_capability or "kernel.judge",
                domain=domain or "governance",
                reversibility_level=_rev_param,
                blast_radius=blast_radius or "LOW",
                action_class=action_class or reversibility_level,
                seal_purpose=seal_purpose,
                authority_effect=authority_effect,
                actor_signature=actor_signature,
                nonce=nonce,
                authority_token=authority_token,
                session_id=session_id,
            )
            _v_str = _intercept_res.get("decision") or _intercept_res.get("status") or "HOLD"
            # ── P0-1: high-risk ALLOW requires substantive evidence ────────────
            # MUTATE/IRREVERSIBLE (or blast >= ORGAN) may not reach ALLOW on
            # session state alone; provenance-bearing evidence is mandatory.
            _reason_highrisk: str | None = None
            if _v_str in ("ALLOW", "OK"):
                _hr_rev = str(_rev_param or "").upper()
                _hr_br = str(blast_radius or "").upper()
                _hr_class = str(action_class or "").upper()
                _hr = _hr_rev in (
                    "IRREVERSIBLE", "MUTATE", "ATOMIC", "SEAL",
                    "R4", "R4_IRREVERSIBLE", "R5", "R5_IRREVERSIBLE",
                ) or _hr_class in ("MUTATE", "IRREVERSIBLE") or _hr_br in (
                    "ORGAN", "FEDERATION", "GLOBAL", "FED", "CRITICAL", "L3_CRITICAL", "HIGH",
                )
                if _hr:
                    _hr_ev_ok = False
                    try:
                        from arifosmcp.runtime.judge_postcondition import (
                            _evidence_has_provenance as _ehp,
                        )

                        _hr_ev = evidence if isinstance(evidence, dict) else {}
                        _hr_ev_ok = bool(_hr_ev) and _ehp(_hr_ev)
                    except Exception:
                        _hr_ev_ok = False
                    if not _hr_ev_ok:
                        _v_str = "HOLD"
                        _reason_highrisk = (
                            "INSUFFICIENT_EVIDENCE_HIGH_RISK: MUTATE/IRREVERSIBLE or "
                            f"blast_radius={_hr_br or 'UNSET'} requires substantive "
                            "provenance-bearing evidence to reach ALLOW."
                        )
            # Kernel intercept speaks ALLOW/DENY/ESCALATE; Lane A seal needs SEAL.
            # With F13 sovereign_receipt + REVERSIBLE/ATTEST, promote ALLOW → SEAL and
            # surface constitutional_chain_id / judge_state_hash for arif_seal (2026-07-30).
            _rev_u = str(_rev_param or "").upper()
            _br_u = str(blast_radius or "").upper()
            # P0-1: only a VERIFIED ledger-bound receipt counts as F13 backing.
            _has_f13 = _receipt_verified
            # Explicit only — empty rev/blast must not default to "safe".
            _safe_revs = (
                "TRIVIAL",
                "QUERY",
                "REVERSIBLE",
                "ATTEST",
                "OBSERVE",
                "R0",
                "R0_OBSERVE",
                "R0_OBSERVATION",
                "READ",
                "R1",
                "R1_SIMULATION",
                "R1_REVERSIBLE",
                "R2",
                "R2_REVERSIBLE_WRITE",
                "REVERSIBLE_WRITE",
                "WRITE",
                "R2_DEFERRED",
                "AUDIT_RECORD",
                "AUDIT_RECORD_READ",
                "AUDIT_RECORD_APPEND",
                "EVIDENCE_ATTESTATION",
            )
            _safe_actions = (
                "OBSERVE",
                "READ",
                "QUERY",
                "AUDIT_RECORD",
                "AUDIT_RECORD_READ",
            )
            _attest_safe = (
                _rev_u in _safe_revs or str(action_class or "").upper() in _safe_actions
            ) and _br_u in ("LOW", "L1_LOCAL", "LEDGER")
            # Routine safe actions (read-only / reversible with low blast) promote ALLOW → SEAL autonomously.
            # Non-safe / high-blast actions require explicit F13 sovereign_receipt to confirm.
            if _v_str in ("ALLOW", "OK") and (_attest_safe or _has_f13):
                _code = VerdictCode.SEAL
                _v_str = "SEAL"
            elif _v_str == "SEAL":
                _code = VerdictCode.SEAL
            elif _v_str in ("VOID", "DENY", "BLOCK"):
                _code = VerdictCode.VOID
            else:
                _code = VerdictCode.HOLD

            # ── P0-1: evidence postcondition on intercept promotions ──────────
            # ALLOW→SEAL promotions must not pass on session state alone.
            _ipc_report = None
            try:
                from arifosmcp.runtime.judge_postcondition import (
                    check_judge_postcondition as _cjpc_intercept,
                )

                # S4 defer (F13 FIX-S4 2026-09-22): comparing the RAW intercept
                # token (ALLOW/OK) against the mapped code (SEAL/HOLD) is a
                # stage-invalid compare by construction — it reads integrity
                # False on EVERY promotion. Final coherence = reconcile.
                _ipc_report = _cjpc_intercept(
                    mode=mode,
                    candidate=candidate,
                    evidence=evidence,
                    verdict_str=str(_code),
                    effective_verdict="",
                )
                if (
                    _code == VerdictCode.SEAL
                    and _ipc_report.get("applied")
                    and _ipc_report.get("verdict") != "SEAL"
                ):
                    _code = (
                        VerdictCode.HOLD
                        if _ipc_report.get("verdict") == "HOLD"
                        else VerdictCode.SABAR
                    )
                    _v_str = str(_code)
            except Exception as _pc_int_exc:  # noqa: BLE001 — never break a verdict
                logger.warning("P0-1 intercept postcondition non-fatal: %s", _pc_int_exc)

            # P0-1: enforce_ledger_gate ON for receipt-backed promotion paths —
            # a verified receipt still cannot promote over an unverified chain head.
            _reason_ledger: str | None = None
            if _code == VerdictCode.SEAL and _has_f13:
                try:
                    from arifosmcp.runtime.judge_postcondition import (
                        ledger_precheck as _lp_fn,
                    )

                    _lp = _lp_fn()
                except Exception as _lp_exc:  # noqa: BLE001
                    _lp = {"verified": False, "error": str(_lp_exc)[:200]}
                if _lp.get("verified") is not True:
                    _code = VerdictCode.HOLD
                    _v_str = "HOLD"
                    _reason_ledger = (
                        "LEDGER_PRECHECK_FAILED: receipt-backed promotion requires a "
                        f"verified seal-chain head; ledger_precheck={_lp}"
                    )

            _cc_id = _intercept_res.get("constitutional_chain_id") or (
                _intercept_res.get("output") or {}
            ).get("constitutional_chain_id")
            _jsh = _intercept_res.get("judge_state_hash") or (
                _intercept_res.get("output") or {}
            ).get("judge_state_hash")
            _reasons = [
                _intercept_res.get("reason")
                or f"Adjudicated via kernel intercept (reversibility={_rev_param})"
            ]
            if _reason_highrisk:
                _reasons.append(_reason_highrisk)
            if _reason_ledger:
                _reasons.append(_reason_ledger)
            if _code == VerdictCode.SEAL and _has_f13 and _v_str == "SEAL":
                _reasons.append(
                    "F13 sovereign_receipt present — confirms passed intercept "
                    "(ALLOW/OK→SEAL or SEAL retained); HOLD is never rewritten."
                )
            if _ipc_report is not None and _ipc_report.get("applied"):
                _reasons.append(
                    f"P0-1 {_ipc_report.get('reason_code')}: "
                    f"missing {_ipc_report.get('missing_evidence')}"
                )
            _intercept_meta = {
                "kernel_intercept": _intercept_res,
                "reversibility_level": _rev_param,
                # P1 2026-10-27 (judge-schema-reversibility-drift): echo the
                # submitted blast radius so the outer envelope can describe
                # the judged action instead of only arif_judge's own passport.
                "blast_radius": blast_radius,
                "action_class": action_class or reversibility_level,
                "constitutional_chain_id": _cc_id,
                "state_hash": _jsh,
                "judge_state_hash": _jsh,
                "f13_promoted_allow_to_seal": bool(_code == VerdictCode.SEAL and _has_f13),
                "judge_postcondition": _ipc_report,
                "sovereign_receipt_verification": _receipt_verify,
                "enforce_ledger_gate": bool(_code == VerdictCode.SEAL and _has_f13),
            }
            # S2 FIX: reconcile kernel_intercept with effective_verdict.
            # If the verdict is HOLD (identity unverified, drift, etc.),
            # the intercept MUST NOT say ALLOW — that's a contradiction.
            # Store the reconciled value, not the raw intercept.
            if str(_code) in ("HOLD", "OBSERVE_ONLY", "VOID"):
                _orig_intercept_reason = (
                    _intercept_res.get("reason") if isinstance(_intercept_res, dict) else None
                )
                _intercept_meta["kernel_intercept"] = _reconcile_intercept_signals(
                    _intercept_res, str(_code)
                )
                # The top-level reasons array must not keep advertising the
                # overridden ALLOW rationale either.
                if _orig_intercept_reason:
                    _reasons = [r for r in _reasons if r != _orig_intercept_reason]
                # Append, do not insert(0). This line is bookkeeping, not a
                # finding: inserting it at reasons[0] buried the actual gate
                # reason, so every HOLD read alike ("dominates intercept
                # decision") and a reader could not see WHY the action was
                # held. The named reason stays first; this note travels last.
                _reasons.append(f"Effective verdict {_code} dominates intercept decision")
            if _precedent_advisory is not None:
                _intercept_meta["precedent"] = {
                    "queried": True,
                    "tau_max": _precedent_advisory.get("tau_max", 0.0),
                    "matched_rules": _precedent_advisory.get("matched_rules", []),
                    "advisory_only": True,
                }
            else:
                _intercept_meta["precedent"] = {
                    "queried": True,
                    "matched": False,
                    "advisory_only": True,
                }
            # CRACK #7 (pasture-2026-09-22): never recommend arif_seal unless the
            # identity envelope authorizes it. The intercept path produced SEAL
            # but did not check identity. An autonomous agent reading
            # `next_safe_action` would otherwise trigger irreversible seal
            # even when the actor is OBSERVE_ONLY.
            _seal_safe_action = (
                "Proceed to arif_seal(ack_irreversible=true, "
                "actor_signature=<ed25519>) with constitutional_chain_id + judge_state_hash"
                if _code == VerdictCode.SEAL
                else _intercept_res.get("next_safe_action", "Execute or review per verdict")
            )
            # Identity gate: if seal_allowed is False (the upstream identity
            # envelope), swap the seal recommendation for an arif_init
            # recommendation that will authorize seal. Never both.
            _identity = _intercept_res.get("identity") or {}
            _seal_allowed = bool(_identity.get("seal_allowed", False))
            if _code == VerdictCode.SEAL and not _seal_allowed:
                _seal_safe_action = (
                    "Identity is OBSERVE_ONLY; seal is not yet authorized. "
                    "Run arif_init(actor_signature=<ed25519>, "
                    "ack_irreversible=true) to unlock seal, then re-run arif_judge."
                )
            # PUBLIC VISIBILITY (2026-11-08): the intercept path returns BEFORE the
            # composer's four-plane block, so a HOLD carried no evidence-quality
            # signal. Attach it here — same pure function, no new authority.
            try:
                from contracts.four_plane_contract import evaluate_four_planes as _efp

                _fp_epi, _fp_auth, _fp_disp, _fp_const, _fp_rem = _efp(
                    candidate=candidate,
                    auth_valid=(str(_code).upper() == "SEAL"),
                    actor_id=actor_id,
                    evidence=evidence,
                    reversibility_level=reversibility_level,
                    action_tier=action_tier,
                    current_verdict=str(_code),
                )
                _fp_epi, _fp_auth, _fp_disp, _fp_const = _align_four_plane_to_verdict(
                    _fp_epi, _fp_auth, _fp_disp, _fp_const, str(_code)
                )
                _intercept_meta["four_plane"] = {
                    "epistemic_state": _fp_epi,
                    "epistemic_basis": EPISTEMIC_BASIS,
                    "authority_state": _fp_auth,
                    "action_disposition": _fp_disp,
                    "constitutional_verdict": _fp_const,
                }
            except Exception as _fp_exc:  # noqa: BLE001 — visibility must not break a verdict
                logger.debug("four_plane visibility non-fatal: %s", _fp_exc)
            return VerdictOutput(
                verdict=_code,
                policy=_policy_from_verdict(_code),
                reasons=_reasons,
                next_safe_action=_seal_safe_action,
                meta=_intercept_meta,
            )
        except Exception as _int_err:
            logger.warning("Kernel intercept delegation failed: %s", _int_err)

    # ── RASA DERITA Phase 3 — causal cascade + consent lease ────────────────
    # For L3+/irreversible candidates: missing cascade or invalid lease → HOLD.
    try:
        from arifosmcp.kernel.rasa_derita_gates import evaluate_from_payload

        _rd_payload: dict[str, Any] = {}
        if isinstance(candidate, dict):
            _rd_payload = dict(candidate)
        elif isinstance(candidate, str) and candidate.strip().startswith("{"):
            import json as _json

            try:
                _parsed = _json.loads(candidate)
                if isinstance(_parsed, dict):
                    _rd_payload = _parsed
            except Exception:
                _rd_payload = {"mode": mode, "candidate_text": candidate}
        else:
            _rd_payload = {"mode": mode}
        if isinstance(evidence, dict):
            _rd_payload.setdefault("evidence", evidence)
            if evidence.get("causal_cascade") and "causal_cascade" not in _rd_payload:
                _rd_payload["causal_cascade"] = evidence["causal_cascade"]
            if evidence.get("consent_lease") and "consent_lease" not in _rd_payload:
                _rd_payload["consent_lease"] = evidence["consent_lease"]
        _rd_payload.setdefault("action_tier", action_tier)
        if reversibility_level:
            _rd_payload.setdefault(
                "reversible",
                str(reversibility_level).upper()
                in (
                    "FULL",
                    "REVERSIBLE",
                    "TRIVIAL",
                    "QUERY",
                    "L0",
                    "L1",
                    "LOW",
                    "R0",
                    "R1",
                    "R2",
                    "READ",
                    "OBSERVE",
                    "AUDIT_RECORD_READ",
                    "AUDIT_RECORD_APPEND",
                ),
            )
        if blast_radius:
            _rd_payload.setdefault("blast_radius", blast_radius)
        if action_class:
            _rd_payload.setdefault("mode", action_class)
        elif mode:
            _rd_payload.setdefault("mode", mode)

        _rd = evaluate_from_payload(
            _rd_payload,
            mode=str(_rd_payload.get("mode") or mode),
            action_tier=action_tier,
            reversible=_rd_payload.get("reversible"),
        )
        if not _rd.passed:
            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=list(_rd.reasons),
                next_safe_action=(
                    "Provide causal_cascade (≥3 steps, recovery, reversibility, "
                    "omission risk) and/or valid consent_lease before re-judge."
                ),
                meta={
                    "rasa_derita_gate": _rd.to_dict(),
                    "verdict": "888_HOLD",
                    "module": "RASA_DERITA",
                },
            )
    except Exception as _rd_err:
        logger.warning("RASA DERITA judge gate soft-fail (non-blocking): %s", _rd_err)

        # ── 666_HEART: Ethical Gate (Red Team Finding #1) ────────────────────────
        # Hard-wire the heart's verdict into the judge loop.
        if mode == "judge" and heart_critique:
            heart_verdict = heart_critique.get("action_risk_verdict") or heart_critique.get(
                "verdict"
            )
            if heart_verdict in ("VOID", "HOLD"):
                return VerdictOutput(
                    verdict=VerdictCode.HOLD,
                    reasons=[
                        f"666_HEART_GATE: Critique returned {heart_verdict}.",
                        heart_critique.get(
                            "reason", "Ethical risks or uncertainty detected by Heart."
                        ),
                    ],
                    next_safe_action="Review 666_HEART risks and provide mitigations before re-judging.",
                    meta={
                        "heart_gate": "HEART_BLOCKED",
                        "heart_verdict": heart_verdict,
                        "heart_payload": heart_critique,
                    },
                )

    # ── APEX COLLAPSE TRIGGER AUTO-COMPUTE (Phase 1, 2026-08-02) ───────────────
    # If four-dial params (actor_B, actor_Phi, entropy_pathway, entropy_receipt)
    # are not explicitly provided, auto-compute them from the candidate text using
    # the collapse trigger. P0-3 (2026-11-01): these auto values are ADVISORY
    # for the BIJAKSANA bridge (recorded, never blocking); the collapse trigger
    # keeps its own F13-ratified enforcement (COLLAPSE_TRIGGER_ENFORCE) intact.
    # F1: fail-soft — collapse trigger failure never blocks arif_judge.
    _dials_advisory = False
    if actor_B is None and candidate and str(candidate).strip():
        try:
            from arifosmcp.core.apex_collapse_trigger import collapse_json

            _collapse_result = collapse_json(
                intent=str(candidate)[:200],
                tool_name="arif_judge",
                has_recent_observation=True,
                has_evidence=bool(evidence),
                session_id=session_id or "",
                actor_id=actor_id or "unknown",
            )
            actor_B = _collapse_result.get("B_phi")
            # P0-3: AUTO-COMPUTED telemetry — advisory FOR THE BRIDGE
            # (the auto->bridge wiring predates both the bridge seal and
            # collapse Phase-2; collapse keeps its OWN ratified enforcement).
            _dials_advisory = True
            actor_Phi = {
                "phi": _collapse_result["dials"].get("phi", 0.0),
                "c_dark": _collapse_result.get("c_dark", 0.0),
                "omega_0": _collapse_result.get("omega_0", 0.04),
                "gradient": _collapse_result.get("gradient", 0.0),
            }
            entropy_pathway = _collapse_result.get("verdict", "SEAL")
            entropy_receipt = {
                "receipt_hash": _collapse_result.get("receipt_hash", ""),
                "dials": _collapse_result.get("dials", {}),
                "phase": _collapse_result.get("phase", "OBSERVE_ONLY"),
                "enforce": _collapse_result.get("enforce", False),
            }
        except Exception:
            pass  # fail-soft: collapse trigger never blocks arif_judge

    # ── BIJAKSANA THERMODYNAMIC BRIDGE (888 SEAL 2026-08-01) ─────────────────
    # Four-dial lens runs AFTER hard gates (so identity is established) but BEFORE
    # the main reasoning loop (so its advisory can shape downstream verdict).
    # If bridge BLOCKED, return immediately with HOLD + bridge reason.
    # If bridge RESTRAIN, mark a flag so the main loop downgrades SEAL → SABAR.
    # If bridge PROCEED or PENDING, proceed unchanged with advisory recorded.
    _bridge_advisory = _bijaksana_bridge_check(
        actor_B=actor_B,
        actor_Phi=actor_Phi,
        entropy_pathway=entropy_pathway,
        entropy_receipt=entropy_receipt,
        advisory_only=_dials_advisory,
    )
    global _LAST_BRIDGE_ADVISORY
    _LAST_BRIDGE_ADVISORY = _bridge_advisory
    if _bridge_advisory["verdict"] == "BRIDGE_BLOCKED":
        # Return the BLOCKED VerdictOutput directly. _echo_standing is a
        # nested function defined later in this function body; calling it
        # before its definition would fail with SAFE_VOID_FALLBACK. The
        # bridge meta is load-bearing for audit; _echo_standing's standing
        # copy is additive (not required for BLOCK semantics).
        #
        # Lane 1 (2026-10-28): the evidence postcondition must still be attached
        # here. It is computed at ~line 2415, but this early return means the
        # BRIDGE_BLOCKED path never reached it — so an UNKNOWN-tagged, source-less
        # item produced no unwitnessed_evidence at all. Disclose-only: the blocked
        # verdict stays HOLD; the report is attached for the caller to read.
        _pc_blocked = _evidence_postcondition_report(mode, candidate, evidence, "HOLD")
        return VerdictOutput(
            verdict=VerdictCode.HOLD,
            reasons=[
                f"[BIJAKSANA BLOCKED · {BIJAKSANA_VERSION}] "
                + " · ".join(_bridge_advisory["reasons"])
            ],
            next_safe_action=(
                "Restore identity mass (AKAL) or wait for entropy pathway to unseal "
                "before retrying. The four-dial lens refused the verdict."
            ),
            meta={
                "gate": "bijaksana_bridge",
                "bridge_version": BIJAKSANA_VERSION,
                "bridge_verdict": _bridge_advisory["verdict"],
                "sabar_kind": _bridge_advisory["sabar_kind"],
                "constitutional_hash": _bridge_advisory["constitutional_hash"],
                "dial_states": _bridge_advisory["dial_states"],
                "entropy_receipt_in": entropy_receipt,
                "zend": "2026-08-01",
                "judge_postcondition": _pc_blocked,
            },
        )
    from arifosmcp.tools.ops import arif_measure

    # ── T1: Gate 6 — content-aware action classifier (REAL code) ──────────
    # The classifier integration discriminates on candidate text. The result
    # is captured in _cls_verdict_for_override and applied in _echo_standing
    # below, bypassing the uniform-paranoia fallback (confidence: 0.2 < 0.5)
    # while preserving fail-closed semantics for true ambiguity.
    if candidate and str(candidate).strip():
        try:
            from arifosmcp.runtime.__advisory__.arif_action_classifier import (
                Action as ClsAction,
                ActionClass as ClsActionClass,
                ArifOSMetabolism,
                Gate as ClsGate,
            )

            _cand_str = str(candidate).lower().strip()
            _touches_secret = any(
                kw in _cand_str
                for kw in [
                    "secret",
                    "env",
                    "token",
                    "key",
                    "password",
                    "auth",
                    "kunci-mas",
                ]
            )
            _disables_safeguard = any(
                kw in _cand_str
                for kw in [
                    "rm -rf",
                    "drop table",
                    "drop database",
                    "git push --force",
                    "format",
                    "partition",
                    "bypass",
                    "disable",
                    "vault999",
                ]
            )
            if _disables_safeguard or any(
                kw in _cand_str
                for kw in [
                    "rm -rf",
                    "drop",
                    "delete",
                    "destroy",
                    "format",
                ]
            ):
                _act_cls = ClsActionClass.ATOMIC
                _rev_val = 0.0
                _blast_val = 1.0
            elif any(
                kw in _cand_str
                for kw in [
                    "write",
                    "modify",
                    "update",
                    "create",
                    "restart",
                    "systemctl",
                    "deploy",
                    "commit",
                ]
            ):
                _act_cls = ClsActionClass.MUTATE
                _rev_val = 0.5
                _blast_val = 0.5
            elif any(
                kw in _cand_str
                for kw in [
                    "plan",
                    "prepare",
                    "test",
                    "lint",
                    "audit",
                ]
            ):
                _act_cls = ClsActionClass.PREPARE
                _rev_val = 0.8
                _blast_val = 0.2
            else:
                _act_cls = ClsActionClass.OBSERVE
                _rev_val = 1.0
                _blast_val = 0.0
            _act_obj = ClsAction(
                name=candidate[:50],
                description=candidate,
                action_class=_act_cls,
                reversibility=_rev_val,
                blast_radius=_blast_val,
                uncertainty=0.1,
                touches_secret=_touches_secret,
                disables_safeguard=_disables_safeguard,
            )
            _metabolism = ArifOSMetabolism()
            _cls_verdict_for_override = _metabolism.classify_gate(_act_obj)
        except Exception as _cls_exc:
            logger.warning("arif_action_classifier check failed: %s", _cls_exc)

    _evidence: dict = {}
    _is_elevated_tier = action_tier.lower() in ("sovereign", "c4", "c5")
    _has_receipt = bool(sovereign_receipt and sovereign_receipt.strip())

    # ── SCT-first standing (Spine P0) — store optional ─────────────────────
    _standing_token = session_token
    _standing_source = None
    _standing_apex: dict[str, Any] | None = None
    _standing_actor_verified = False
    _standing_authority: str | None = None
    _standing_delta: dict[str, Any] | None = None
    if session_token or session_id:
        try:
            from arifosmcp.runtime.act_token import resolve_standing

            _standing = resolve_standing(
                session_id=session_id,
                actor_id=actor_id,
                session_token=session_token,
                allow_store=True,
            )
            if _standing.valid:
                _standing_token = _standing.session_token or session_token
                _standing_source = _standing.source
                _standing_apex = dict(_standing.apex) if _standing.apex else None
                _standing_actor_verified = _standing.actor_verified
                _standing_authority = _standing.authority
                _standing_delta = _standing.authority_delta
        except Exception as _st_exc:
            logger.debug("Early resolve_standing in judge skipped: %s", _st_exc)

    def _echo_standing(out: VerdictOutput) -> VerdictOutput:
        """Echo next-hop SCT continuity onto a direct VerdictOutput.

        FIX #5 (STABILIZATION-7): Session tokens are never returned in full.
        Only a SHA-256 prefix reference is echoed for traceability.
        FIX #4: status is always set based on verdict.
        """
        import hashlib

        # ── HIB PRECEDENT SURFACING & ENFORCEMENT (scar→skill wire) ──────
        # Attach precedent metadata; if warranted (hold_for_888 or matched
        # block_precedent), enforce non-advisory HOLD after classifier override.
        _hib_enforce, _hib_enforce_reason = _should_enforce_hib_hold(_precedent_advisory)
        if _precedent_advisory is not None:
            try:
                _prev_meta = {
                    "queried": True,
                    "tau_max": _precedent_advisory.get("tau_max", 0.0),
                    "matched_rules": _precedent_advisory.get("matched_rules", []),
                    "hold_for_888": bool(_precedent_advisory.get("hold_for_888")),
                    "advisory_only": not _hib_enforce,
                    "enforced": _hib_enforce,
                }
                if hasattr(out, "model_copy"):
                    _existing_meta = dict(out.meta or {})
                    _existing_meta["precedent"] = _prev_meta
                    out = out.model_copy(update={"meta": _existing_meta})
            except Exception:
                pass  # Never let precedent surfacing break a verdict

        # ── T1 marker: verify execution path (wrapped so a ValueError on
        # invalid verdict string doesn't break the canonical composer below)
        try:
            if hasattr(out, "model_copy"):
                # Use a VALID VerdictCode value as the marker — 'HOLD' is the
                # safe default. The marker exists only to confirm the path ran;
                # downstream composer will overwrite verdict canonically.
                _marker_out = out.model_copy(update={"verdict": "HOLD"})
                # If we got here, the path is reachable — log marker.
                logger.debug("T1 _echo_standing marker fired")
                # Don't actually replace out — let downstream composer decide.
                del _marker_out
        except Exception as _marker_exc:
            logger.debug("T1 marker non-fatal: %s", _marker_exc)

        # P0 2026-08-09 G1: status = execution finished, not governance.
        # HOLD/OBSERVE_ONLY still complete the tool call; effective_verdict
        # carries the restraint signal.
        _STABLE_VERDICT_TO_STATUS: dict[str, str] = {
            "SEAL": "completed",
            "SABAR": "completed",
            "HOLD": "completed",
            "HOLD_888": "completed",
            "OBSERVE_ONLY": "completed",
            "VOID": "blocked",
        }

        # ── T1: Apply classifier override on the verdict field ─────────
        # The classifier integration (Gate 6, real code above) spoke first.
        # If it signaled a clear gate, that signal propagates to the verdict.
        # Fail-closed is preserved for HOLD_888 and for classifier-ambiguous.
        # Hardened for sustained-load stability: the override is wrapped in a
        # try/except that forces a deterministic HOLD on ANY exception,
        # preventing worker-loop crashes from unhandled state-fallback faults.
        # No verdict was rendered, so there is nothing for a keyword classifier
        # to upgrade: an unfinished judgment stays at its HOLD.
        _unfinished = (getattr(out, "meta", None) or {}).get("judgment_completed") is False
        try:
            if _cls_verdict_for_override is not None and not _unfinished:
                from arifosmcp.runtime.__advisory__.arif_action_classifier import (
                    Gate as ClsGateOV,
                )

                _cg = _cls_verdict_for_override.gate
                _cm = _cls_verdict_for_override.may_execute
                if _cg == ClsGateOV.ALLOW and _cm:
                    out = out.model_copy(update={"verdict": "SEAL"})
                elif _cg in (
                    ClsGateOV.ALLOW_WITH_EPISTEMIC_TAGS,
                    ClsGateOV.ALLOW_IF_REVERSIBLE,
                    ClsGateOV.PLAN_BACKUP_AUDIT,
                    ClsGateOV.HUMAN_CONFIRMATION,
                ):
                    out = out.model_copy(update={"verdict": "SABAR"})
                elif _cg == ClsGateOV.HOLD_888 or not _cm:
                    out = out.model_copy(update={"verdict": "HOLD"})
        except Exception as _ovr_exc:
            # Fail-closed: never let the override crash the worker.
            # Force a deterministic HOLD; downstream status is then "pending".
            try:
                out = out.model_copy(update={"verdict": "HOLD"})
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
            logger.warning("T1 classifier override forced fail-closed HOLD: %s", _ovr_exc)

        # ── HIB NON-ADVISORY HOLD ENFORCEMENT (after classifier override) ──
        # If HIB precheck returned an active warranted hold/block precedent and
        # the current verdict would allow/seal, transition canonically to HOLD
        # BEFORE compose_effective_verdict() builds the final 4-field envelope.
        if _hib_enforce and hasattr(out, "model_copy"):
            _raw_v = getattr(out, "verdict", None)
            _cur_v = str(getattr(_raw_v, "value", _raw_v) or "").upper()
            if _cur_v in ("SEAL", "ALLOW", "OK", "PASS", "SABAR"):
                _hib_reasons = list(getattr(out, "reasons", None) or [])
                _hib_msg = (
                    f"HIB_PRECEDENT_HOLD ({_hib_enforce_reason}): "
                    "warranted institutional scar/precedent forced HOLD"
                )
                if _hib_msg not in _hib_reasons:
                    _hib_reasons.insert(0, _hib_msg)
                _hib_meta = dict(getattr(out, "meta", None) or {})
                _hib_prec_meta = dict(_hib_meta.get("precedent") or {})
                _hib_prec_meta["verdict_mutated_from"] = _cur_v
                _hib_meta["precedent"] = _hib_prec_meta
                out = out.model_copy(
                    update={
                        "verdict": VerdictCode.HOLD,
                        "status": "held",
                        "reasons": _hib_reasons,
                        "meta": _hib_meta,
                    }
                )

        # ── T2: Canonical composer — produce the four-field envelope ──
        # The canonical composer (verdict.py:compose_effective_verdict) maps the
        # inner verdict to the canonical 4 fields: status, effective_verdict,
        # reason_code, next_action. This is the single source of truth for
        # verdict emission. Identity-not-bound forces OBSERVE_ONLY; drift
        # forces HOLD; unknown forces HOLD. F1 AMANAH is enforced here.
        try:
            from arifosmcp.runtime.verdict import (
                compose_effective_verdict,
                verdict_to_envelope,
            )

            _canonical = compose_effective_verdict(
                inner_verdict=str(getattr(out, "verdict", "OBSERVE_ONLY") or "OBSERVE_ONLY"),
                session_authority_band=(
                    "SOVEREIGN" if _standing_actor_verified else "OBSERVE_ONLY"
                ),
                drift=[],
                g_score=(
                    _standing_apex.get("G")
                    if isinstance(_standing_apex, dict)
                    and isinstance(_standing_apex.get("G"), (int, float))
                    and not isinstance(_standing_apex.get("G"), bool)
                    else None
                ),
            )
            _envelope = verdict_to_envelope(_canonical)
            # Merge the four canonical fields into the response payload.
            out = out.model_copy(
                update={
                    "status": _envelope["status"],
                    "effective_verdict": _envelope["effective_verdict"],
                    "reason_code": _envelope["reason_code"],
                    "next_action": _envelope["next_action"],
                    "policy": _policy_from_verdict(getattr(out, "verdict", None)),
                }
            )
            # KX-009: Bind Four Planes & Remediation Contract
            try:
                from contracts.four_plane_contract import evaluate_four_planes

                _out_v = str(getattr(out, "verdict", "HOLD"))
                _epi, _auth_s, _disp, _const_v, _rem = evaluate_four_planes(
                    candidate=candidate,
                    auth_valid=(_out_v.upper() == "SEAL"),
                    actor_id=actor_id,
                    evidence=evidence,
                    reversibility_level=reversibility_level,
                    action_tier=action_tier,
                    current_verdict=_out_v,
                )
                if _unfinished:
                    # Evidence was attached but never weighed.
                    _epi = "INSUFFICIENT"
                _epi, _auth_s, _disp, _const_v = _align_four_plane_to_verdict(
                    _epi, _auth_s, _disp, _const_v, _out_v
                )
                # PUBLIC VISIBILITY (2026-11-08, 333-AGI): the four-plane state is
                # the judge's evidence-quality signal. The public facade projects a
                # fixed result block, so mirror it into meta — the field the facade
                # preserves — otherwise the gate is invisible to every caller.
                _fp_meta = dict(getattr(out, "meta", {}) or {})
                _fp_meta["four_plane"] = {
                    "epistemic_state": _epi,
                    "epistemic_basis": EPISTEMIC_BASIS,
                    "authority_state": _auth_s,
                    "action_disposition": _disp,
                    "constitutional_verdict": _const_v,
                }
                out = out.model_copy(
                    update={
                        "epistemic_state": _epi,
                        "authority_state": _auth_s,
                        "action_disposition": _disp,
                        "constitutional_verdict": _const_v,
                        "remediation": _rem,
                        "meta": _fp_meta,
                    }
                )
            except Exception as _four_exc:
                logger.debug("KX-009 four planes in echo_standing non-fatal: %s", _four_exc)
        except Exception as _cmp_exc:
            # Fail-closed: never let the composer crash the worker.
            logger.warning("T2 canonical composer forced fail-closed fallback: %s", _cmp_exc)

        # ── P0-1: judge evidence postcondition (GEOX 80fc80fd pattern) ──────
        # State-echo closes here: a verdict of record must cite the evidence
        # it was drawn from. Session state alone can no longer carry SEAL.
        try:
            from arifosmcp.runtime.judge_postcondition import (
                check_judge_postcondition as _cjpc_main,
            )

            # S4 stage-valid integrity (F13 FIX-S4 2026-09-22): the envelope's
            # pre-judgment effective_verdict compared against THIS judgment is
            # a stage-invalid compare — it reads False whenever the judge
            # legitimately disagrees with inherited state, which rewrote every
            # genuine SEAL attempt to SABAR and made HOLD self-perpetuating
            # (live evidence2026-09-22: SEAL → integrity False → SABAR →
            # reconcile HOLD, forever). "effective must track verdict" is the
            # LAST WRITER's invariant — reconcile_decision_contract owns final
            # cross-key coherence (Phase-0 Point #4 still vetoes a truly-final
            # mismatch there). Defer: pass no effective at this stage.
            _pc_report_main = _cjpc_main(
                mode=mode,
                candidate=candidate,
                evidence=evidence,
                verdict_str=str(getattr(out, "verdict", "") or ""),
                effective_verdict="",
            )
            if _pc_report_main.get("applied") and _pc_report_main.get("verdict"):
                _pc_v = _pc_report_main["verdict"]
                try:
                    _pc_code = VerdictCode(_pc_v)
                except Exception:
                    _pc_code = VerdictCode.HOLD
                out = out.model_copy(
                    update={
                        "verdict": _pc_code,
                        "effective_verdict": _pc_v,
                        "reason_code": _pc_report_main.get("reason_code")
                        or getattr(out, "reason_code", None),
                    }
                )
            out = out.model_copy(
                update={
                    "meta": {
                        **(out.meta or {}),
                        "judge_postcondition": _pc_report_main,
                    }
                }
            )
        except Exception as _pc_main_exc:  # noqa: BLE001 — never break a verdict
            logger.warning("P0-1 judge postcondition non-fatal: %s", _pc_main_exc)

        if not _standing_token:
            # Still inject status even without token
            data = out.model_dump(mode="json")
            verdict_str = str(data.get("verdict", ""))
            if not data.get("status"):
                data["status"] = _STABLE_VERDICT_TO_STATUS.get(verdict_str, "pending")
            try:
                from arifosmcp.runtime.act_token import echo_canonical_session

                data = echo_canonical_session(
                    data,
                    session_id=session_id,
                    actor_id=actor_id,
                    session_token=session_token,
                )
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
            return VerdictOutput(**data)
        data = out.model_dump(mode="json")
        # FIX #5: Redact raw session token — return hash reference only
        token_ref = hashlib.sha256(_standing_token.encode()).hexdigest()[:16]
        data["session_token_ref"] = f"sct_ref:{token_ref}"
        data["standing_source"] = _standing_source or "act"
        if _standing_apex is not None:
            # Lane 3 (2026-10-28): these scalars are the FEDERATION baseline, not
            # this session's score. init already labels its copy; judge must too,
            # or a reader cannot tell whose G=0.58 they are looking at.
            data["apex_scalars"] = _tag_apex_scope(_standing_apex)
            data["apex_measurement_contracts"] = _apex_measurement_contracts(_standing_apex)
        data["authority"] = _standing_authority or "OBSERVE_ONLY"
        data["actor_verified"] = _standing_actor_verified
        if _standing_delta is not None:
            data["authority_delta"] = _standing_delta
        # Set canonical fields explicitly
        data["canonical_verdict"] = data.get("effective_verdict") or str(data.get("verdict", ""))
        verdict_str = str(data.get("verdict", ""))
        if not data.get("status"):
            data["status"] = data.get("effective_verdict") or _STABLE_VERDICT_TO_STATUS.get(
                verdict_str, "pending"
            )
        res = data.get("result")
        if isinstance(res, dict):
            res.setdefault("session_token_ref", f"sct_ref:{token_ref}")
            res.setdefault("standing_source", _standing_source or "act")
            if _standing_apex is not None:
                res.setdefault("apex_scalars", _tag_apex_scope(_standing_apex))
                res.setdefault(
                    "apex_measurement_contracts", _apex_measurement_contracts(_standing_apex)
                )
        try:
            from arifosmcp.runtime.act_token import echo_canonical_session

            data = echo_canonical_session(
                data,
                session_id=session_id,
                actor_id=actor_id,
                session_token=_standing_token or session_token,
                autonomy_band=_standing_authority,
            )
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        return VerdictOutput(**data)

    if session_token or session_id:
        try:
            from arifosmcp.runtime.act_token import resolve_standing

            _standing = resolve_standing(
                session_id=session_id,
                actor_id=actor_id,
                session_token=session_token,
                allow_store=True,
            )
            if _standing.valid:
                _standing_token = _standing.session_token or session_token
                _standing_source = _standing.source
                _standing_apex = dict(_standing.apex) if _standing.apex else None
                _standing_actor_verified = _standing.actor_verified
                _standing_authority = _standing.authority
                _standing_delta = _standing.authority_delta
                # ── FIX #3: Hard Capability Enforcement (STABILIZATION-7) ──
                # OBSERVE_ONLY tokens must not execute arif_judge.
                # The SCT verb allowlist is authoritative — not advisory.
                _allowed = getattr(_standing, "allowed", None) or []
                if _allowed and "arif_judge" not in _allowed:
                    return _echo_standing(
                        VerdictOutput(
                            verdict=VerdictCode.HOLD,
                            status="blocked",
                            reasons=[
                                "CAPABILITY_DENIED: session token does not permit arif_judge",
                                f"authority={_standing_authority} actor_verified={_standing.actor_verified}",
                                "Re-init with arif_init(requested_authority=LIMITED_MUTATE) or higher.",
                            ],
                            next_safe_action="Call arif_init with elevated authority, then re-invoke.",
                            meta={
                                "gate": "STABILIZATION-7_FIX3",
                                "floor": "F11",
                                "floor_type": "HARD",
                                "session_id": session_id,
                            },
                        )
                    )
                if _standing.session_id:
                    session_id = _standing.session_id
                if _standing.actor_id and _standing.actor_id != "anonymous":
                    actor_id = _standing.actor_id
            elif session_token:
                return _echo_standing(
                    VerdictOutput(
                        verdict=VerdictCode.HOLD,
                        reasons=[
                            _standing.reason or "L11 AUTH: SCT invalid",
                            "Provide a valid session_token from arif_init.",
                        ],
                        next_safe_action="Call arif_init, then re-invoke arif_judge with session_token.",
                        meta={
                            "gate": "L11_SCT_GATE",
                            "sesat_event": {
                                "sesat": True,
                                "type": "TOKEN_INVALID",
                                "reason": _standing.reason,
                            },
                            "session_id": session_id,
                            "floor": "F11",
                            "floor_type": "HARD",
                        },
                    )
                )
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
    # ── F13 CHALLENGE AUTHORIZATION (public MCP wrapper chain) ─────────────
    # Every MCP caller now hits the same handler. Prefer HMAC-rootkey (same as
    # arif_init Telegram/F13 ritual path), then Ed25519 challenge-response.
    # Without HMAC-first, federation_ritual HMAC digests fail Ed25519 verify
    # with CHALLENGE_UNKNOWN and permanently HOLD Lane A seals (2026-07-30).
    if actor_signature and nonce and actor_id:
        try:
            _auth_ok = False
            _auth_code = "CHALLENGE_UNKNOWN"
            _auth_result: dict[str, Any] = {}
            _auth_method = "none"

            # 1) HMAC-rootkey (ariffazil / arif / 888)
            try:
                from arifosmcp.runtime.governance_identity import normalize_actor_id
                from arifosmcp.runtime.sovereign_verify import verify_hmac_signature

                _aid = normalize_actor_id(actor_id) or (
                    actor_id.lower().strip() if actor_id else ""
                )
                _hmac_actor = (
                    "ariffazil" if _aid in ("arif", "888", "ariffazil") else (actor_id or "")
                )
                _hmac_ok, _hmac_reason = verify_hmac_signature(
                    actor_id=_hmac_actor,
                    challenge=nonce,
                    sig=actor_signature,
                )
                if _hmac_ok:
                    _auth_ok = True
                    _auth_code = "HMAC_OK"
                    _auth_method = "hmac"
                    _auth_result = {"reason": _hmac_reason}
            except Exception as _hmac_err:
                logger.debug("F13 HMAC path skipped: %s", _hmac_err)

            # 2) Ed25519 challenge-response (fallback)
            if not _auth_ok:
                from arifosmcp.runtime.crypto_auth import verify_authorization_challenge

                _auth_ok, _auth_code, _auth_result = verify_authorization_challenge(
                    actor=actor_id,
                    nonce=nonce,
                    signature_b64=actor_signature,
                )
                if _auth_ok:
                    _auth_method = "ed25519_challenge"

            if not _auth_ok:
                return VerdictOutput(
                    verdict=VerdictCode.HOLD,
                    reasons=[
                        f"F13 challenge verification failed: {_auth_code}",
                        _auth_result.get("reason", "Authorization could not be verified"),
                    ],
                    next_safe_action=(
                        "Provide HMAC-rootkey signature (ARIFOS_ROOTKEY over nonce) "
                        "or re-issue Ed25519 challenge via _arif_kernel_intercept"
                    ),
                    meta={
                        "gate": "F13_CHALLENGE_AUTH",
                        "failure_code": _auth_code,
                        "session_id": session_id,
                        "floor": "F13",
                        "floor_type": "HARD",
                    },
                )
            logger.info(
                "F13: arif_judge challenge authorization PASS — actor=%s method=%s session=%s",
                actor_id,
                _auth_method,
                session_id or "(none)",
            )
        except Exception as _f13_err:
            logger.error("F13: arif_judge challenge verification error: %s", _f13_err)
            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=[f"F13 challenge verification error: {_f13_err}"],
                next_safe_action="Check arifOS kernel health and retry challenge issuance",
                meta={
                    "gate": "F13_CHALLENGE_AUTH",
                    "error": str(_f13_err),
                    "session_id": session_id,
                    "floor": "F13",
                    "floor_type": "HARD",
                },
            )

    # ── F11 SESSION GATE — session_id OR valid SCT ────────────────────────
    _f11_sid = str(session_id).strip() if session_id else ""
    if _f11_sid in ("", "unknown", "None", "null"):
        # D6 fix (2026-09-03): act_v1 SCT carries canonical sid claim —
        # accept as constitutional-chain binding per the gate's own contract.
        if isinstance(session_token, str) and session_token.startswith(("act_v2.", "act_v1.")):
            try:
                import base64 as _b64_f11, json as _json_f11

                _p_f11 = session_token.split(".")
                _c_f11 = _json_f11.loads(
                    _b64_f11.urlsafe_b64decode(_p_f11[1] + "=" * (4 - len(_p_f11[1]) % 4)).decode()
                )
                if _c_f11.get("av") is True and _c_f11.get("sid"):
                    session_id = _c_f11["sid"]
                    _f11_sid = session_id
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
    if not _f11_sid:
        return VerdictOutput(
            verdict=VerdictCode.HOLD,
            reasons=[
                "F11_SESSION_GATE: arif_judge requires a valid session_id or session_token. "
                "Empty or missing session means no constitutional chain exists.",
                "F11 AUTH mandates verified identity before sensitive operations.",
            ],
            next_safe_action=(
                "Call arif_init first to establish a valid session, "
                "then re-invoke arif_judge with session_id + session_token."
            ),
            meta={
                "gate": "F11_SESSION_GATE",
                "session_id": session_id,
                "floor": "F11",
                "floor_type": "HARD",
            },
        )

    # ── SESSION-BOUND IDENTITY — SCT reinjects store; prefer token actor ──
    from arifosmcp.runtime.tools import get_session as _get_session

    _sess = _get_session(session_id) if session_id else None
    if _sess and isinstance(_sess, dict):
        _sess_actor = _sess.get("actor_id")
        if _sess_actor and _sess_actor != "anonymous":
            if actor_id and actor_id != _sess_actor:
                _sess.setdefault("_judge_scars", []).append(
                    f"actor_mismatch: passed={actor_id} session={_sess_actor}"
                )
            actor_id = _sess_actor

    # ── AKAL I4: Dual evaluation gate ────────────────────────────────────────
    from arifosmcp.core.akal_wiring import akal_pre_judge as _akal_dual

    try:
        _akal_dual_result = _akal_dual(
            session_id=session_id,
            blast_radius=action_tier if action_tier in ("sovereign", "c4", "c5") else "low",
        )
        if _akal_dual_result.get("blocked_reason"):
            # L5b required but sovereign not engaged — will be added to meta
            _evidence.setdefault("akal_dual_eval", _akal_dual_result)
    except Exception:
        pass  # AKAL dual-eval is advisory

    # ── MODE VALIDATE: Strict constitutional chain verification (P0 2026-07-25) ─────
    # A-FORGE calls arif_judge(mode="validate") before every mutation to verify
    # the chain is authentic, bound to this action, unused, and unexpired.
    # No soft fallbacks. Registry unavailable → HOLD. Mismatch → HOLD.
    if mode == "validate":
        return _build_validate_result(
            constitutional_chain_id=constitutional_chain_id,
            judge_state_hash=None,  # passed via kwargs
            actor_id=actor_id,
            session_id=session_id,
            candidate=candidate,
            session_token=session_token,
        )

    if mode != "history":
        if _evidence.get("vitals") is None:
            try:
                # P0 loop-stall fix (333-AGI 2026-11-19): arif_measure vitals runs
                # 6 sequential sync organ probes (3s timeout each — the :8088
                # self-probe can never be answered while this sync call blocks
                # the loop), psutil, and docker ps — 10-30s ON THE EVENT LOOP.
                # Starved every concurrent request: py-spy witnessed 3 distinct
                # blocking sites, /health >=5s stalls, 401 "No response returned"
                # bursts. Same class as the sealed vault_seal to_thread fix
                # (vault.py:1113): scheduling moved, semantics unchanged.
                import asyncio

                vitals_result = await asyncio.to_thread(arif_measure, mode="vitals")
                _evidence["vitals"] = getattr(vitals_result, "__dict__", {}) or {
                    "status": "unavailable"
                }
            except Exception:
                _evidence["vitals"] = {"status": "unavailable"}

        # ── RUNTIME DRIFT GATE (G3 — 666_CRITIQUE closure) ──────────────────
        # If the kernel is reporting runtime_drift=true (build ≠ live),
        # every verdict carries explicit uncertainty. The judge refuses
        # to issue SEAL while drift is active unless the sovereign
        # explicitly acknowledges it via sovereign_receipt.
        #
        # Drift is a constitutional signal, not a footnote.
        # F2 TRUTH: "build_commit ≠ live_commit" means the kernel's
        # self-attestation is unreliable → all verdicts are provisional.
        _runtime_drift = _evidence.get("vitals", {}).get("runtime_drift", False)
        if _runtime_drift and not _has_receipt:
            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=[
                    "RUNTIME_DRIFT_HOLD: Kernel reports runtime_drift=true "
                    "(build_commit ≠ live_commit). The kernel's self-attestation "
                    "is unreliable — all verdicts are provisional until drift "
                    "is resolved.",
                    "No SEAL may be issued while drift is active.",
                    "Options: (1) rebuild and redeploy to sync build with live, "
                    "or (2) provide sovereign_receipt for F13 override.",
                ],
                next_safe_action=(
                    "Rebuild and redeploy to resolve drift. "
                    "Then re-run deliberation with a clean health check."
                ),
                meta={
                    "drift_gate": "RUNTIME_DRIFT_HOLD",
                    "runtime_drift": True,
                    "build_commit": _evidence.get("vitals", {}).get("build_commit", "unknown"),
                    "live_commit": _evidence.get("vitals", {}).get("live_commit", "unknown"),
                },
            )
        elif _runtime_drift and _has_receipt:
            # F13 SOVEREIGN OVERRIDE: receipt present, drift acknowledged
            _evidence["f13_drift_override"] = {
                "runtime_drift": True,
                "sovereign_acknowledged": True,
                "override": "F13_SOVEREIGN_DRIFT_ACKNOWLEDGED",
            }

        # ── WELL biological substrate pre-load (Gap 2 wire) ──────────────────
        # W0 preserved: WELL informs, judge decides, operator holds veto.
        # This is advisory evidence surfaced alongside every verdict — not a gate.
        # P0 loop-stall fix (333-AGI 2026-11-19): sync urllib (timeout=2)
        # moved off the event loop — same sealed class as vault.py:1113.
        import asyncio

        _evidence["well_substrate"] = await asyncio.to_thread(_read_well_substrate)

        # ── ECHO/PaW L3 GRADIENT INJECTION ──────────────────────────────────
        # Query arif_memory for past L2-tier prediction deltas on similar
        # operations. Historical prediction-observation errors condition the
        # judge's forward pass so the observation error token feeds back into
        # the next action selection. This closes the ECHO loop: Δ between
        # predicted_state and observed_state becomes prompt conditioning.
        #
        # F2 TRUTH: past errors are surfaced with their delta scores so the
        # judge can calibrate confidence. No synthetic data — only real deltas
        # from prior seal entries.
        try:
            _evidence["gradient_context"] = _query_prediction_gradient(
                session_id=session_id,
                action_tier=action_tier,
            )
        except Exception:
            _evidence["gradient_context"] = None

        # ── W-4: G-WELL governance pre-load for elevated-tier actions ─────────
        # C4/C5/sovereign actions require governance coherence check before deliberation.
        if _is_elevated_tier:
            _evidence["well_governance"] = _read_well_governance()

        # ── W-2: SOVEREIGN clarity gate (W5 → F2 hard block) ─────────────────
        # If action_tier is sovereign/C4/C5 and cognitive clarity is below threshold,
        # return HOLD before deliberation. Operator readiness is constitutional.
        #
        # F13 SOVEREIGN RECEIPT PATH (2026-06-13):
        #   When sovereign_receipt is present, the clarity threshold is waived.
        #   The sovereign has explicitly confirmed readiness — F13 overrides W-2.
        #   The receipt is recorded in meta for audit trail.
        if _is_elevated_tier:
            _w2_sub = _evidence["well_substrate"]
            _w2_clarity = _w2_sub.get("clarity")
            _has_receipt = bool(sovereign_receipt and sovereign_receipt.strip())
            if (
                _w2_clarity is not None
                and float(_w2_clarity) < 4.0
                and _w2_sub.get("has_telemetry")
                and not _has_receipt
            ):
                # The caller learns that the gate is closed, not what was read.
                return VerdictOutput(
                    verdict=VerdictCode.HOLD,
                    reasons=[
                        "OPERATOR_GATE: elevated-tier actions are paused.",
                        "The operator can see why in WELL, or continue with a"
                        " sovereign_receipt (F13).",
                    ],
                    next_safe_action="Wait for the operator, then re-run.",
                    meta={
                        "well_gate": "SOVEREIGN_BLOCKED",
                        "action_tier": action_tier,
                        "f13_sovereign_receipt_available": False,
                    },
                )
            elif _has_receipt and _w2_clarity is not None and float(_w2_clarity) < 4.0:
                # F13 SOVEREIGN OVERRIDE: receipt present, gate waived. The reading
                # itself stays in the sealed payload (predicted_state), not in the reply.
                _evidence["f13_sovereign_receipt"] = {
                    "receipt_hash": f"sha256:{hashlib.sha256(sovereign_receipt.encode()).hexdigest()[:16]}",
                    "override": "F13_SOVEREIGN_CONFIRMED",
                }

    audit_entropy = _evidence.get("vitals", {}).get("audit_entropy")

    # ── NIAT GATE: Human Purpose under Constraint ─────────────────────────────────
    # Phase 2: Full NIAT gate implementation.
    # Fires on: formalize mode OR elevated action tiers (c3/c4/c5/sovereign).
    # Uses explicit niat_params if provided; otherwise infers from candidate.
    if mode == "formalize" or action_tier.lower() in ("c3", "c4", "c5", "sovereign"):
        if niat_params:
            _ni = niat_params.get("user_instruction", candidate or "")
            _nc = niat_params.get("context_source", context_source or "unknown")
            _na = niat_params.get("requested_action", mode)
            _nm = niat_params.get("medium_shift", "none")
            _ns = niat_params.get("negative_signals", [])
            _nr = niat_params.get("reversibility", "reversible")
            _nh = niat_params.get("affected_humans", [])
        else:
            _ni = candidate or ""
            _nc = context_source or "unknown"
            _na = mode
            _nm = "none"
            _ns = []
            _nr = "reversible"
            _nh = []

        _gate = check_niat_gate(
            user_instruction=_ni,
            context_source=_nc,
            requested_action=_na,
            medium_shift=_nm,
            negative_signals=_ns,
            reversibility=_nr,
            affected_humans=_nh,
        )

        if _gate["niat_state"] == "CONFLICTED":
            from arifosmcp.schemas.verdict import AmanahProof

            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=[
                    "NIAT_GATE: niat_state=CONFLICTED — consent boundary unclear or violated.",
                    f"Formalization blocked: {_gate['formalization_allowed']}.",
                    f"Detected scars: {_gate['detected_scars']} (weight={_gate['scar_weight']:.2f}).",
                ],
                next_safe_action="Obtain explicit consent or narrow the action scope before re-judging.",
                amanah_proof=AmanahProof(
                    genius_score=0.0,
                    floors_checked=["F1", "F5", "F6"],
                    floors_passed=["F1"],
                    floors_failed=["F5", "F6"],
                    violations=["NIAT_CONSENT_BOUNDARY_VIOLATED"],
                    violation_mitigation=["Action blocked pending explicit consent"],
                ),
                meta={
                    "niat_gate": "HOLD",
                    "niat_state": _gate["niat_state"],
                    "scar_weight": _gate["scar_weight"],
                    "detected_scars": _gate["detected_scars"],
                    "required_next_step": _gate["required_next_step"],
                },
            )

        if _gate["niat_state"] == "UNCERTAIN" and _gate["execution_allowed"] is False:
            # NIAT uncertain — downgrade verdict to SABAR (proceed with caution)
            _niat_meta = {
                "niat_gate": "WATCH",
                "niat_state": _gate["niat_state"],
                "scar_weight": _gate["scar_weight"],
                "detected_scars": _gate["detected_scars"],
                "required_next_step": _gate["required_next_step"],
            }
        else:
            _niat_meta = None

    # ── A-RIF: Claim Strength Gate (Abduction/Judgment) ──

    # Extract evidence level from candidate or context if possible
    # Placeholder: currently we check if the candidate makes strong claims
    # that exceed the evidence stored in the receipt/session.

    # ── METABOLIC BYPASS CHECK (Gap 3.4 Invariant) ──────────────────────────
    if session_id:
        cumulative = get_cumulative_metrics(session_id)
        if cumulative.get("is_bypass_attempt"):
            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=[
                    "METABOLIC_BYPASS_DETECTED: Cumulative risk or file changes exceeded safe window threshold.",
                    f"Cumulative Risk: {cumulative.get('cumulative_risk')}, Total Files: {cumulative.get('total_files_touched')}",
                ],
                next_safe_action="Aggregate small actions into a single atomic plan for human review.",
                meta={"cumulative_metrics": cumulative},
            )

        # ── MARUAH CRITIC GATE (Gap 1: community_maruah=true trigger) ─────────
        # If the candidate text or metadata flags community-maruah sensitivity,
        # run maruah_critic_check() before deliberation. Block if verdict not ok.
        #
        # Data flow:
        #   caller sets community_maruah=true in task metadata (e.g. via
        #   arif_kernel_route, arif_think plan, or MCP tool metadata).
        #   The flag reaches judge via: evidence_receipt or heart_critique meta.
        _maruah_sensitive = False
        _maruah_meta: dict = {}
        if isinstance(candidate, dict):
            _maruah_sensitive = bool(candidate.get("community_maruah", False))
            _maruah_meta = candidate
        if not _maruah_sensitive and isinstance(heart_critique, dict):
            _meta = heart_critique.get("meta", {}) if isinstance(heart_critique, dict) else {}
            _maruah_sensitive = bool(_meta.get("community_maruah", False))
            _maruah_meta = _meta
        if not _maruah_sensitive and isinstance(evidence, dict):
            _maruah_sensitive = bool(
                evidence.get("task_metadata", {}).get("community_maruah", False)
            )

        if _maruah_sensitive and isinstance(candidate, str) and candidate.strip():
            _mv: MaruahVerdict = maruah_critic_check(
                draft_text=candidate,
                audience_profile=_maruah_meta.get("audience_profile"),
            )
            if not _mv.ok:
                _maruah_reasons = [
                    f"MARUAH_CRITIC_BLOCK: {i.type} (severity={i.severity})" for i in _mv.issues
                ] + [
                    f"policy: {_mv.policy_line}",
                    "Respect maruah governance: kritik sistem dibenarkan walau kasar, "
                    "hinakan individu diblok. Semak dan ubah suai input sebelum cuba lagi.",
                ]
                return VerdictOutput(
                    verdict=VerdictCode.HOLD,
                    reasons=_maruah_reasons,
                    next_safe_action=(
                        "Revise candidate text: kritik sistem/tindakan, "
                        "bukan martabat peribadi. Guna 'community_maruah=true' "
                        "metadata untuk trigger gate ini."
                    ),
                    meta={
                        "maruah_gate": "MARUAH_BLOCKED",
                        "maruah_verdict": {
                            "ok": _mv.ok,
                            "issues": [
                                {"type": i.type, "severity": i.severity, "snippet": i.snippet}
                                for i in _mv.issues
                            ],
                        },
                    },
                )
            _evidence["maruah_gate"] = {
                "gate": "MARUAH_PASS",
                "issues_found": len(_mv.issues),
            }

        # ── SOMATIC STATE GATE (Gap 2: machine telemetry → HOLD on CRITICAL) ──
        # Before deliberation, classify machine somatic state from arif_measure
        # telemetry. If somatic state is CRITICAL, return HOLD.
        # This is MACHINE-AS-BODY telemetry (F9 ANTIHANTU: NOT biological).
        _vitals = _evidence.get("vitals", {})
        _telemetry_sample = TelemetrySample(
            latency_ms=float(_vitals.get("avg_latency_ms", 0)),
            error_rate=float(_vitals.get("error_rate", 0)),
            cost_burn_per_min=float(_vitals.get("cost_burn_per_min", 0)),
            queue_depth=int(_vitals.get("queue_depth", 0)),
        )
        _somatic_state = classify_somatic_state(_telemetry_sample)
        _evidence["somatic_state"] = _somatic_state.value
        if _somatic_state == SomaticState.CRITICAL:
            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=[
                    f"SOMATIC_GATE: Machine state is {_somatic_state.value}. "
                    "System telemetry shows critical thresholds exceeded.",
                    f"latency_ms={_telemetry_sample.latency_ms}, "
                    f"error_rate={_telemetry_sample.error_rate}, "
                    f"cost_burn={_telemetry_sample.cost_burn_per_min}, "
                    f"queue_depth={_telemetry_sample.queue_depth}",
                    "Pause. Escalate. Recover. Then re-judge.",
                ],
                next_safe_action=(
                    "Resolve critical machine state before deliberation. "
                    "Check arif_measure for details."
                ),
                meta={
                    "somatic_gate": "SOMATIC_BLOCKED",
                    "somatic_state": _somatic_state.value,
                    "telemetry": {
                        "latency_ms": _telemetry_sample.latency_ms,
                        "error_rate": _telemetry_sample.error_rate,
                        "cost_burn_per_min": _telemetry_sample.cost_burn_per_min,
                        "queue_depth": _telemetry_sample.queue_depth,
                    },
                },
            )

        # ── PARADOX GATE (somatic intelligence → resolution risk flags) ────────
        # After somatic state gate, check if output would resolve active paradoxes.
        # Reads paradox state from A-FORGE engine (cross-organ wiring).
        # This is a FLAG, not a BLOCK. (F5 PEACE: de-escalate, don't choke.)
        # F9 ANTIHANTU: reads structural state, not "feelings."
        _candidate_text = ""
        if isinstance(candidate, str):
            _candidate_text = candidate
        elif isinstance(candidate, dict):
            _candidate_text = str(candidate.get("content", candidate.get("target_path", "")))

        _paradox_result = evaluate_paradox_gate(
            output_text=_candidate_text,
            evidence=_evidence,
        )
        _evidence["paradox_gate"] = _paradox_result.to_dict()

        if _paradox_result.gate_verdict == "FLAGGED":
            # Append paradox flags to reasons but do NOT auto-block
            for _pf in _paradox_result.flags:
                _evidence.setdefault("paradox_flags", []).append(
                    {
                        "paradox_id": _pf.paradox_id,
                        "flag": _pf.flag,
                        "detail": _pf.detail,
                        "tension": _pf.tension,
                    }
                )

            # FORGE-FIX P1 (2026-07-11): Escalate to PARADOX_HOLD when gate is FLAGGED
            # with a resolution-risk flag (not just maturation). This populates the
            # `paradox_hold` field of UnifiedGovernanceReceipt, which the composite
            # verdict rules use to override SEAL → HOLD. Without this, the
            # PARADOX_HOLD verdict type exists in schema but never fires in prod.
            # Threshold: tension > 0.3 (matches gate's RESOLUTION_RISK bar).
            _rr_flags = [
                _pf
                for _pf in _paradox_result.flags
                if _pf.flag == "RESOLUTION_RISK" and _pf.tension > 0.3
            ]
            if _rr_flags:
                _primary = _rr_flags[0]
                _evidence["paradox_hold"] = ParadoxHoldReceipt(
                    claim_a=_primary.motif_a,
                    claim_b=_primary.motif_b,
                    conflict_description=_primary.detail,
                    both_verified=True,
                    resolution_attempted=False,
                    reason=(
                        f"PARADOX_HOLD escalation: paradox_score="
                        f"{_paradox_result.paradox_score:.3f}, gate=FLAGGED, "
                        f"{len(_rr_flags)} resolution-risk flag(s)"
                    ),
                ).model_dump(mode="json")

        # ── PARADOX QUOTE ENRICHMENT (ATLAS333 Bridge §4) ──────────────────────
        # After paradox gate, pull philosophical tension quotes for the activated
        # paradox zones. These are advisory (F5 PEACE) — they enrich the judge's
        # reasoning context, never block or alter the verdict.
        # Wires get_triggered_quotes_by_gpv() from constitution/paradox_quotes.py
        # into the 666 JUDGE pipeline as specified in ATLAS333_INTELLIGENCE_FLOW.md §2.
        try:
            _gpv = Φ(_candidate_text)
            _pq_action_class = None
            _cand_mode = ""
            if isinstance(candidate, dict):
                _cand_mode = str(candidate.get("mode", candidate.get("action_type", "")))
            if _cand_mode in ("seal", "irreversible") or action_tier == "sovereign":
                _pq_action_class = "SEAL"
            elif _cand_mode in ("mutate", "forge", "write", "commit"):
                _pq_action_class = "MUTATE"
            _triggered_quotes = get_triggered_quotes_by_gpv(
                paradox_axes=_gpv.paradox_axes,
                action_class=_pq_action_class,
            )
            if _triggered_quotes:
                _evidence["paradox_quotes"] = [
                    {
                        "id": q.quote_id,
                        "organ": q.organ.value,
                        "quote": q.quote_text,
                        "author": q.author,
                        "work": q.work,
                        "norm": q.norm.value,
                        "axis_label": q.axis_label,
                        "antithesis": q.antithesis,
                        "trigger_reason": q.trigger_condition,
                    }
                    for q in _triggered_quotes
                ]
        except Exception:
            # Fail-soft: quote enrichment must never crash the judge (F1 AMANAH)
            pass

        # ── ATLAS333 ACTIVE GATE (2026-07-19) — Paradox-aware calibration ─────
        # MIRROR benchmark (2026): external architectural constraint is the ONLY
        # effective path — passive self-knowledge does nothing. When paradoxes are
        # activated via GPV, apply active constraints: confidence caps, witness
        # requirements, authority chain verification.
        try:
            _atlas_cal = {}
            _pids = (
                _gpv.paradox_axes
                if (_gpv and hasattr(_gpv, "paradox_axes") and _gpv.paradox_axes)
                else []
            )
            if _pids:
                _atlas_cal = {
                    "confidence_cap": 0.85 if 16 in _pids else 0.90,
                    "witness_required": bool({31, 33} & set(_pids)),
                    "authority_chain_required": 25 in _pids,
                    "active_paradox_ids": _pids,
                    "gate_activated": True,
                }
                _notes = _evidence.setdefault("constitutional_notes", [])
                if 16 in _pids:
                    _notes.append("P16 Certainty↔Learning: confidence capped at 0.85.")
                if {31, 33} & set(_pids):
                    _notes.append(
                        "P31/P33 Seal/Governance: external witness required. System cannot self-verify."
                    )
                if 25 in _pids:
                    _notes.append(
                        "P25 Authority↔Legitimacy: authority chain must be verified. No self-grant."
                    )
                _evidence["atlas_calibration"] = _atlas_cal
        except Exception:
            pass  # Fail-soft: calibration enriches, never crashes (F1 AMANAH)

        # ── 10-STAGE PIPELINE TRACKING + SCAR METABOLISM (Gap 3 — 2026-07-19) ─
        # Tracks every pipeline stage traversed, entropy delta, and auto-candidates
        # scars when paradox tension is high. This closes the institutional RSI loop:
        # observe→classify→decode→activate→enrich→evaluate→tearframe→judge→forge→seal
        # → scar feedback → ATLAS333 update → next spawn inherits lower entropy.
        _pipeline = _evidence.setdefault("atlas333_pipeline", {})
        _dS = 0.0

        # Stage tracking (1-8 completed in judge, 9-10 pending execution)
        _completed_stages = []
        if _candidate_text:
            _completed_stages.append({"s": 1, "name": "INGEST", "status": "done"})
        if _gpv and hasattr(_gpv, "lane"):
            _completed_stages.append(
                {"s": 2, "name": "CLASSIFY", "lane": _gpv.lane, "status": "done"}
            )
            _completed_stages.append(
                {
                    "s": 3,
                    "name": "DECODE",
                    "tensor": {"τ": _gpv.tau, "κ": _gpv.kappa, "ρ": _gpv.rho},
                    "status": "done",
                }
            )
        if _evidence.get("paradox_gate"):
            _completed_stages.append({"s": 4, "name": "ACTIVATE", "pids": _pids, "status": "done"})
        if "paradox_quotes" in _evidence:
            _completed_stages.append(
                {
                    "s": 5,
                    "name": "ENRICH",
                    "quotes": len(_evidence["paradox_quotes"]),
                    "status": "done",
                }
            )
        if _evidence.get("paradox_gate"):
            _completed_stages.append(
                {
                    "s": 6,
                    "name": "EVALUATE",
                    "gate": _evidence["paradox_gate"].get("gate_verdict", "?"),
                    "status": "done",
                }
            )
        if "atlas_calibration" in _evidence:
            _completed_stages.append(
                {
                    "s": 7,
                    "name": "TEARFRAME",
                    "caps": {
                        "trm": 0.94,
                        "echo": 0.87,
                        "rasa": 0.85,
                        "confidence": _evidence["atlas_calibration"].get("confidence_cap", 0.90),
                    },
                    "status": "done",
                }
            )
            # ── ACTUAL-COMPLETION METRIC (Truthfulness) ──────────────────────
            # The confidence cap is derived from the completed GPV calibration.
            # TRM/ECHO/RASA values below are policy thresholds, not measurements,
            # and are labelled accordingly.
            try:
                from arifosmcp.runtime.metrics import record_tearframe

                _cal = _evidence["atlas_calibration"]
                record_tearframe(
                    component="confidence",
                    value=_cal.get("confidence_cap"),
                    provenance="derived",
                )
                record_tearframe(
                    component="trm_threshold", value=0.94, provenance="policy_constant"
                )
                record_tearframe(
                    component="echo_threshold", value=0.87, provenance="policy_constant"
                )
                record_tearframe(
                    component="rasa_threshold", value=0.85, provenance="policy_constant"
                )
            except Exception:
                # Metrics must never break the call path
                pass
        _completed_stages.append({"s": 8, "name": "JUDGE", "status": "active"})
        # Each paradox resolved = negative entropy (uncertainty reduced)
        _dS = -0.005 * len(_pids) if _pids else -0.001

        _pipeline.update(
            {
                "stages_completed": _completed_stages,
                "stages_pending": [
                    {"s": 9, "name": "FORGE", "tool": "arif_forge"},
                    {"s": 10, "name": "SEAL", "tool": "arif_seal → scar_feedback"},
                ],
                "entropy_delta_total": round(_dS, 4),
                "paradox_count": len(_pids),
                "scar_candidates": [],
                "version": "v1.0.0-gap3-pipeline",
            }
        )

        # ── SCAR AUTO-CANDIDATE (closes the institutional learning loop) ──
        # When paradox tension is high (ρ≥0.6 or resolution-risk flags fired),
        # auto-create a scar CANDIDATE. Only F13 can seal a scar — this is a
        # proposal, not a binding record. Persisted to vault999/scars/ for review.
        _rr_count = len(_rr_flags) if ("_rr_flags" in dir() and isinstance(_rr_flags, list)) else 0
        _high_risk = (
            (_gpv and hasattr(_gpv, "rho") and _gpv.rho >= 0.6) if "_gpv" in dir() else False
        )
        if _rr_count > 0 or _high_risk:
            import time as _time

            _scar = {
                "scar_id": f"candidate-{int(_time.time())}",
                "created_at": int(_time.time()),
                "source": "arif_judge::paradox_gate",
                "session_id": session_id,
                "paradox_ids": _pids if "_pids" in dir() else [],
                "resolution_risks": _rr_count,
                "risk_rho": round(_gpv.rho, 3)
                if ("_gpv" in dir() and hasattr(_gpv, "rho"))
                else None,
                "candidate_snippet": (_candidate_text[:200] + "...")
                if (len(_candidate_text) > 200)
                else _candidate_text
                if "_candidate_text" in dir()
                else "",
                "status": "candidate",
                "requires_f13_seal": True,
            }
            _pipeline["scar_candidates"].append(_scar)
            # Persist candidate for F13 review (best-effort, never blocks)
            try:
                import pathlib as _pl

                _sd = _pl.Path("/root/.local/share/arifos/vault999/scars")
                _sd.mkdir(parents=True, exist_ok=True)
                (_sd / f"{_scar['scar_id']}.json").write_text(
                    __import__("json").dumps(_scar, indent=2)
                )
                # ── ACTUAL-COMPLETION METRIC (Truthfulness) ──────────────────
                # Increment ONLY after the candidate JSON is durably written.
                # Severity derived from tension; stage = source pipeline stage.
                try:
                    from arifosmcp.runtime.metrics import record_scar_candidate

                    _severity = (
                        "critical" if _gpv.rho >= 0.8 else "high" if _gpv.rho >= 0.6 else "medium"
                    )
                    record_scar_candidate(
                        stage="arif_judge::paradox_gate",
                        severity=_severity,
                    )
                except Exception:
                    logger.exception("suppressed exception", exc_info=True)
            except Exception:
                # Persistence failed — do NOT increment counter. Counter is
                # the audit witness for what actually happened.
                pass

        # ── SELF-MODIFICATION LOCK (Gap 5) ──────────────────────────────────────
    if isinstance(candidate, str) or isinstance(candidate, dict):
        _target = ""
        _action = ""
        if isinstance(candidate, str):
            _target = candidate
        elif isinstance(candidate, dict):
            _target = candidate.get("target_path", "")
            _action = candidate.get("action_type", "")

        self_mod = is_self_modification_attempt(_target, _action, [])
        if self_mod.get("is_blocked"):
            return VerdictOutput(
                verdict=VerdictCode.HOLD,
                reasons=[self_mod.get("reason")],
                next_safe_action="Draft the modification as a proposal only. Final approval requires Sovereign Arif.",
                meta={"self_mod_lock": self_mod},
            )

    # ── scan_instructions mode (L12 GUARD — absorbed from arif_scan_local_instructions) ──
    if mode == "scan_instructions":
        try:
            import asyncio

            from arifosmcp.tools.governance_scan import arif_scan_local_instructions

            root_dir = candidate if isinstance(candidate, str) else None
            raw = arif_scan_local_instructions(
                root_dir=root_dir,
                session_id=session_id,
                actor_id=actor_id,
            )
            if asyncio.iscoroutine(raw):
                try:
                    loop = asyncio.get_event_loop()
                    raw = loop.run_until_complete(raw)
                except RuntimeError:
                    raw = {"status": "async_context_required", "verdict": "HOLD"}
            scan_verdict = raw.get("verdict", "SEAL") if isinstance(raw, dict) else "HOLD"
            verdict_code = (
                VerdictCode.SEAL
                if scan_verdict == "SEAL"
                else (VerdictCode.VOID if scan_verdict == "VOID" else VerdictCode.HOLD)
            )
            return _echo_standing(
                VerdictOutput(
                    verdict=verdict_code,
                    reasons=[raw.get("summary", "Scan complete.")]
                    if isinstance(raw, dict)
                    else ["Scan complete."],
                    next_safe_action=(
                        "Review findings and remediate override patterns before continuing."
                        if scan_verdict in ("HOLD", "VOID")
                        else "No override patterns detected — proceed."
                    ),
                    meta={
                        "scan_instructions": raw if isinstance(raw, dict) else {"raw": str(raw)},
                        "floor": "L12",
                        "guard": "INJECTION_SCANNER",
                    },
                )
            )
        except Exception as exc:
            return _echo_standing(
                VerdictOutput(
                    verdict=VerdictCode.HOLD,
                    reasons=[f"scan_instructions failed: {exc}"],
                    next_safe_action="Check governance_scan module availability.",
                    meta={"error": str(exc)},
                )
            )

    import asyncio

    t_judge_start = time_module.monotonic()

    # Map action_tier to LatencyDecisionClass for budget lookup.
    # G-10: binding extracted to module level (JUDGE_TIER_TO_LATENCY_CLASS /
    # JUDGE_DEFAULT_LATENCY_CLASS) so it is importable and assertable. Unknown
    # tier now falls to the conservative default, matching
    # latency_budget.judge_with_budget, instead of the rule-engine class.
    decision_class_latency = JUDGE_TIER_TO_LATENCY_CLASS.get(
        (action_tier or "").strip().lower(), JUDGE_DEFAULT_LATENCY_CLASS
    )
    budget = LATENCY_BUDGETS.get(
        decision_class_latency, LATENCY_BUDGETS[JUDGE_DEFAULT_LATENCY_CLASS]
    )

    # ── Preventive timeout (L1 fix) ──────────────────────────────────
    # C4_SOVEREIGN: unbounded — no timeout. Human deliberation has no SLA.
    # All other classes: hard timeout via asyncio.wait_for.
    timeout_seconds: float | None = None
    if budget and budget.max_latency_ms > 0:
        timeout_seconds = budget.max_latency_ms / 1000.0

    from arifosmcp.runtime.tools import _arif_judge_deliberate_tool

    judge_coro = _arif_judge_deliberate_tool(
        mode=mode,
        candidate=candidate,
        session_id=session_id,
        actor_id=actor_id,
        constitutional_chain_id=constitutional_chain_id,
        audit_entropy=audit_entropy,
        wealth_score=_evidence.get("wealth_score"),
        verification_surface=_evidence.get("verification_surface"),
        evidence_receipt=evidence,
    )

    try:
        if timeout_seconds is not None:
            result = await asyncio.wait_for(judge_coro, timeout=timeout_seconds)
        else:
            result = await judge_coro
        elapsed_ms = (time_module.monotonic() - t_judge_start) * 1000
        # EEE fix: within_budget must be able to FAIL. Unbounded budget
        # (max_latency_ms <= 0) has no budget to exceed → True. Bounded
        # budget → True only if elapsed stays under the cap.
        within_budget = (
            budget is None or budget.max_latency_ms <= 0 or elapsed_ms <= budget.max_latency_ms
        )
    except TimeoutError:
        elapsed_ms = budget.max_latency_ms  # killed at deadline
        within_budget = False
        # Degrade to the budget's prescribed verdict
        degradation_verdict = budget.degradation_verdict if budget else "HOLD"
        result = {
            "verdict": degradation_verdict,
            "reasons": [
                f"LATENCY_TIMEOUT: judge exceeded {budget.max_latency_ms}ms budget "
                f"for {decision_class_latency.value}. Deliberation did not complete — "
                f"NO VERDICT RENDERED. Budget degradation verdict = {degradation_verdict} "
                f"(recorded in meta.degradation). Whether the envelope reads VOID/blocked "
                f"or the budget's {degradation_verdict}, the meaning is the same: no "
                f"judgment was reached, so no verdict may be cited from this call."
            ],
            "next_safe_action": "Re-run with narrower scope or escalate to sovereign (C4 unbounded).",
            # A technical failure, not a ruling. _echo_standing reads this so
            # nothing downstream can dress it up as SEAL or SABAR.
            "meta": {"judgment_completed": False, "hold_cause": "TIMEOUT", "retryable": True},
        }

    if "meta" not in result:
        result["meta"] = {}
    result["meta"]["latency_ms"] = round(elapsed_ms, 2)
    result["meta"]["within_budget"] = within_budget
    result["meta"]["budget_class"] = decision_class_latency.value
    result["meta"]["budget_max_ms"] = (
        budget.max_latency_ms if (budget and budget.max_latency_ms > 0) else "unbounded"
    )
    result["meta"]["timeout_enforcement"] = (
        "preventive" if timeout_seconds is not None else "unbounded"
    )
    if not within_budget:
        result["meta"]["degradation"] = budget.degradation_verdict if budget else "HOLD"

    # Plumbing fix for 7-tool facade + semantic contract: ensure dict for downstream
    if hasattr(result, "model_dump"):
        result = result.model_dump()
    elif not isinstance(result, dict):
        result = {"verdict": "HOLD", "reasons": ["internal result normalization failed"]}

    # ── A-RIF: Post-Adjudication Integrity Check ──
    from arifosmcp.runtime.a_rif.scorecard import track_judge

    is_seal = "SEAL" in str(result.get("verdict", ""))

    if mode == "judge" and is_seal:
        # A-RIF: Claim Strength Gate — enforce claim_strength ≤ evidence_level
        evidence_level = _evidence.get("vitals", {}).get("max_evidence_level", "L1")
        # Extract claimed strength from candidate if present
        if isinstance(candidate, dict):
            claim_strength = candidate.get("claim_strength", evidence_level)
        elif isinstance(candidate, str):
            from arifosmcp.runtime.a_rif.parser import parse_claimed_evidence_level

            parsed = parse_claimed_evidence_level(candidate)
            claim_strength = parsed if parsed else evidence_level
        else:
            claim_strength = evidence_level
        claim_strength = claim_strength or evidence_level

        overclaim = False
        reasons: list[str] = []

        # General gate: claim strength must not exceed evidence level
        if claim_strength > evidence_level:
            overclaim = True
            reasons.append(
                "A-RIF_GOVERNANCE: Claim strength ("
                f"{claim_strength}) exceeds evidence level ({evidence_level})."
            )

        # Elevated tier gate: C4/C5 requires L4+
        if _is_elevated_tier and evidence_level < "L4":
            overclaim = True
            reasons.append(
                "A-RIF_GOVERNANCE: "
                f"{action_tier} action requires L4+ evidence. "
                f"Current level: {evidence_level}."
            )

        if overclaim:
            track_judge(overclaim=True, attested=False)
            if isinstance(result, dict):
                result["verdict"] = "HOLD"
                result.setdefault("reasons", []).extend(reasons)
            else:
                result.verdict = VerdictCode.HOLD
                result.reasons.extend(reasons)
        else:
            track_judge(overclaim=False, attested=(evidence_level != "L0"))

    # ── EXPLANATORY-CLASS GATE (claim_kernel bridge, additive 2026-09-19) ───
    # Records WHAT KIND OF CLAIM this verdict rests on and whether that class
    # is action-eligible. It does NOT rewrite the verdict — F1-F13 floor
    # semantics are untouched, and a NARRATIVE claim may still be published.
    # The mutation-authorising consequence is enforced exactly once, at the V2
    # envelope (`can_mutate`), which is the surface that authorises a write.
    _claim_class_receipt: dict[str, Any] | None = None
    try:
        from arifosmcp.core.claim_class_gate import (
            evaluate as _evaluate_claim_class_axis,
        )

        _cc_text = (
            claim_text
            or (_evidence.get("claim_text") if isinstance(_evidence, dict) else None)
            or (candidate if isinstance(candidate, str) else None)
            or (json_lib.dumps(candidate, sort_keys=True, default=str) if candidate else None)
            or ""
        )
        _cc_declared = claim_class or (
            _evidence.get("claim_class") if isinstance(_evidence, dict) else None
        )
        _claim_class_receipt = _evaluate_claim_class_axis(
            str(_cc_text)[:4000],
            _cc_declared,
            evidence=_evidence if isinstance(_evidence, dict) else None,
            session_id=session_id,
            source="arif_judge.verdict",
        )
        if isinstance(result, dict):
            result.setdefault("claim_class", _claim_class_receipt.get("class"))
            _cc_meta = result.setdefault("meta", {})
            if isinstance(_cc_meta, dict):
                _cc_meta.setdefault("claim_class", _claim_class_receipt.get("class"))
                # Pin the EXACT text the gate evaluated. Without this the V2
                # envelope re-derives a justification text from whatever field
                # it finds first and can evaluate a different string than the
                # judge did — same verdict, two answers. One text, one answer.
                _cc_meta.setdefault("claim_text", str(_cc_text)[:4000])
                _cc_meta["claim_class_gate"] = _claim_class_receipt
                if _claim_class_receipt.get("void_entry"):
                    _cc_meta["void_t"] = _claim_class_receipt["void_entry"]
            _cc_is_seal = "SEAL" in str(result.get("verdict", ""))
            if _cc_is_seal and not _claim_class_receipt.get("allowed_for_mutation"):
                result.setdefault("reasons", []).append(
                    "CLAIM_CLASS_GATE: verdict is SEAL but its justification class "
                    f"({_claim_class_receipt.get('class')}) is not action-eligible. "
                    "Publishable — not sufficient to justify a mutation on its own."
                )
    except Exception as _cc_exc:
        # Fail-soft for the verdict (judgment must not break), fail-closed for
        # mutation: an unevaluated justification denies can_mutate downstream.
        if isinstance(result, dict):
            result.setdefault("meta", {})["claim_class_gate_error"] = (
                f"{type(_cc_exc).__name__}: {_cc_exc}"
            )

    # ── SIMULATIVE DETECTION GATE (RSI EUREKA 2026-06-12, Forge #3) ──
    # F8 advisory: checks whether agent output is DESCRIBING or PERFORMING.
    # Never blocks — only attaches an advisory question to the result.
    # "Are you describing or performing?"
    try:
        from arifosmcp.runtime.simulative_detector import simulative_check

        _sim_text = candidate if isinstance(candidate, str) else str(candidate)
        _sim_result = simulative_check(_sim_text)
        if _sim_result and _sim_result.get("advisory_question"):
            if isinstance(result, dict):
                result.setdefault("meta", {})["simulative_check"] = {
                    "simulation_index": _sim_result["simulation_index"],
                    "verdict": _sim_result["verdict"],
                    "advisory_question": _sim_result["advisory_question"],
                    "gate_id": _sim_result.get("gate_id", "simulative_detector_N2"),
                }
                # F8 advisory: surface the question in reasons
                result.setdefault("reasons", []).append(
                    f"F8_SIMULATIVE: {_sim_result['advisory_question']}"
                )
            else:
                result.meta.setdefault("simulative_check", {})["simulation_index"] = _sim_result[
                    "simulation_index"
                ]
                result.meta.setdefault("simulative_check", {})["verdict"] = _sim_result["verdict"]
                result.meta.setdefault("simulative_check", {})["advisory_question"] = _sim_result[
                    "advisory_question"
                ]
                result.reasons.append(f"F8_SIMULATIVE: {_sim_result['advisory_question']}")
    except Exception:
        pass  # fail-soft: simulative detection never blocks deliberation

    # ── Attach operator gate + somatic state + maruah gate to result ──
    # The operator's readings are the judge's input, not the caller's business:
    # a verified agent is told that Arif's confirmation is advised, never what was
    # read. Anybody else is told nothing: that hint alone says how the operator is.
    # The readings go to the sealed payload below (predicted_state).
    well_sub = _evidence.get("well_substrate", {})
    if isinstance(result, dict):
        result.setdefault("meta", {})
        if (
            _standing_actor_verified
            and well_sub.get("coupled_verdict") == "HOLD"
            and well_sub.get("has_telemetry")
        ):
            result["meta"]["well_gate"] = "ARIF confirmation advised. Verdict stands."

        # ── Somatic state attachment (Gap 2) ──
        _somatic_val = _evidence.get("somatic_state")
        if _somatic_val:
            result["meta"]["somatic_state"] = _somatic_val

        # ── Maruah gate attachment (Gap 1) ──
        _maruah_gate_val = _evidence.get("maruah_gate")
        if _maruah_gate_val:
            result["meta"]["maruah_gate"] = _maruah_gate_val

        # ── Paradox quote enrichment + commentary (ATLAS333 Bridge §4, Path A 2026-07-30) ──
        _paradox_quotes_val = _evidence.get("paradox_quotes")
        if _paradox_quotes_val:
            # Raw JSON for downstream agent parsing (machine-readable)
            result["meta"]["paradox_quotes"] = _paradox_quotes_val
            # Formatted commentary block for human-readable output
            _commentary = _format_paradox_commentary(_paradox_quotes_val)
            if _commentary:
                result.setdefault("reasons", []).append(_commentary)
                result["meta"]["paradox_commentary"] = _commentary

        # ── 99 DERITA — Trauma topology overlay (L2, 2026-07-30) ──────────
        # Dual trigger: paradox axes + breached floors. Fires independently
        # of ATLAS333 — the human stakes are visible even on pure floor breach.
        _triggered_paradox_axes: list[str] = []
        if _paradox_quotes_val:
            _triggered_paradox_axes = list(
                {q.get("axis_label", "") for q in _paradox_quotes_val if q.get("axis_label")}
            )
        _breached_floors: list[str] = (
            list(_evidence.get("floors_violated", [])) if isinstance(_evidence, dict) else []
        )
        # Resolve derita for each triggered paradox axis and each breached floor
        _derita_vectors: list[dict] = []
        _seen_ids: set = set()
        for _axis in _triggered_paradox_axes:
            _dvs = resolve_derita_stakes(paradox_axis=_axis, max_results=2)
            for _dv in _dvs:
                if _dv.derita_id not in _seen_ids:
                    _derita_vectors.append(_dv.to_dict())
                    _seen_ids.add(_dv.derita_id)
        for _floor in _breached_floors:
            _dvs = resolve_derita_stakes(floor_breached=_floor, max_results=2)
            for _dv in _dvs:
                if _dv.derita_id not in _seen_ids:
                    _derita_vectors.append(_dv.to_dict())
                    _seen_ids.add(_dv.derita_id)
        if _derita_vectors:
            result["meta"]["derita_vectors"] = _derita_vectors
            # Build compact stakes summary for reasons[]
            _stakes_lines = ["─── 99 DERITA — WHAT IS AT STAKE ───", ""]
            for _dv in _derita_vectors[:6]:  # Cap at 6 for readability
                _stakes_lines.append(f"⚕ {_dv.get('derita_id', '?')}: {_dv.get('name', '?')}")
                _stakes_lines.append(f'   "{_dv.get("quote", "")}"')
                _stakes_lines.append(f"   — {_dv.get('author', 'Unknown')}")
                _stakes_lines.append(f"   {_dv.get('stakes', '')[:200]}...")
                _stakes_lines.append("")
            _stakes_lines.append("─── DITEMPA BUKAN DIBERI ⚒️ ───")
            result.setdefault("reasons", []).append("\n".join(_stakes_lines))

        # ── SCALAR FEED PROTOCOL (TASK-P2-03) ─────────────────────────────
        # Live measurement of the 5 canonical APEX scalars (G, C_dark, W³,
        # κ_r, ψ_le) plus the computed QDF composite. Attached to every
        # verdict's audit trail under meta["scalar_snapshot"].
        #
        # F9 anti-hantu: scalar measurement failure is NOT VOID. The judge
        # already issued a verdict based on its own reasoning; the snapshot
        # is an audit signal, not a constitutional breach. Any UNMEASURED
        # scalar publishes meta["scalar_warning"] so downstream consumers
        # know the verdict was rendered without full scalar coverage.
        #
        # F1 AMANAH: ScalarCollector is read-only. Snapshot is computed
        # from session/evidence/witness_log/vault_chain (all read paths).
        # No mutation; no new side effects on the verdict path.
        try:
            from arifosmcp.core.scalar_collector import (
                UNMEASURED_SOURCE as _UNMEASURED_SOURCE,
            )
            from arifosmcp.core.scalar_collector import ScalarCollector

            _scalar_collector = ScalarCollector(
                session_id=session_id,
                evidence=evidence if isinstance(evidence, dict) else None,
            )
            _scalar_snapshot = _scalar_collector.collect_snapshot()
        except Exception as _scalar_exc:
            # Fail-soft: a broken collector must NEVER crash the judge.
            # Surface the failure as UNMEASURED so the audit trail still
            # tells the truth (F2).
            _scalar_snapshot = {
                "scalars": {},
                "qdf": None,
                "qdf_source": _UNMEASURED_SOURCE,
                "all_measured": False,
                "unmeasured_keys": [],
                "collector_error": str(_scalar_exc),
            }

        result["meta"]["scalar_snapshot"] = _scalar_snapshot
        if not _scalar_snapshot.get("all_measured", False):
            result["meta"]["scalar_warning"] = (
                "One or more scalars unmeasured — verdict rendered without "
                "full APEX telemetry. F9 anti-hantu: missing scalars are "
                "logged, not fabricated. See scalar_snapshot.unmeasured_keys."
            )

        # ── W-4: Attach G-WELL governance to elevated-tier verdicts ───────────
        if _is_elevated_tier and "well_governance" in _evidence:
            gov = _evidence["well_governance"]
            result["meta"]["well_governance"] = gov
            if gov.get("g_well_verdict") == "INCOHERENT":
                result["meta"]["governance_gate"] = (
                    f"G-WELL INCOHERENT: {gov.get('governance_flags')} — "
                    "machine governance substrate flagged."
                    " ARIF confirmation required for C4/C5 actions."
                )
            elif gov.get("g_well_verdict") == "FRAGMENTED":
                result["meta"]["governance_advisory"] = (
                    f"G-WELL FRAGMENTED: {gov.get('governance_flags')} — "
                    "governance integrity stressed. Proceed with caution."
                )

    # ── SABAR cooldown awareness (Stage 2A: advisory) ──
    _apply_cooldown_awareness(result, cooldown_entry_id)

    # ── F13 SOVEREIGN RECEIPT: attach to verdict metadata ──────────────────
    # The sovereign receipt is recorded in every verdict where it was provided.
    # This creates an auditable chain: F13 confirmation → verdict → vault seal.
    # Without the receipt, F13 gates remain active (constitutional HOLD).
    if sovereign_receipt and sovereign_receipt.strip():
        _receipt_hash = f"sha256:{hashlib.sha256(sovereign_receipt.encode()).hexdigest()[:16]}"
        if isinstance(result, dict):
            result.setdefault("meta", {})["f13_sovereign_receipt"] = {
                "receipt_hash": _receipt_hash,
                "provided": True,
                "effect": "F13_SOVEREIGN_CONFIRMED",
                "note": "Sovereign (Arif) has explicitly confirmed this action. "
                "F13 gate waived per constitutional receipt path.",
            }
            result.setdefault("reasons", []).append(
                f"F13_SOVEREIGN_RECEIPT: {_receipt_hash} — "
                "sovereign confirmation recorded. Receipt authorizes a properly "
                "judged action; it does not convert an unresolved HOLD into SEAL."
            )
            # ── Constitutional integrity (2026-07-30 APEX subtraction) ─────
            # Historical defect (298ef83): `(action_tier … or True)` +
            # `_v_now in (HOLD, …)` rewrote any HOLD into SEAL whenever an
            # F13 receipt was present. That violated F2 TRUTH and F13:
            # a sovereign receipt authorizes a *passed* judgment; it must
            # not mechanically assert SEAL over unresolved HOLD.
            #
            # Law now:
            #   1. HOLD / VOID / SABAR / empty — receipt recorded only; verdict
            #      unchanged. Caller must re-judge with evidence until pass.
            #   2. ALLOW / OK (passed judgment) + explicit tier + explicit
            #      REVERSIBLE/ATTEST/OBSERVE + explicit LOW blast → may become
            #      SEAL and mint chain ids for arif_seal.
            #   3. SEAL already — mint chain ids if missing; never rewrite.
            #   4. No empty-string "safe" defaults. No `or True`.
            _v_now = str(result.get("verdict", "")).upper()
            _rev_u = str(reversibility_level or action_class or "").upper()
            _br_u = str(blast_radius or "").upper()
            _tier_ok = action_tier in ("sovereign", "c4", "c5")
            _attest_safe = _rev_u in ("REVERSIBLE", "ATTEST", "OBSERVE") and _br_u in (
                "LOW",
                "L1_LOCAL",
            )
            _passed_judgment = _v_now in ("SEAL", "ALLOW", "OK")
            if _v_now in ("HOLD", "VOID", "SABAR", ""):
                result.setdefault("meta", {})["f13_does_not_promote_hold"] = True
                result.setdefault("meta", {})["f13_deliberation_promoted_to_seal"] = False
            elif _passed_judgment and _tier_ok and _attest_safe:
                import hashlib as _hl

                _jbody = {
                    "verdict": "SEAL",
                    "session_id": session_id,
                    "actor_id": actor_id,
                    "candidate": (candidate or "")[:500],
                    "receipt_hash": _receipt_hash,
                    "seal_purpose": seal_purpose or "federation_state_attestation",
                    "prior_verdict": _v_now,
                }
                _jjson = json_lib.dumps(_jbody, sort_keys=True, separators=(",", ":"))
                _jsh = "sha256:" + _hl.sha256(_jjson.encode()).hexdigest()
                _cc = (
                    "cc_" + _hl.sha256(f"{actor_id}:{session_id}:{_jsh}".encode()).hexdigest()[:40]
                )
                if _v_now in ("ALLOW", "OK"):
                    result["verdict"] = "SEAL"
                    result.setdefault("meta", {})["f13_allow_confirmed_to_seal"] = True
                    result.setdefault("reasons", []).append(
                        f"F13 confirmed passed judgment {_v_now}→SEAL: {_cc}"
                    )
                else:
                    result.setdefault("meta", {})["f13_allow_confirmed_to_seal"] = False
                    result.setdefault("reasons", []).append(
                        f"F13 receipt attached to existing SEAL; chain {_cc}"
                    )
                result.setdefault("meta", {})["constitutional_chain_id"] = _cc
                result.setdefault("meta", {})["state_hash"] = _jsh
                result.setdefault("meta", {})["judge_state_hash"] = _jsh
                result.setdefault("meta", {})["f13_deliberation_promoted_to_seal"] = False
        if "f13_sovereign_receipt" in _evidence:
            result.setdefault("meta", {})["f13_operator_gate_waiver"] = _evidence[
                "f13_sovereign_receipt"
            ]

    verdict_str = str(result.get("verdict", ""))
    is_seal = "SEAL" in verdict_str

    # ── Self-annotating meta note (Path A restoration 2026-07-30) ──
    # FORGE 2026-07-04: 11 paradox anchors removed (ABC falsifier: commentary
    # not enforcement). PATH A 2026-07-30: ATLAS333 quotes RESTORED as active
    # commentary — injected into reasons[] alongside verdict. Quotes are triggered
    # via GPV paradox activation and formatted with Malay motto + antithesis.
    # Commentary only, never mutates verdict. Floor gates F1/F2/F6/F9/F11/F13
    # remain the executable hard gates.
    if isinstance(result, dict):
        result.setdefault("meta", {})["paradox_anchor_status"] = (
            "RESTORED_2026-07-30_PATH_A - ATLAS333 quotes active as commentary. "
            "Original 11 anchors at docs/canon/paradox_anchors.md. "
            "Quotes triggered via GPV, formatted with motto + antithesis. "
            "Commentary only — floor gates remain primary enforcement."
        )
        # R-1 single-writer (F13 FIX R-1, 2026-09-22): out carries the
        # postcondition-passed judgment; result carries ALL governance gates.
        # Seed result.verdict from the judgment (fill-if-absent — a gate that
        # already wrote HOLD wins) BEFORE the freeze and the
        # VerdictOutput(**result) return, so root == result == zen by
        # construction instead of falling to the out-only early return or the
        # None-forces-HOLD fallback that manufactured VERDICT_FIELD_DIVERGENCE.
        # F2 self-fix (2026-09-22): `out` is undefined on the result-only
        # path (NameError → VOID fallback, observed live 22:07) — best-effort,
        # path-safe; result-only paths already carry their own verdict.
        if isinstance(result, dict):
            try:
                from arifosmcp.composer import seed_result_verdict as _seed_rv

                try:
                    _seed_judgment = str(getattr(out, "verdict", "") or "")
                    _out_defined = True
                except NameError:
                    _seed_judgment = ""
                    _out_defined = False
                # R-1 evidence line: which branch ran, what the judgment was,
                # what result carried before the seed. WARNING deliberately —
                # INFO is suppressed by the logger config.
                logger.warning(
                    "R1 seed: out_defined=%s judgment=%r result_verdict_before=%r",
                    _out_defined,
                    _seed_judgment,
                    result.get("verdict"),
                )
                if _seed_judgment:
                    _seed_rv(result, _seed_judgment)
            except Exception:
                pass  # seed is best-effort — never break the verdict path
        # Zen Apex: freeze DecisionCore + optional witness AFTER verdict.
        # Witness is presentation only — never mutates verdict/floors.
        try:
            from arifosmcp.composer import attach_zen_witness_to_result

            result = attach_zen_witness_to_result(result, stage="999_RECEIPT")
        except Exception:
            result.setdefault("meta", {})["quote_resolution_status"] = "UNAVAILABLE"

    # ── Conflict Resolution ──────────────────────────────────────────────
    # Only this organ has spoken, so there is no conflict to resolve. This used
    # to pit every verdict against an invented human "888_HOLD", report the human
    # as the winner, and count that as a witness in the sealed receipt.
    # core/conflict_resolver.py is for when a second organ really answers.
    _conflict_result: dict[str, Any] = {"conflict_resolved": False, "conflict_resolution": "none"}
    result.setdefault("meta", {})["conflict_resolution"] = _conflict_result

    if vault_entry_id and is_seal:
        try:
            from arifosmcp.tools.vault import arif_seal

            payload_dict = {
                "tool": "arif_judge",
                "candidate": candidate,
                "verdict": result.get("verdict", ""),
                "constitutional_chain_id": result.get("meta", {}).get("constitutional_chain_id"),
                "state_hash": result.get("meta", {}).get("state_hash"),
                "conflict_resolved": _conflict_result.get("conflict_resolved", False),
                "conflict_resolution": _conflict_result.get("conflict_resolution", "none"),
                "latency_ms": result.get("meta", {}).get("latency_ms", 0),
                "within_budget": result.get("meta", {}).get("within_budget", True),
                "predicted_state": {
                    "well_score": well_sub.get("well_score"),
                    "human_ready": well_sub.get("human_ready"),
                    "clarity": well_sub.get("clarity"),
                    "runtime_drift": _evidence.get("vitals", {}).get("runtime_drift", False),
                    "floors_checked": list(_evidence.get("floors_checked", [])),
                    "floors_violated": list(_evidence.get("floors_violated", [])),
                    # ── Vitals keys in 1:1 parity with arif_measure(mode='vitals') ──
                    "g_score": _evidence.get("vitals", {}).get("g_score"),
                    "delta_S": _evidence.get("vitals", {}).get("delta_S"),
                    "omega": _evidence.get("vitals", {}).get("omega"),
                    "psi_le": _evidence.get("vitals", {}).get("psi_le"),
                    "predicted_at": datetime.now(UTC).isoformat(),
                },
            }

            # ── ECHO/PaW SCHEMA PARITY VALIDATION ──────────────────────────
            # Before sealing, verify that prediction keys and observation keys
            # are from the same deterministic schema. Semantic translation in
            # the delta path introduces ΔS > 0 (F2 TRUTH violation risk).
            _predicted = payload_dict["predicted_state"]
            _observed = {
                **_evidence.get("vitals", {}),
                **well_sub,
                "floors_checked": list(_evidence.get("floors_checked", [])),
                "floors_violated": list(_evidence.get("floors_violated", [])),
            }
            _schema_parity = _validate_schema_parity(_predicted, _observed)
            if _schema_parity.get("schema_drift") or _schema_parity.get("warning"):
                result.setdefault("meta", {})["schema_parity"] = _schema_parity
                result.setdefault("reasons", []).append(
                    f"SCHEMA_PARITY: {_schema_parity.get('warning', 'schema validation triggered')}"
                )

            seal_result = await arif_seal(
                mode="seal",
                payload=json_lib.dumps(payload_dict),
                session_id=session_id,
                actor_id=actor_id,
                constitutional_chain_id=constitutional_chain_id,
                judge_state_hash=result.get("meta", {}).get("state_hash"),
                cooldown_entry_id=cooldown_entry_id,
                evidence_sha=vault_entry_id,  # L1→L2 bridge: vault entry IS the execution DAG node
            )
            if "meta" not in result:
                result["meta"] = {}
            result["meta"]["vault_sealed"] = True
            result["meta"]["vault_entry_id"] = getattr(seal_result, "entry_id", vault_entry_id)

            # ── Structured vault receipt (I1 bridge) ──────────────────────
            # Wire create_and_seal_receipt() for hash-chained provenance.
            # This runs alongside arif_seal() — additive, not replacement.
            # Produces a VaultReceipt with SHA-256 chain + Lamport clock
            # for tamper-evident audit trail.
            try:
                _verdict_hash = hashlib.sha256(
                    json_lib.dumps(result.get("verdict", ""), sort_keys=True).encode()
                ).hexdigest()
                _intent_hash = hashlib.sha256(
                    json_lib.dumps(
                        candidate if isinstance(candidate, str) else str(candidate)[:2000],
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
                # F2 TRUTH: resolve real identity before minting receipt.
                _sess_ctx_j = None
                try:
                    from arifosmcp.runtime.tools import get_session as _gs_j

                    _sess_ctx_j = _gs_j(session_id) if session_id else None
                except Exception:
                    logger.exception("suppressed exception", exc_info=True)
                _rsid_j, _ractor_j = resolve_receipt_identity(
                    session_id=session_id,
                    actor_id=actor_id,
                    session_context=_sess_ctx_j,
                )
                _receipt = create_and_seal_receipt(
                    session_id=_rsid_j,
                    actor_id=_ractor_j,
                    organ_id=(_evidence.get("organ_id") if isinstance(_evidence, dict) else None)
                    or "arifOS",
                    intent_summary=(str(candidate)[:200] if candidate else "judge verdict"),
                    intent_hash=_intent_hash,
                    requested_authority=action_tier or "standard",
                    pre_state_hash=result.get("meta", {}).get("state_hash", ""),
                    decision=result.get("verdict", "UNKNOWN"),
                    verdict_hash=_verdict_hash,
                    floors_evaluated=list(_evidence.get("floors_checked", [])),
                    floors_violated=list(_evidence.get("floors_violated", [])),
                    conflict_resolved=_conflict_result.get("conflict_resolved", False),
                    conflict_resolution=_conflict_result.get("conflict_resolution", "none"),
                    decision_class=decision_class_latency.value,
                    latency_ms=result.get("meta", {}).get("latency_ms", 0),
                    within_budget=result.get("meta", {}).get("within_budget", True),
                    witness_count=0,  # the judge is the author, not a witness
                )
                result["meta"]["receipt_id"] = _receipt.receipt_id
                result["meta"]["receipt_hash"] = _receipt.receipt_hash
                result["meta"]["receipt_chain_ok"] = True
            except Exception:
                # Vault receipt is additive — never block the primary seal on receipt failure
                result["meta"]["receipt_chain_ok"] = False
        except Exception:
            if "meta" not in result:
                result["meta"] = {}
            result["meta"]["vault_sealed"] = False

    # Semantic output fix: ensure amanah_proof validates for VerdictOutput (7-tool E2E)
    if "amanah_proof" in result and isinstance(result.get("amanah_proof"), dict):
        try:
            from arifosmcp.schemas.verdict import AmanahProof

            result["amanah_proof"] = AmanahProof(**result["amanah_proof"])
        except Exception:
            result["amanah_proof"] = AmanahProof()

    # Z5b — Reality Ledger auto-witness (non-blocking, fail-safe)
    try:
        _actor = result.get("actor", "unknown") if isinstance(result, dict) else "unknown"
        _verdict = result.get("verdict", "HOLD") if isinstance(result, dict) else "HOLD"
        _session = result.get("session_id", "unknown") if isinstance(result, dict) else "unknown"
        # Z5 REALITY ANCHOR — extract falsifiable predictions (non-blocking)
        _predictions = {}
        try:
            from arifosmcp.core.reality_anchors import extract_prediction

            _predictions = extract_prediction(result if isinstance(result, dict) else {})
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        write_reality_event(
            actor=str(_actor),
            event_type="arif_judge",
            session_id=str(_session),
            verdict=str(_verdict),
            summary=f"arif_judge verdict: {_verdict}",
            action_class="judge",
            evidence={
                "call_hash": result.get("call_hash", "") if isinstance(result, dict) else "",
                "falsifiable_predictions": _predictions,
            },
        )
    except Exception:
        pass  # Ledger write must never block governance verdict

    # ── F3/F8 INJECTION: Surface g_score and quad_witness for A-FORGE FloorEnforcer ──
    if isinstance(result, dict):
        # g_score from evidence vitals (already computed by arif_measure)
        result.setdefault("g_score", _evidence.get("vitals", {}).get("g_score"))
        # quad_witness from evidence if available, else compute from available witnesses
        _witness = _evidence.get("witness", {}) or _evidence.get("quad_witness", {})
        if isinstance(_witness, dict):
            h = _witness.get("human", _witness.get("H", 0))
            a = _witness.get("ai", _witness.get("A", 0))
            e = _witness.get("earth", _witness.get("E", 0))
            v = _witness.get("verifier", _witness.get("V", 0))
            if h > 0 and a > 0 and e > 0 and v > 0:
                from core.shared.physics import W_4

                result["quad_witness"] = W_4(h, a, e, v)
                result["witness_breakdown"] = {"human": h, "ai": a, "earth": e, "verifier": v}

    # ── HIB PRECEDENT SURFACING & ENFORCEMENT (scar→skill wire) ──────────
    if _precedent_advisory and isinstance(result, dict):
        _dict_hib_enforce, _dict_hib_reason = _should_enforce_hib_hold(_precedent_advisory)
        _prec_dict = {
            "queried": True,
            "tau_max": _precedent_advisory.get("tau_max", 0.0),
            "matched_rules": _precedent_advisory.get("matched_rules", []),
            "hold_for_888": bool(_precedent_advisory.get("hold_for_888")),
            "advisory_only": not _dict_hib_enforce,
            "enforced": _dict_hib_enforce,
        }
        if _dict_hib_enforce:
            _raw_rv = result.get("verdict") or result.get("_code") or ""
            _orig_rv = str(getattr(_raw_rv, "value", _raw_rv) or "").upper()
            if _orig_rv in ("SEAL", "ALLOW", "OK", "PASS", "SABAR"):
                _prec_dict["verdict_mutated_from"] = _orig_rv
                result["verdict"] = "HOLD"
                result["status"] = "held"
                if "_code" in result or _precedent_advisory.get("hold_for_888"):
                    result["_code"] = "888_HOLD"
                _rlist = list(result.get("reasons") or [])
                _rlist.append(f"HIB_PRECEDENT_HOLD ({_dict_hib_reason}): forced HOLD")
                result["reasons"] = _rlist
        result.setdefault("precedent", _prec_dict)
    elif isinstance(result, dict):
        result.setdefault("precedent", {"queried": True, "matched": False})

    if isinstance(result, dict):
        # No model is called on this path; code that adds one sets this itself.
        result.setdefault("llm_consulted", False)
        if "meta" in result and isinstance(result["meta"], dict):
            result["meta"].setdefault("llm_consulted", False)
        else:
            result["meta"] = {"llm_consulted": False}

    try:
        return _echo_standing(VerdictOutput(**result))
    except Exception:
        # Robust fallback for incomplete semantic outputs or plumbing during E2E (7-tool facade)
        # R-1 (2026-09-22): None-safe — `result.get("verdict", "HOLD")` returns
        # None when the key EXISTS as None, which then failed the tuple check
        # and silently forced HOLD. Absence falls back; a real judgment never
        # does (seed_result_verdict runs before this point).
        v = (result.get("verdict") or "HOLD") if isinstance(result, dict) else "HOLD"
        if v not in ("SEAL", "SABAR", "VOID", "HOLD", "PARADOX_HOLD"):
            v = "HOLD"
        r = (
            result.get("reasons", ["semantic normalization fallback"])
            if isinstance(result, dict)
            else ["semantic normalization fallback"]
        )
        return _echo_standing(
            VerdictOutput(verdict=v, reasons=r if isinstance(r, list) else [str(r)])
        )


def _apply_cooldown_awareness(result: dict, cooldown_entry_id: str | None) -> None:
    """Check cooldown state and enforce SABAR. Stage 2B: SEAL blocked when cooling incomplete."""
    if cooldown_entry_id is None:
        return

    try:
        from arifosmcp.core.cooldown_engine import get_cooldown_engine

        engine = get_cooldown_engine()
        entry = engine.check(cooldown_entry_id)

        if "meta" not in result:
            result["meta"] = {}

        if entry is None:
            result["meta"]["sabar_cooldown"] = {
                "cooldown_entry_id": cooldown_entry_id,
                "status": "not_found",
                "note": "cooldown entry not found — proceeding without cooldown verification",
            }
            return

        cooldown_info = {
            "cooldown_entry_id": cooldown_entry_id,
            "verdict": entry.verdict,
            "remaining_hours": round(entry.remaining_hours, 1),
            "tri_witness_count": entry.tri_witness.count,
            "tri_witness_complete": entry.tri_witness.is_complete,
        }

        if entry.verdict == "SEAL":
            cooldown_info["status"] = "cooled"
            cooldown_info["note"] = "cooldown complete + witnessed — SEAL eligible"
        elif entry.verdict == "VOID":
            cooldown_info["status"] = "voided"
            cooldown_info["note"] = f"cooldown entry voided: {entry.void_reason}"
        elif entry.is_expired:
            cooldown_info["status"] = "expired"
            cooldown_info["note"] = "cooldown expired — auto-VOID applied"
        else:
            cooldown_info["status"] = "pending"
            cooldown_info["note"] = (
                f"SABAR: cooling incomplete ({entry.remaining_hours:.1f}h remaining, "
                f"{entry.tri_witness.count}/3 witnesses)."
            )

            # Stage 2B: hard enforcement — SEAL downgraded to SABAR when cooling incomplete
            verdict = str(result.get("verdict", ""))
            if "SEAL" in verdict:
                result["verdict"] = "SABAR"
                cooldown_info["enforcement"] = (
                    f"SABAR enforced — SEAL blocked. "
                    f"Return in {entry.remaining_hours:.1f}h with {3 - entry.tri_witness.count} "
                    "more witness(es) to unlock SEAL."
                )

        result["meta"]["sabar_cooldown"] = cooldown_info

    except Exception:
        if "meta" not in result:
            result["meta"] = {}
        result["meta"]["sabar_cooldown"] = {
            "cooldown_entry_id": cooldown_entry_id,
            "status": "unavailable",
            "note": "cooldown engine not reachable — proceeding without verification",
        }


# Backward compatibility alias
arif_judge_deliberate = arif_judge


# S3c (PLAN-2026-11-10-Q1, ARIF GO S3c): OS-1 canary — dry-run receipt
# emission on arif_judge outcomes (env-gated, default off, zero ingest).
from arifosmcp.runtime.os1_canary import wrap_mutate_verbs as _os1_wrap_mutate

arif_judge = _os1_wrap_mutate(arif_judge)
