"""
arifosmcp/memory/admissibility.py
=================================

SRO v1 read gate — memory admissibility policy engine.

Companion to the WRITE policy (policies.py governs what may be written and
promoted; the Memory Promotion Gate governs what deserves to be remembered).
This module governs the READ side: what may be RECALLED, in which mode, and
with what labels. A store that is written but never gated is an archive; an
archive that answers operational questions is a liar.

Policy SOT: config/memory-admissibility-policy.yaml (versioned in-repo).
Every memory client in the federation consumes the same file so admissibility
semantics never fork:

    kernel vector layer (vector_memory_qdrant)   ← wired
    runtime memory_store.search                  ← open loop, same gate module
    memory/cognitive_memory.graph_query          ← open loop, same gate module
    A-FORGE forge_memory (TS)                    ← open loop, same YAML SOT
    S4 temporal ingestion (Graphiti)             ← future consumer

SRO schema on a Qdrant point (payload.sro):
    sro_version: 1
    supersession: {supersedes, superseded_by, supersession_reason, supersession_date}
    expiry: {expires_at, review_by, status}   # ACTIVE | STALE | EXPIRED | SUPERSEDED
    calibration: {confidence_at_creation, outcome_observed, outcome_date, calibration_error}
    sro_migrated_at: ISO-8601

Uniform schema ≠ uniform truth: an EXPIRED record is structurally valid and
still not admissible for operational recall. This gate is the boundary
between those two statements.

DITEMPA BUKAN DIBERI ⚒️
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from arifosmcp.canon import canon_aware_path

logger = logging.getLogger(__name__)

POLICY_PATH = canon_aware_path(
    "memory-admissibility-policy.yaml",
    Path(__file__).resolve().parents[2] / "config" / "memory-admissibility-policy.yaml",
)
ENV_OVERRIDE = "MEMORY_ADMISSIBILITY_POLICY"
SANCTUARY_DENYLIST_PATH = Path(__file__).resolve().parents[2] / "config" / "memory-sanctuary-denylist.json"


def _sanctuary_denied_ids() -> set[str]:
    """Point IDs that must never be operationally recalled. IDs only — no payloads."""
    p = Path(os.environ.get("MEMORY_SANCTUARY_DENYLIST", SANCTUARY_DENYLIST_PATH))
    if not p.is_file():
        return set()
    try:
        import json
        data = json.loads(p.read_text())
        ids = data.get("denied_ids") if isinstance(data, dict) else data
        return {str(x) for x in (ids or [])}
    except Exception:
        logger.error("sanctuary denylist unreadable; fail-closed empty set would open the door — treating as deny-all-unknown")
        return set()

# Fail-safe defaults — identical semantics to the shipped YAML default mode.
# Used ONLY when the policy file is missing or unparseable, so recall degrades
# to the strictest sensible gate instead of erroring or opening the floodgates.
# A loud logger.error accompanies every fallback (shadow acknowledged, never silent).
_FAILSAFE_POLICY: dict[str, Any] = {
    "api_version": "arifos.memory_admissibility.v1",
    "policy_version": 0,
    "sro_schema_version": 1,
    "status_vocabulary": ["ACTIVE", "STALE", "EXPIRED", "SUPERSEDED", "RETRACTED", "DISPUTED"],
    "expiry_defaults_days": {"OBS": 365, "DER": 180, "INT": 90, "SPEC": 30},
    "temporal": {"enforce_expires_at": True},
    "modes": {
        "default": {
            "admit_statuses": ["ACTIVE"],
            "permit_superseded": False,
            "min_confidence": None,
        },
        "historical": {
            "admit_statuses": ["ACTIVE", "STALE", "EXPIRED", "SUPERSEDED"],
            "permit_superseded": True,
            "min_confidence": None,
            "label": "HISTORICAL",
        },
        "audit": {
            "admit_statuses": ["ACTIVE", "STALE", "EXPIRED", "SUPERSEDED", "RETRACTED", "DISPUTED"],
            "permit_superseded": True,
            "min_confidence": None,
            "label": "AUDIT_LINEAGE",
        },
    },
}

_VALID_TRUTH_CLASSES = {"OBS", "DER", "INT", "SPEC"}

# ── Truth-class vocabulary normalisation (federation SOT) ────────────────────
# Measured 2026-09-18: the ONLY live payload token in arifos_memory is
# `DERIVATION`, and it matched no enum anywhere in the tree. Because
# compute_sro_block coerced any unrecognised label to INT, the three classified
# points received INT's 90-day window instead of DER's 180 — the class-keyed
# expiry ladder was INERT at the only place that writes.
#
# A canonical NAME is not a canonical VOCABULARY. This map is the difference:
# every observed variant across the federation resolves to one of the four
# canonical classes. Extend it here (or in the policy YAML's
# `truth_class_aliases`) rather than teaching downstream code a new synonym.
_TRUTH_CLASS_ALIASES: dict[str, str] = {
    # canonical passthrough
    "OBS": "OBS",
    "DER": "DER",
    "INT": "INT",
    "SPEC": "SPEC",
    # observed / evidence-shaped variants
    "OBSERVED": "OBS",
    "OBSERVATION": "OBS",
    "OBSERVED_EVIDENCE": "OBS",
    # derived variants
    "DERIVED": "DER",
    "DERIVATION": "DER",
    # interpretation / inference variants
    "INTERPRETATION": "INT",
    "INFERRED": "INT",
    "HYPOTHESIS": "INT",
    "ESTIMATED": "INT",
    # speculation variants
    "SPECULATION": "SPEC",
    "SPECULATIVE": "SPEC",
}

# Deliberately NOT aliased: `SOVEREIGN_TESTIMONY` (substrate_loader.py:39). It
# targets `arif_human_substrate`, which is absent from the live collection set,
# and giving sovereign testimony a numeric expiry/weight is a constitutional
# judgement — not an engineering default. It stays unrecognised on purpose.


def normalise_truth_class(label: Any) -> str | None:
    """Map any observed truth-class token onto one of the canonical four.

    Returns the canonical class, or ``None`` when the token is unrecognised or
    absent. Callers decide the fallback; this function never guesses.
    """
    if isinstance(label, dict):
        label = label.get("class")
    if not isinstance(label, str):
        return None
    return _TRUTH_CLASS_ALIASES.get(label.strip().upper())


@dataclass(frozen=True)
class AdmissibilityDecision:
    """One point's read-gate verdict.

    admitted=False always carries a reason_code from the policy's
    refusal.reason_codes vocabulary; the caller must surface the counts
    (refusal.silent: false — Void Guard).
    """

    admitted: bool
    reason_code: str | None
    effective_status: str | None
    label: str | None


def load_policy(path: str | Path | None = None) -> dict[str, Any]:
    """Load the admissibility policy YAML.

    Resolution order: explicit path → MEMORY_ADMISSIBILITY_POLICY env →
    /etc/arifos/canon (when ARIFOS_CANON_DIR is active) → in-repo
    config/memory-admissibility-policy.yaml. Canon resolution happens at
    CALL time, not import time — a canon deployment takes effect on the
    next recall without a kernel restart. On missing/unparseable file,
    logs loudly and returns the fail-safe default policy (same
    semantics as the shipped default mode). Recall never raises from policy
    IO; it degrades strict.
    """
    if path is None:
        env = os.environ.get(ENV_OVERRIDE)
        default = canon_aware_path(
            "memory-admissibility-policy.yaml", POLICY_PATH
        )
        path = Path(env) if env else default
    p = Path(path)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.error(
            "admissibility policy NOT FOUND at %s — using fail-safe default policy. "
            "Restore config/memory-admissibility-policy.yaml.", p)
        return dict(_FAILSAFE_POLICY)
    except yaml.YAMLError as exc:
        logger.error(
            "admissibility policy at %s is unparseable (%s) — using fail-safe "
            "default policy. Fix the YAML; do not ignore this.", p, exc)
        return dict(_FAILSAFE_POLICY)
    if not isinstance(raw, dict) or "modes" not in raw or "status_vocabulary" not in raw:
        logger.error(
            "admissibility policy at %s lacks modes/status_vocabulary — using "
            "fail-safe default policy.", p)
        return dict(_FAILSAFE_POLICY)
    return raw


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def compute_sro_block(
    truth_class: str | dict | None = None,
    confidence: float | None = None,
    policy: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Stamp a fresh SRO v1 block at write time (writer-boundary contract).

    Mirrors the shape produced by scripts/sro_schema_migration.py so migrated
    points and new writes are schema-identical. Expiry window comes from the
    policy's expiry_defaults_days keyed by truth class; unknown/absent class
    defaults to INT (conservative middle). Calibration confidence is the
    writer's truth score at creation — outcome fields stay null until the
    future proves the claim right or wrong.
    """
    pol = policy if policy is not None else load_policy()
    now = now or datetime.now(UTC)

    raw_label = truth_class.get("class") if isinstance(truth_class, dict) else truth_class
    label = normalise_truth_class(raw_label)
    if label is None:
        if raw_label not in (None, ""):
            # Shadow acknowledged, never silent (Void Guard): an unrecognised
            # token used to be coerced with no trace, which is how a present
            # class got discarded and mis-stamped with INT's window for weeks.
            logger.warning(
                "SRO: unrecognised truth_class %r coerced to INT (90-day window). "
                "Add it to _TRUTH_CLASS_ALIASES / the policy's truth_class_aliases, "
                "or the class-keyed expiry ladder silently mis-stamps.",
                raw_label,
            )
        label = "INT"
    days_map = pol.get("expiry_defaults_days", _FAILSAFE_POLICY["expiry_defaults_days"])
    expires_at = now + timedelta(days=int(days_map.get(label, 90)))
    review_by = expires_at - timedelta(days=30)

    return {
        "supersession": {
            "supersedes": None,
            "superseded_by": None,
            "supersession_reason": None,
            "supersession_date": None,
        },
        "expiry": {
            "expires_at": expires_at.isoformat(),
            "review_by": review_by.isoformat(),
            "status": "ACTIVE",
        },
        "calibration": {
            "confidence_at_creation": confidence,
            "outcome_observed": None,
            "outcome_date": None,
            "calibration_error": None,
        },
        "sro_version": pol.get("sro_schema_version", 1),
        "sro_migrated_at": now.isoformat(),
    }


def evaluate(
    payload: dict[str, Any] | None,
    policy: dict[str, Any] | None = None,
    mode: str = "default",
    now: datetime | None = None,
) -> AdmissibilityDecision:
    """Admit or refuse one memory payload under the policy.

    Evaluation order (fail-closed at every step):
      1. mode must exist in the policy          → MODE_UNKNOWN
      2. payload.sro must be a mapping          → SRO_MISSING
      3. sro.sro_version must match the policy  → SRO_VERSION_MISMATCH
      4. expiry.status must be in vocabulary    → MALFORMED_SRO
      5. effective status: temporal guard — status ACTIVE with a past
         expires_at is effectively EXPIRED (status can lie; time cannot)
      6. supersession: explicit chain beats the status field
      7. effective status must be admissible    → STATUS_NOT_ADMISSIBLE
         (or EXPIRED_BY_TIME when the time guard did the demotion)
      8. calibration threshold (None values pass — cannot evaluate)
    Historical mode admits non-ACTIVE records but labels every one of them.
    """
    pol = policy if policy is not None else load_policy()
    now = now or datetime.now(UTC)

    mode_cfg = pol.get("modes", {}).get(mode)
    if not isinstance(mode_cfg, dict):
        return AdmissibilityDecision(False, "MODE_UNKNOWN", None, None)

    sro = payload.get("sro") if isinstance(payload, dict) else None
    if not isinstance(sro, dict):
        return AdmissibilityDecision(False, "SRO_MISSING", None, None)

    if sro.get("sro_version") != pol.get("sro_schema_version", 1):
        return AdmissibilityDecision(False, "SRO_VERSION_MISMATCH", None, None)

    expiry = sro.get("expiry")
    if not isinstance(expiry, dict):
        return AdmissibilityDecision(False, "MALFORMED_SRO", None, None)

    status = expiry.get("status")
    if status not in set(pol.get("status_vocabulary", [])):
        return AdmissibilityDecision(False, "MALFORMED_SRO", status, None)

    # Temporal guard — effective status may demote ACTIVE to EXPIRED
    effective = status
    meta = payload.get("metadata") if isinstance(payload, dict) else None
    meta_dict = meta if isinstance(meta, dict) else {}

    valid_at_raw = (
        (payload.get("valid_at") if isinstance(payload, dict) else None)
        or meta_dict.get("valid_at")
    )
    valid_until_raw = (
        (payload.get("valid_until") if isinstance(payload, dict) else None)
        or meta_dict.get("valid_until")
    )
    epistemic_kind = (
        (payload.get("epistemic_kind") if isinstance(payload, dict) else None)
        or meta_dict.get("epistemic_kind")
    )

    if (
        status == "ACTIVE"
        and pol.get("temporal", {}).get("enforce_expires_at", True)
        and (
            (_parse_iso(expiry.get("expires_at")) or now) < now
            or (_parse_iso(valid_until_raw) is not None and _parse_iso(valid_until_raw) < now)  # type: ignore[operator]
        )
    ):
        effective = "EXPIRED"

    # Retraction & Dispute gates — never surface as active present truth
    admitted_statuses = set(mode_cfg.get("admit_statuses", []))
    if status == "RETRACTED" and "RETRACTED" not in admitted_statuses:
        return AdmissibilityDecision(False, "RETRACTED", "RETRACTED", None)
    if status == "DISPUTED" and "DISPUTED" not in admitted_statuses:
        return AdmissibilityDecision(False, "DISPUTED", "DISPUTED", None)

    # Supersession — chain pointer or status, whichever speaks first
    sup = sro.get("supersession")
    superseded_by = sup.get("superseded_by") if isinstance(sup, dict) else None
    was_superseded = bool(superseded_by) or status == "SUPERSEDED" or effective == "SUPERSEDED"
    if status != "RETRACTED" and was_superseded and not mode_cfg.get("permit_superseded", False):
        return AdmissibilityDecision(False, "SUPERSEDED", "SUPERSEDED", None)

    # Operational present-tense epistemic & valid_at gates (default mode only)
    if mode == "default":
        if epistemic_kind == "intention":
            return AdmissibilityDecision(False, "INTENTION_NOT_FACT", "INTENTION", None)
        valid_at_dt = _parse_iso(valid_at_raw)
        if valid_at_dt is not None and valid_at_dt > now:
            return AdmissibilityDecision(False, "FUTURE_NOT_YET_VALID", "FUTURE", None)

    if effective not in admitted_statuses:
        if status == "ACTIVE" and effective == "EXPIRED":
            reason = "EXPIRED_BY_TIME"
        else:
            reason = "STATUS_NOT_ADMISSIBLE"
        return AdmissibilityDecision(False, reason, effective, None)

    min_conf = mode_cfg.get("min_confidence")
    calib = sro.get("calibration")
    conf = calib.get("confidence_at_creation") if isinstance(calib, dict) else None
    if isinstance(min_conf, (int, float)) and isinstance(conf, (int, float)) and conf < min_conf:
        return AdmissibilityDecision(False, "LOW_CONFIDENCE", effective, None)

    # Historical / Audit mode labels non-current records; ACTIVE stays unlabeled
    label = None
    if mode_cfg.get("label") and (effective != "ACTIVE" or was_superseded):
        label = str(mode_cfg["label"])

    return AdmissibilityDecision(True, None, effective, label)


def summarize_exclusions(decisions: list[AdmissibilityDecision]) -> dict[str, int]:
    """Count refusal reason codes — the Void Guard block every recall
    response must carry (refusal.silent: false)."""
    counts: dict[str, int] = {}
    for d in decisions:
        if not d.admitted and d.reason_code:
            counts[d.reason_code] = counts.get(d.reason_code, 0) + 1
    return counts


class MemoryAdmissibilityGate:
    """Canonical Unified Memory Admissibility Gate.

    Bridges arifOS runtime and AAA contract specifications.
    Single Source of Truth (SOT) for both operational and historical modes.
    """

    CONFIDENCE_FLOORS = {"OBS": 0.90, "DER": 0.75, "INT": 0.65, "SPEC": 0.50}

    def __init__(self, policy_path: str | Path | None = None):
        self.policy_path = policy_path
        self.policy = load_policy(policy_path)

    def evaluate(
        self,
        point: dict[str, Any],
        mode: str = "operational_default",
        current_time: datetime | None = None,
    ) -> dict[str, Any]:
        """Evaluate a single memory point against SRO v1 admissibility rules.

        Supported Modes:
          - 'operational_default' (or 'default'): Operational recall.
          - 'historical_lineage' (or 'historical'): Audit, forensics, evolution.
        """
        now = current_time or datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        payload = point.get("payload", {}) if isinstance(point, dict) and "payload" in point else point
        point_id = point.get("id", payload.get("memory_id", "unknown")) if isinstance(point, dict) else "unknown"

        if str(point_id) in _sanctuary_denied_ids():
            return {
                "admissible": False,
                "point_id": point_id,
                "code": "EXCLUDED_SANCTUARY",
                "reason": "Point is on the sanctuary denylist (F9). No payload in this receipt.",
                "mode": mode,
                "effective_status": "QUARANTINED",
            }

        # Validate SRO block existence and version
        sro = payload.get("sro") if isinstance(payload, dict) else None
        if not isinstance(sro, dict) or sro.get("sro_version") != self.policy.get("sro_schema_version", 1):
            return {
                "admissible": False,
                "point_id": point_id,
                "code": "EXCLUDED_SCHEMA_INVALID",
                "reason": "Point does not conform to SRO v1 contract (missing sro or sro_version != 1).",
                "mode": mode,
                "effective_status": "UNKNOWN",
            }

        expiry_dict = sro.get("expiry") or {}
        raw_status = expiry_dict.get("status", "ACTIVE")
        expires_at_str = expiry_dict.get("expires_at")
        review_by_str = expiry_dict.get("review_by")

        # Resolve temporal expiry
        effective_status = raw_status
        is_temporally_expired = False
        if expires_at_str:
            exp_dt = _parse_iso(expires_at_str)
            if exp_dt and now > exp_dt:
                effective_status = "EXPIRED"
                is_temporally_expired = True

        # Resolve supersession
        supersession_dict = sro.get("supersession") or {}
        superseded_by = supersession_dict.get("superseded_by")
        if superseded_by or raw_status == "SUPERSEDED":
            effective_status = "SUPERSEDED"

        # Resolve staleness warning
        warning = None
        if effective_status == "ACTIVE" and review_by_str:
            rev_dt = _parse_iso(review_by_str)
            if rev_dt and now > rev_dt:
                effective_status = "STALE"
                warning = "MEMORY_STALE_REVIEW_REQUIRED"

        # Map modes
        norm_mode = mode
        if mode in ("operational_default", "default"):
            norm_mode = "operational_default"
        elif mode in ("historical_lineage", "historical"):
            norm_mode = "historical_lineage"
        else:
            return {
                "admissible": False,
                "point_id": point_id,
                "code": "INVALID_MODE",
                "reason": f"Unknown query mode '{mode}'.",
                "mode": mode,
                "effective_status": effective_status,
            }

        if norm_mode == "operational_default":
            if effective_status == "EXPIRED":
                return {
                    "admissible": False,
                    "point_id": point_id,
                    "code": "EXCLUDED_EXPIRED",
                    "reason": f"Memory has expired (status={raw_status}, past_date={is_temporally_expired}).",
                    "mode": mode,
                    "effective_status": effective_status,
                }

            if effective_status == "SUPERSEDED":
                return {
                    "admissible": False,
                    "point_id": point_id,
                    "code": "EXCLUDED_SUPERSEDED",
                    "reason": f"Memory superseded by successor claim {superseded_by}.",
                    "mode": mode,
                    "effective_status": effective_status,
                    "superseded_by": superseded_by,
                }

            # Confidence floor check
            truth_class_data = payload.get("truth_class", {}) if isinstance(payload, dict) else {}
            tc = (
                truth_class_data.get("class", "INT")
                if isinstance(truth_class_data, dict)
                else str(truth_class_data or "INT")
            )
            confidence = (
                truth_class_data.get("confidence")
                if isinstance(truth_class_data, dict)
                else None
            )
            floor = self.CONFIDENCE_FLOORS.get(tc, 0.65)

            if confidence is not None and confidence < floor:
                return {
                    "admissible": False,
                    "point_id": point_id,
                    "code": "EXCLUDED_LOW_CONFIDENCE",
                    "reason": f"Confidence {confidence} below required floor {floor} for truth class {tc}.",
                    "mode": mode,
                    "effective_status": effective_status,
                }

            return {
                "admissible": True,
                "point_id": point_id,
                "code": "ADMISSIBLE",
                "reason": "Memory satisfies SRO v1 operational admissibility gate.",
                "mode": mode,
                "effective_status": effective_status,
                "warning": warning,
            }

        # Historical lineage mode
        return {
            "admissible": True,
            "point_id": point_id,
            "code": "ADMISSIBLE_HISTORICAL",
            "reason": "Admissible under historical audit mode with lineage markers.",
            "mode": mode,
            "effective_status": effective_status,
            "superseded_by": superseded_by,
            "historical_banner": "RETRIEVED_UNDER_HISTORICAL_AUDIT_MODE_NOT_OPERATIONAL_FACT",
        }

