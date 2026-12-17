"""W1 option B — domain-scoped admission for UNMEASURED floors (PROPOSAL, not landed).

F13 ratification: "sah — jalan W1 option B" (2026-12-16).
Author: 333-AGI / FI-003 (qwen-code). Judge owner: 888 (admission-coupling ruling,
named in task row p0-f6-evidence-not-instrument-20261216). Deploy: F13 lease via
immutability_cycle. THIS FILE IS A STAGED REFERENCE IMPLEMENTATION — it does not
modify the live kernel and is not wired into any admission path yet.

The defect being amended (measured 2026-12-16):
  health_truth.floor_truth() honestly returns status="partial", floor_passed=None
  when a floor (F6) has no current reading. The /health aggregate then sets
  _degraded=True for ANY partial (rest_routes.py ~5220), and the authority /
  judge path reconciles every verdict to HOLD. One unmeasured floor therefore
  holds the WHOLE federation at OBSERVE_ONLY — including actions in domains
  that floor does not govern.

The amendment (option B): an UNMEASURED floor scopes its OWN domain. It holds
actions in the domain it governs; it does not hold the federation. Two
invariants are preserved untouched:

  INV-1  A MEASURED FAIL on any floor still degrades the federation (fail-closed).
  INV-2  floor_truth stays the honest sensor: unmeasured is never promoted to
         pass; floor_passed=None still means "not every floor is measured".
         This module changes the ADMISSION interpretation, never the measurement.

The floor->domain map below is a DRAFT and is itself a constitutional decision:
888/F13 must ratify which domain each floor governs before this is wired.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from arifosmcp.runtime.health_truth import FloorTruth

# Domains an action can belong to. "federation" is the whole-system domain.
DOMAIN_HUMAN = "human"        # human state, dignity, consent, human-facing output
DOMAIN_MACHINE = "machine"    # code, tests, infra, machine-only mutation
DOMAIN_CONSTITUTION = "constitution"  # F1-F13 canon / gate code itself
DOMAIN_FEDERATION = "federation"

# DRAFT floor -> domain map. F6 MARUAH governs the human domain. Floors that
# govern the whole constitution (F1 amanah, F13 sovereign) map to constitution.
# A floor mapped to FEDERATION governs every domain (its unmeasured state holds
# everything — the conservative default for floors whose scope is unclear).
# 888/F13 RATIFICATION REQUIRED before wiring.
# 888 ruling 2026-12-16 (W1B_AMEND_THEN_WIRE) corrected F3 and F5 upward:
# F3 tri-witness governs EVERY judged verdict; F5 non-destructiveness governs
# irreversible acts in ANY domain. Machine-scoping either would let human /
# constitution acts proceed unwitnessed / destructively while that floor is
# unmeasured. Upward reclassification is always safe (888 ruling).
FLOOR_DOMAIN_DRAFT: dict[str, str] = {
    "F1": DOMAIN_CONSTITUTION,   # AMANAH — truth/receipts govern every claim
    "F2": DOMAIN_CONSTITUTION,   # TRUTH
    "F3": DOMAIN_FEDERATION,     # TRI-WITNESS — governs every judged verdict (888 corrected)
    "F4": DOMAIN_MACHINE,        # temporal (dormant: measured-pass today)
    "F5": DOMAIN_FEDERATION,     # NON-DESTRUCTIVENESS — any domain irreversible (888 corrected)
    "F6": DOMAIN_HUMAN,          # MARUAH — human dignity / consent
    "F7": DOMAIN_CONSTITUTION,   # HUMILITY
    "F8": DOMAIN_MACHINE,        # GENIUS (dormant)
    "F9": DOMAIN_CONSTITUTION,   # ANTI-HANTU
    "F10": DOMAIN_FEDERATION,    # ONTOLOGY — F13 ratified ->federation 2026-12-16 (888 flagged)
    "F11": DOMAIN_CONSTITUTION,  # authority
    "F12": DOMAIN_CONSTITUTION,
    "F13": DOMAIN_CONSTITUTION,  # SOVEREIGN
}

# A floor whose domain governs EVERY action domain (its unmeasured state holds
# the whole federation, not one domain).
_FEDERATION_WIDE_DOMAINS = (DOMAIN_FEDERATION, DOMAIN_CONSTITUTION)


def classify_action_domain(action: Any) -> str:
    """Fail-closed action->domain classifier (888 correction 3).

    Unclassifiable / empty / ambiguous -> DOMAIN_FEDERATION (held). A caller
    cannot slip a human action into the machine domain by leaving it unnamed.
    Conservative keyword sets; upward (more-held) is always safe.
    """
    text = ""
    if isinstance(action, dict):
        text = " ".join(str(action.get(k, "")) for k in ("action", "intent", "candidate", "name", "subject"))
    elif action is not None:
        text = str(action)
    t = text.lower().strip()
    if not t:
        return DOMAIN_FEDERATION
    _constitution = ("constitution", "canon", "gate code", "f1", "f2", "f3", "f4", "f5",
                     "f6", "f7", "f8", "f9", "f10", "f11", "f12", "f13", "floor", "amend")
    _human = ("human", "consent", "dignity", "maruah", "witness", "person", "people",
              "human_state", "well", "fatigue", "readiness", "biometric")
    _machine = ("test", "pytest", "build", "compile", "worktree", "lint", "typecheck",
                "refactor", "code", "repo", "commit", "patch", "machine", "infra")
    if any(k in t for k in _constitution):
        return DOMAIN_CONSTITUTION
    if any(k in t for k in _human):
        return DOMAIN_HUMAN
    if any(k in t for k in _machine):
        return DOMAIN_MACHINE
    return DOMAIN_FEDERATION

# Admission modes.
MODE_NORMAL = "NORMAL"            # action may proceed on its measured floors
MODE_HOLD_DOMAIN = "HOLD_DOMAIN"  # held only because this action's domain is unmeasured
MODE_HOLD_FEDERATION = "HOLD_FEDERATION"  # a measured fail dominates (fail-closed)


@dataclass(frozen=True)
class AdmissionScope:
    mode: str
    action_domain: str
    held_by_floors: tuple[str, ...]
    reason: str
    scoped_holds: dict[str, tuple[str, ...]]  # domain -> unmeasured floors governing it

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "action_domain": self.action_domain,
            "held_by_floors": list(self.held_by_floors),
            "reason": self.reason,
            "scoped_holds": {k: list(v) for k, v in self.scoped_holds.items()},
            "_derivation": "admission_domain_scope:W1B-proposal",
        }


def _domains_held_by_unmeasured(truth: FloorTruth, floor_domain: dict[str, str] | None = None) -> dict[str, tuple[str, ...]]:
    """Map each domain to the unmeasured floors that govern it.

    The floor->domain map defaults to the canonical draft so a caller cannot
    silently lose every scoped hold by omitting the argument: the previous
    required positional raised TypeError, which the caller swallowed into an
    empty `scoped_holds`.
    """
    fd = floor_domain or FLOOR_DOMAIN_DRAFT
    held: dict[str, list[str]] = {}
    for fid in truth.floors_unmeasured:
        dom = fd.get(fid, DOMAIN_FEDERATION)
        held.setdefault(dom, []).append(fid)
    return {d: tuple(sorted(fs)) for d, fs in held.items()}


def admission_scope(
    truth: FloorTruth,
    action_domain: str,
    *,
    floor_domain: dict[str, str] | None = None,
) -> AdmissionScope:
    """Decide admission for ONE action domain against the system floor reading.

    INV-1: a measured fail holds the federation regardless of domain.
    INV-2: an unmeasured floor holds only the domain(s) it governs.
    """
    fd = floor_domain or FLOOR_DOMAIN_DRAFT
    scoped = _domains_held_by_unmeasured(truth, fd)

    if truth.floors_failing:
        return AdmissionScope(
            mode=MODE_HOLD_FEDERATION,
            action_domain=action_domain,
            held_by_floors=tuple(truth.floors_failing),
            reason="measured fail dominates (fail-closed, INV-1)",
            scoped_holds=scoped,
        )

    # A floor blocks this action iff its domain == action_domain, OR its domain
    # is federation/constitution (governs every domain). A domain-specific floor
    # (e.g. F6 -> human) holds only its own domain.
    blockers = sorted(
        fid
        for fid in truth.floors_unmeasured
        if fd.get(fid, DOMAIN_FEDERATION) in (action_domain, DOMAIN_FEDERATION, DOMAIN_CONSTITUTION)
    )
    if blockers:
        return AdmissionScope(
            mode=MODE_HOLD_DOMAIN,
            action_domain=action_domain,
            held_by_floors=tuple(blockers),
            reason=f"unmeasured floor(s) govern domain '{action_domain}' (scoped, INV-2)",
            scoped_holds=scoped,
        )

    return AdmissionScope(
        mode=MODE_NORMAL,
        action_domain=action_domain,
        held_by_floors=(),
        reason="no measured fail; no unmeasured floor governs this domain",
        scoped_holds=scoped,
    )


def federation_admission(truth: FloorTruth, *, floor_domain: dict[str, str] | None = None) -> dict[str, Any]:
    """The /health aggregate interpretation under option B.

    Legacy rule: status in {degraded, partial} -> _degraded=True (federation red).
    Option B:    measured fail -> degraded; unmeasured-only -> NOT federation-red,
                 but publish the per-domain scoped holds so no consumer guesses.
    """
    fd = floor_domain or FLOOR_DOMAIN_DRAFT
    scoped = _domains_held_by_unmeasured(truth, fd)
    if truth.floors_failing:
        return {"status": "degraded", "admission": "DEGRADED: OBSERVE_ONLY",
                "cause": "measured_fail", "scoped_holds": {k: list(v) for k, v in scoped.items()}}
    # INV-3 (888 correction 2): an unmeasured floor that governs EVERY domain
    # (federation/constitution) holds the whole federation — the aggregate must
    # NOT read healthy_with_unmeasured while every action is held. Only a
    # domain-specific unmeasured floor (e.g. F6->human) yields healthy_with_unmeasured.
    _fed_wide_unmeasured = sorted(
        fid for fid in truth.floors_unmeasured
        if fd.get(fid, DOMAIN_FEDERATION) in _FEDERATION_WIDE_DOMAINS
    )
    if _fed_wide_unmeasured:
        return {"status": "degraded", "admission": "DEGRADED: OBSERVE_ONLY",
                "cause": "unmeasured_federation_wide_floor",
                "held_by_floors": _fed_wide_unmeasured,
                "scoped_holds": {k: list(v) for k, v in scoped.items()}}
    if truth.floors_unmeasured:
        return {"status": "healthy_with_unmeasured", "admission": "NORMAL: SCOPED_HOLDS",
                "cause": "unmeasured_domain_scoped", "scoped_holds": {k: list(v) for k, v in scoped.items()}}
    return {"status": "healthy", "admission": "NORMAL", "cause": None, "scoped_holds": {}}


def legacy_federation_degraded(truth: FloorTruth) -> bool:
    """The CURRENT (pre-amendment) coupling, encoded for the RED test only."""
    return truth.status in ("degraded", "partial")