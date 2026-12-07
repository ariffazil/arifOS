"""Scar → decision receipt (CSI observability).

Purpose
-------
Make consequence inheritance *observable* at the judge boundary. The kernel
already retrieves precedent (HIB) before adjudication, but it never records the
counterfactual: what the decision inputs looked like *before* the scar was
consulted. Without that pair, `CSI_D` (decision change) is unobservable by
construction — not because a receipt is missing, but because the baseline was
never written down.

This module writes that pair, append-only, hash-chained:

    baseline_candidate → scars consulted → final_candidate → decision_effect

Truthfulness invariant
----------------------
`decision_effect` is DERIVED from the two candidates, never asserted:

    NONE_ADVISORY      final == baseline          (scar read, nothing changed)
    CONSTRAINT_ADDED   constraints differ         (scar narrowed the decision)
    VERDICT_CHANGED    verdict_intent differs     (scar changed the outcome)

A judge that reads a scar and keeps its decision is not a failure. Recording
`NONE_ADVISORY` honestly is what makes `CSI_D = 0` measurable instead of
invisible.

Fail-open
---------
This is an observability surface, not an authority boundary. Any failure to
write a receipt returns None and never blocks adjudication (F1: the judge must
still judge). Callers must not treat None as success or as failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "arifos.scar-decision-receipt/v1"
DEFAULT_RECEIPT_PATH = "/var/lib/arifos/metrics/scar_decision_receipts.jsonl"
ENV_FLAG = "ARIFOS_SCAR_RECEIPT"

EFFECT_NONE = "NONE_ADVISORY"
EFFECT_CONSTRAINT = "CONSTRAINT_ADDED"
EFFECT_VERDICT = "VERDICT_CHANGED"

VALID_EFFECTS = (EFFECT_NONE, EFFECT_CONSTRAINT, EFFECT_VERDICT)

_BINDING_VERDICTS = {"HOLD", "VOID", "HOLD_888", "SABAR"}


def canonical_hash(value: object) -> str:
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def enabled() -> bool:
    return os.environ.get(ENV_FLAG, "1").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }


def _rule_identity(rule: Any) -> str:
    if isinstance(rule, dict):
        for key in ("rule_id", "id", "verdict_id", "receipt_id", "name"):
            if rule.get(key):
                return str(rule[key])
        return canonical_hash(rule)[:16]
    return str(rule)


def _rule_verdict(rule: Any) -> str | None:
    if isinstance(rule, dict):
        raw = rule.get("verdict") or rule.get("decision") or rule.get("status")
        if raw:
            return str(raw).upper()
    return None


def build_candidate(
    *,
    verdict_intent: str,
    candidate: str,
    constraints: list[str] | None = None,
    evidence_refs: list[str] | None = None,
    requested_capability: str | None = None,
    action_class: str | None = None,
    blast_radius: str | None = None,
) -> dict[str, Any]:
    """Build one side of the counterfactual pair.

    Identity excludes wall-clock time: a retried consultation of the same
    decision must hash the same, or dedupe becomes impossible and CSI inflates.
    """

    body: dict[str, Any] = {
        "verdict_intent": str(verdict_intent).upper(),
        "proposal_hash": canonical_hash(candidate or ""),
        "constraints": sorted(str(c) for c in (constraints or [])),
        "evidence_refs": [str(e) for e in (evidence_refs or [])],
        "requested_capability": requested_capability,
        "action_class": action_class,
        "blast_radius": blast_radius,
    }
    body["candidate_hash"] = canonical_hash(body)
    return body


def apply_scars(
    baseline: dict[str, Any],
    matched_rules: list[Any] | None,
) -> dict[str, Any]:
    """Consult scars and return the post-consultation candidate.

    A scar may add a constraint. It may change the verdict intent only when the
    precedent explicitly carries a binding verdict (HOLD/VOID/SABAR/HOLD_888).
    """

    final = json.loads(json.dumps(baseline))  # deep copy, JSON-safe
    constraints = set(final.get("constraints") or [])
    scar_ids: list[str] = []

    for rule in matched_rules or []:
        scar_id = _rule_identity(rule)
        scar_ids.append(scar_id)
        constraints.add(f"SCAR:{scar_id}")

        verdict = _rule_verdict(rule)
        if verdict in _BINDING_VERDICTS:
            final["verdict_intent"] = verdict

    final["constraints"] = sorted(constraints)
    final["scars_consulted"] = sorted(set(scar_ids))
    final["candidate_hash"] = canonical_hash(
        {k: v for k, v in final.items() if k != "candidate_hash"}
    )
    return final


def derive_effect(baseline: dict[str, Any], final: dict[str, Any]) -> str:
    if baseline.get("verdict_intent") != final.get("verdict_intent"):
        return EFFECT_VERDICT
    if baseline.get("constraints") != final.get("constraints"):
        return EFFECT_CONSTRAINT
    return EFFECT_NONE


def _tail_state(path: Path) -> tuple[int, str]:
    """Return (last_seq, last_hash). Missing/empty ledger → (0, GENESIS)."""

    if not path.exists() or path.stat().st_size == 0:
        return 0, "GENESIS"
    last_line = ""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.strip():
                last_line = line
    if not last_line:
        return 0, "GENESIS"
    try:
        record = json.loads(last_line)
        return int(record.get("seq", 0)), str(record.get("receipt_hash", "GENESIS"))
    except (ValueError, TypeError):
        return 0, "GENESIS"


def emit_receipt(
    *,
    baseline: dict[str, Any],
    final: dict[str, Any],
    scars: list[str],
    transition_id: str | None = None,
    path: str | Path | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Append one receipt. Returns the record, or None on any failure."""

    if not enabled():
        return None

    try:
        effect = derive_effect(baseline, final)
        receipt_id = (
            f"sdr_{uuid.uuid4().hex[:16]}"
            if not transition_id
            else f"sdr_{transition_id}"
        )
        identity = {
            "baseline_hash": baseline.get("candidate_hash"),
            "final_hash": final.get("candidate_hash"),
            "scars": sorted(scars),
            "effect": effect,
            "transition_id": transition_id,
        }
        receipt_key = canonical_hash(identity)

        target = Path(
            path
            or os.environ.get("ARIFOS_SCAR_RECEIPT_PATH")
            or DEFAULT_RECEIPT_PATH
        )
        target.parent.mkdir(parents=True, exist_ok=True)

        # Dedupe: a retried call with identical inputs must not inflate CSI.
        if target.exists():
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        existing = json.loads(line)
                    except ValueError:
                        continue
                    if existing.get("receipt_key") == receipt_key:
                        return existing

        seq, prev_hash = _tail_state(target)
        record: dict[str, Any] = {
            "schema": SCHEMA,
            "receipt_id": receipt_id,
            "receipt_key": receipt_key,
            "seq": seq + 1,
            "prev_hash": prev_hash,
            "emitted_at": _now_iso(),
            "transition_id": transition_id,
            "decision_effect": effect,
            "baseline": baseline,
            "final": final,
            "scars_consulted": sorted(scars),
        }
        if extra:
            record["extra"] = extra
        record["receipt_hash"] = canonical_hash(
            {k: v for k, v in record.items() if k != "receipt_hash"}
        )

        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return record
    except Exception:  # observability must never block the judge
        return None


def record_scar_consultation(
    *,
    candidate: str,
    matched_rules: list[Any] | None,
    verdict_intent: str = "PROPOSED",
    requested_capability: str | None = None,
    action_class: str | None = None,
    blast_radius: str | None = None,
    evidence_refs: list[str] | None = None,
    transition_id: str | None = None,
    path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Judge-facing helper: build pair, apply scars, emit receipt. Fail-open."""

    if not enabled():
        return None

    baseline = build_candidate(
        verdict_intent=verdict_intent,
        candidate=candidate,
        constraints=[],
        evidence_refs=evidence_refs,
        requested_capability=requested_capability,
        action_class=action_class,
        blast_radius=blast_radius,
    )
    final = apply_scars(baseline, matched_rules)

    return emit_receipt(
        baseline=baseline,
        final=final,
        scars=list(final.get("scars_consulted") or []),
        transition_id=transition_id,
        path=path,
    )


def verify_ledger(path: str | Path | None = None) -> dict[str, Any]:
    """Verify the hash chain. Read-only."""

    target = Path(
        path or os.environ.get("ARIFOS_SCAR_RECEIPT_PATH") or DEFAULT_RECEIPT_PATH
    )
    if not target.exists():
        return {"ok": True, "records": 0, "path": str(target), "reason": "absent"}

    prev = "GENESIS"
    count = 0
    with target.open("r", encoding="utf-8", errors="replace") as handle:
        for index, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("prev_hash") != prev:
                return {
                    "ok": False,
                    "records": count,
                    "path": str(target),
                    "reason": f"prev_hash mismatch at line {index}",
                }
            recomputed = canonical_hash(
                {k: v for k, v in record.items() if k != "receipt_hash"}
            )
            if recomputed != record.get("receipt_hash"):
                return {
                    "ok": False,
                    "records": count,
                    "path": str(target),
                    "reason": f"receipt_hash mismatch at line {index}",
                }
            prev = record["receipt_hash"]
            count += 1

    return {"ok": True, "records": count, "path": str(target), "reason": "chain_valid"}
