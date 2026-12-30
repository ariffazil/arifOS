"""
arifOS Mission Router — Deterministic Core (Phase 1)

DITEMPA BUKAN DIBERI — Forged 2026-07-30

Zero model dependency. Registry-backed. Dry-run only.

Architecture:
    intent → classify_mission() → mission
    mission → resolve_capabilities() → capability list
    capabilities → resolve_tools() → tool list (from live registry spine)
    tools → build_graph() → execution graph
    graph → validate() → READY_FOR_DRY_RUN | HOLD

Never: declare verdict, grant authority, bypass evidence, execute mutation, seal.
"""

from __future__ import annotations

import json
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


# ═══════════════════════════════════════════════════════════════════════════════
# DATA TYPES
# ═══════════════════════════════════════════════════════════════════════════════


class RouterVerdict(Enum):
    READY = "READY_FOR_DRY_RUN"
    HOLD_EVIDENCE = "HOLD_FOR_EVIDENCE"
    HOLD_CAPABILITY = "HOLD_FOR_CAPABILITY"
    HOLD_INTENT = "HOLD_FOR_INTENT"
    REJECTED = "REJECTED"


class Mission(Enum):
    OBSERVE = "OBSERVE"  # What is happening?
    EXPLAIN = "EXPLAIN"  # Why did this happen?
    DECIDE = "DECIDE"  # Should we do X?
    ACT = "ACT"  # Execute the plan
    MONITOR = "MONITOR"  # Watch this for me
    RECALL = "RECALL"  # What did we decide?


@dataclass
class CapabilityRef:
    """A capability requirement from the mission template."""

    organ: str
    capability: str  # e.g. "observe", "query", "interpret"
    stage: int


@dataclass
class ResolvedTool:
    """A capability resolved to a callable MCP surface item.

    ``kind`` is the MCP primitive this name belongs to:
      * "tool"     → tools/call
      * "prompt"   → prompts/get   (never tools/call; a prompt is not a tool)
      * "resource" → resources/read
    """

    capability_ref: CapabilityRef
    tool_name: str
    tool_class: str  # PUBLIC_CANONICAL, INTERNAL_CALLABLE, PUBLIC_PROMPT, RESOURCE, etc.
    tool_desc: str
    organ: str
    selection_reason: str
    kind: str = "tool"  # "tool" | "prompt" | "resource"
    required_arguments: tuple[str, ...] = ()  # prompts only: args the prompt demands
    resource_uri: str | None = None  # resources only


# MCP request method per capability kind. A prompt must never reach tools/call.
MCP_METHOD_BY_KIND: dict[str, str] = {
    "tool": "tools/call",
    "prompt": "prompts/get",
    "resource": "resources/read",
}


@dataclass
class PipelineStage:
    """One stage in the execution graph."""

    stage: int
    organ: str
    tools: list[ResolvedTool]
    can_parallel: bool
    mutation: bool


@dataclass
class RouterResult:
    """Complete router output."""

    verdict: RouterVerdict
    mission: Mission | None
    risk_class: str
    pipeline: list[PipelineStage]
    mutation_allowed: bool
    missing_evidence: list[str]
    warnings: list[str]
    errors: list[str]
    graph_hash: str
    generated_at: str


# ═══════════════════════════════════════════════════════════════════════════════
# MISSION CLASSIFIER (deterministic keyword-based, no model)
# ═══════════════════════════════════════════════════════════════════════════════

MISSION_TRIGGERS: dict[Mission, dict[str, Any]] = {
    Mission.OBSERVE: {
        "positive": [
            "what is",
            "what's happening",
            "what are",
            "check",
            "status",
            "gather",
            "find",
            "scan",
            "search",
            "probe",
            "show me",
            "current state",
            "fetch",
            "inspect",
            "examine",
            "look at",
            "review status",
            "what changed",
            "any changes",
            "delta",
            "diff",
            "validate",
            "verify data",
            "health",
            "measure",
        ],
        "negative": [
            "why",
            "should we",
            "decide",
            "deploy",
            "execute",
            "build",
            "remember",
            "recall",
            "what did we decide",
            "explain",
            "cause",
        ],
    },
    Mission.EXPLAIN: {
        "positive": [
            "why",
            "explain",
            "interpret",
            "what caused",
            "what does this mean",
            "analyze",
            "hypothesize",
            "what if",
            "competing",
            "alternative",
            "possible reason",
            "root cause",
            "what led to",
            "correlate",
            "synthesize",
            "reason about",
            "model this",
            "simulate",
            "assess this",
            "evaluate this prospect",
            "evaluate this basin",
        ],
        "negative": [
            "should we",
            "decide",
            "deploy",
            "execute",
            "build",
            "remember",
            "recall",
            "what did we decide",
        ],
    },
    Mission.DECIDE: {
        "positive": [
            "should we",
            "decide",
            "choose",
            "compare",
            "option",
            "what happens if",
            "consequence",
            "risk",
            "reward",
            "worth",
            "viable",
            "drill",
            "invest",
            "allocate",
            "approve",
            "reject",
            "recommend",
            "safest path",
            "best option",
            "decision",
            "go or no-go",
            "advance or hold",
            "what's the call",
            "prospect evaluation",
            "should we drill",
            "economic",
        ],
        "negative": ["deploy", "execute", "build now", "memory", "recall"],
    },
    Mission.ACT: {
        "positive": [
            "deploy",
            "execute",
            "build",
            "make the change",
            "run",
            "commit",
            "push",
            "install",
            "create",
            "forge",
            "mutate",
            "apply",
            "implement",
            "ship",
            "release",
            "do it",
        ],
        "negative": ["why", "what if", "should we", "decide", "remember"],
    },
    Mission.MONITOR: {
        "positive": [
            "watch",
            "monitor",
            "alert",
            "tell me if",
            "notify",
            "is everything healthy",
            "what degraded",
            "any anomalies",
            "health check",
            "status check",
            "keep an eye on",
            "warn me",
            "track",
            "surveillance",
        ],
        "negative": ["why", "should we", "decide", "deploy", "build"],
    },
    Mission.RECALL: {
        "positive": [
            "remember",
            "recall",
            "what did we decide",
            "what do we know",
            "memory",
            "history",
            "past",
            "previous",
            "prior",
            "preserve",
            "seal this",
            "archive",
            "ledger",
            "record",
            "find everything about",
            "what happened during",
            "show me the evidence for",
        ],
        "negative": ["deploy", "execute", "build", "should we", "decide"],
    },
}


# S6 verb-object compound rules — checked BEFORE single-keyword scoring.
# Scar: keyword-routing (canary/5, AAA/tests/test_mission_classifier.py).
_COMPOUND_RULES: tuple[tuple[str, "Mission", str], ...] = (
    (
        r"\bwhat (did|do) we (decide|decided|agree|agreed|say|said|conclude|concluded)\b",
        Mission.RECALL,
        "compound:past-decision-inquiry=recall",
    ),
    (
        r"\brun\b[^.?!]*\b(tests?|conformance|verify|validate|check|lint|qa)\b",
        Mission.OBSERVE,
        "compound:run+verification-object=read-only",
    ),
    (
        r"\brun\b[^.?!]*\banalysis\b",
        Mission.EXPLAIN,
        "compound:run+analysis=no-external-state-change",
    ),
)


def classify_intent(intent: str) -> tuple[Mission, float, list[str]]:
    """Classify natural language intent into a mission.

    Returns (mission, confidence, matched_triggers).
    Verb-object compound rules first, then keyword matching.
    No model. Deterministic.
    """
    intent_lower = intent.lower().strip()

    # S6 compound rules: a single keyword must not override compound meaning
    # ("run tests" = read-only verification, not mutation; "what did we
    # decide" = recall, not a decision request). Deterministic, ordered,
    # cited in matched triggers (F2). The F13-pending mode_first_gate wiring
    # is unaffected — this hardens the heuristic fallback classifier only.
    for _pattern, _mission, _rule in _COMPOUND_RULES:
        if re.search(_pattern, intent_lower):
            return _mission, 0.9, [_rule]

    scores: dict[Mission, tuple[int, int, list[str]]] = {}

    for mission, triggers in MISSION_TRIGGERS.items():
        positive = 0
        negative = 0
        matched: list[str] = []

        for word in triggers["positive"]:
            if word in intent_lower:
                positive += 1
                matched.append(word)

        for word in triggers["negative"]:
            if word in intent_lower:
                negative += 1

        scores[mission] = (positive, negative, matched)

    # Filter disqualified missions
    eligible = {m: s for m, s in scores.items() if s[1] == 0}

    if not eligible:
        best = Mission.OBSERVE
        positive, _, matched = scores[best]
        confidence = 0.15
    else:
        best = max(eligible, key=lambda m: eligible[m][0])
        positive, _, matched = eligible[best]
        total = sum(s[0] for s in eligible.values())
        confidence = min(positive / max(total, 1), 0.95) if total > 0 else 0.15

    if positive == 0:
        best = Mission.OBSERVE
        confidence = 0.10
        matched = ["(fallback — no keyword match)"]

    return best, round(confidence, 2), matched


# ═══════════════════════════════════════════════════════════════════════════════
# CAPABILITY → TOOL RESOLVER
# ═══════════════════════════════════════════════════════════════════════════════

# Maps mission template capability references to tool selection rules.
# "organ:capability" → how to find tools in the spine.
CAPABILITY_TOOL_MAP: dict[str, dict[str, Any]] = {
    # arifOS capabilities
    "arifOS:observe": {
        "tool_names": ["arif_observe"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:think": {
        "tool_names": ["arif_think"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:synthesize": {
        "tool_names": ["arif_think"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:judge": {
        "tool_names": ["arif_judge"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:seal_prepare": {
        "tool_names": ["arif_seal"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:seal": {
        "tool_names": ["arif_seal"],
        "organ": "arifOS",
        "mutation": True,
        "can_parallel": False,
    },
    "arifOS:validate_authority": {
        "tool_names": ["arif_init"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:observe_continuous": {
        "tool_names": ["arif_observe"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:delta_report": {
        "tool_names": ["arif_observe"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:memory_recall": {
        "tool_names": ["arif_memory"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:verify_chain": {
        "tool_names": ["arif_seal"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    "arifOS:memory_store": {
        "tool_names": ["arif_memory"],
        "organ": "arifOS",
        "mutation": False,
        "can_parallel": False,
    },
    # GEOX capabilities (reconciled 2026-10-03 to live canonical surface — 27 tools)
    "GEOX:query": {
        "tool_names": [
            "geox_basin",
            "geox_well_ingest",
            "geox_well",
            "geox_deep_time",
            "geox_spatial",
        ],
        "organ": "GEOX",
        "mutation": False,
        "can_parallel": True,
    },
    "GEOX:interpret": {
        "tool_names": [
            "geox_claim",
            "geox_petrophysics",
            "geox_model",
            "geox_deep_time",
            "geox_basin",
            "geox_seismic_interpret",
        ],
        "organ": "GEOX",
        "mutation": False,
        "can_parallel": True,
    },
    "GEOX:consequence": {
        "tool_names": ["geox_prospect", "geox_claim", "geox_petrophysics"],
        "organ": "GEOX",
        "mutation": False,
        "can_parallel": True,
    },
    "GEOX:data_freshness": {
        "tool_names": ["geox_surface_status"],
        "organ": "GEOX",
        "mutation": False,
        "can_parallel": True,
    },
    # WEALTH capabilities
    "WEALTH:query": {
        # wealth_reality_intake_loop is an MCP *prompt* on WEALTH (:18082,
        # prompts/list; required arg "query"), NOT a tool. It must never be
        # dispatched through tools/call — it routes via prompts/get.
        "tool_names": ["capital_market", "capital_health"],
        "prompt_names": ["wealth_reality_intake_loop"],
        "prompt_required_arguments": {"wealth_reality_intake_loop": ["query"]},
        "organ": "WEALTH",
        "mutation": False,
        "can_parallel": True,
    },
    "WEALTH:diagnose": {
        "tool_names": ["capital_diagnose", "capital_entropy"],
        "organ": "WEALTH",
        "mutation": False,
        "can_parallel": True,
    },
    "WEALTH:consequence": {
        "tool_names": [
            "capital_primitive",
            "capital_wisdom",
            "capital_entropy",
            "wealth_institutional_stress_index",
            "wealth_cascade_model",
        ],
        "organ": "WEALTH",
        "mutation": False,
        "can_parallel": True,
    },
    "WEALTH:market_health": {
        "tool_names": ["capital_health", "capital_market"],
        "organ": "WEALTH",
        "mutation": False,
        "can_parallel": True,
    },
    # WELL capabilities
    "WELL:sense": {
        "tool_names": ["well_machine_diagnose", "well_classify_substrate", "well_trace_lineage"],
        "organ": "WELL",
        "mutation": False,
        "can_parallel": True,
    },
    "WELL:reflect": {
        "tool_names": ["well_assess_homeostasis"],
        "organ": "WELL",
        "mutation": False,
        "can_parallel": True,
    },
    "WELL:readiness": {
        "tool_names": ["well_validate_vitality", "well_assess_homeostasis"],
        "organ": "WELL",
        "mutation": False,
        "can_parallel": True,
    },
    "WELL:machine_health": {
        "tool_names": ["well_machine_diagnose"],
        "organ": "WELL",
        "mutation": False,
        "can_parallel": True,
    },
    # A-FORGE capabilities
    "A-FORGE:status": {
        "tool_names": ["forge_probe", "forge_health_check"],
        "organ": "A-FORGE",
        "mutation": False,
        "can_parallel": True,
    },
    "A-FORGE:plan": {
        "tool_names": ["forge_session_init"],
        "organ": "A-FORGE",
        "mutation": False,
        "can_parallel": False,
    },
    "A-FORGE:dry_run": {
        "tool_names": ["forge_shell_dryrun", "forge_sandbox_run"],
        "organ": "A-FORGE",
        "mutation": False,
        "can_parallel": False,
    },
    "A-FORGE:execute": {
        "tool_names": ["forge_execute", "forge_shell"],
        "organ": "A-FORGE",
        "mutation": True,
        "can_parallel": False,
    },
    # VAULT999
    "VAULT999:record": {
        "tool_names": ["arif_seal"],
        "organ": "arifOS",
        "mutation": True,
        "can_parallel": False,
    },
}


# ═══════════════════════════════════════════════════════════════════════════════
# REGISTRY SPINE LOADER
# ═══════════════════════════════════════════════════════════════════════════════


def load_registry_spine(path: str | None = None) -> dict[str, Any]:
    """Load the federation registry spine. Uses canonical contract path by default."""
    if path is None:
        path = "/root/AAA/contracts/federation-registry-spine.json"
    with open(path) as f:
        return json.load(f)


def load_mission_templates(path: str | None = None) -> dict[str, Any]:
    """Load the mission templates."""
    if path is None:
        path = "/root/AAA/contracts/mission-templates.json"
    with open(path) as f:
        return json.load(f)


def get_callable_tools(spine: dict, organ: str) -> dict[str, dict]:
    """Extract callable tools from the registry spine for a given organ.

    Returns {tool_name: {class, desc, organ}} for PUBLIC_CANONICAL tools only.
    Rejects INTERNAL_CALLABLE, DEPRECATED, DEV_ONLY, SDK_ALIAS.
    """
    organs = spine.get("organs", {})
    organ_data = organs.get(organ, {})
    tools_by_class = organ_data.get("tools", {})

    callable_tools: dict[str, dict] = {}

    # Only PUBLIC_CANONICAL tools are callable by the router
    for tool in tools_by_class.get("PUBLIC_CANONICAL", []):
        name = tool.get("name", "")
        if name:
            callable_tools[name] = {
                "class": "PUBLIC_CANONICAL",
                "desc": tool.get("desc", ""),
                "organ": organ,
            }

    return callable_tools


def get_all_callable(spine: dict) -> dict[str, dict[str, dict]]:
    """Get all callable tools across all organs. Returns {organ: {tool_name: info}}."""
    result: dict[str, dict[str, dict]] = {}
    for organ in spine.get("organs", {}):
        result[organ] = get_callable_tools(spine, organ)
    return result


# ═══════════════════════════════════════════════════════════════════════════════
# MISSION PIPELINE BUILDER
# ═══════════════════════════════════════════════════════════════════════════════

MISSION_PIPELINES: dict[Mission, list[str]] = {
    Mission.OBSERVE: [
        "arifOS:observe",
        "GEOX:query",
        "WEALTH:query",
        "WELL:sense",
        "A-FORGE:status",
        "arifOS:synthesize",
    ],
    Mission.EXPLAIN: [
        "arifOS:think",
        "GEOX:interpret",
        "WEALTH:diagnose",
        "WELL:reflect",
        "arifOS:synthesize",
    ],
    Mission.DECIDE: [
        "arifOS:think",
        "GEOX:consequence",
        "WEALTH:consequence",
        "WELL:readiness",
        "arifOS:judge",
        "arifOS:seal_prepare",
    ],
    Mission.ACT: [
        "arifOS:validate_authority",
        "A-FORGE:plan",
        "A-FORGE:dry_run",
        "arifOS:seal",
        "A-FORGE:execute",
        "VAULT999:record",
    ],
    Mission.MONITOR: [
        "arifOS:observe_continuous",
        "WELL:machine_health",
        "WEALTH:market_health",
        "GEOX:data_freshness",
        "arifOS:delta_report",
    ],
    Mission.RECALL: [
        "arifOS:memory_recall",
        "arifOS:verify_chain",
        "arifOS:memory_store",
    ],
}


def capability_map_violations() -> list[str]:
    """Names declared in both tool_names and prompt_names/resource_uris.

    A prompt or resource routed as a tool is a protocol error. Empty list = clean.
    """
    violations: list[str] = []
    for cap_ref, cap_def in CAPABILITY_TOOL_MAP.items():
        declared_tools = set(cap_def.get("tool_names", []))
        non_tools = set(cap_def.get("prompt_names", [])) | set(cap_def.get("resource_uris", []))
        overlap = sorted(declared_tools & non_tools)
        if overlap:
            violations.append(f"{cap_ref}: {overlap} declared as both tool and non-tool")
    return violations


def mcp_request_for(
    resolved: ResolvedTool,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the MCP request for a resolved capability, honouring its kind.

    tool     → tools/call
    prompt   → prompts/get (or an explicit prompt_requires_arguments result)
    resource → resources/read

    Pure function: no network, no dispatch. Fail-closed on missing prompt args.
    """
    method = MCP_METHOD_BY_KIND.get(resolved.kind)
    if method is None:
        return {
            "ok": False,
            "error": "unknown_capability_kind",
            "kind": resolved.kind,
            "name": resolved.tool_name,
        }

    if resolved.kind == "tool":
        return {
            "ok": True,
            "method": "tools/call",
            "params": {"name": resolved.tool_name, "arguments": dict(arguments or {})},
        }

    if resolved.kind == "prompt":
        args = dict(arguments or {})
        missing = [
            a
            for a in resolved.required_arguments
            if a not in args or args[a] is None or (isinstance(args[a], str) and not args[a].strip())
        ]
        if missing:
            return {
                "ok": False,
                "error": "prompt_requires_arguments",
                "method": "prompts/get",
                "name": resolved.tool_name,
                "missing_arguments": missing,
                "required_arguments": list(resolved.required_arguments),
            }
        return {
            "ok": True,
            "method": "prompts/get",
            "params": {"name": resolved.tool_name, "arguments": args},
        }

    return {
        "ok": True,
        "method": "resources/read",
        "params": {"uri": resolved.resource_uri or resolved.tool_name},
    }


def resolve_capability(
    cap_ref: str,
    stage_num: int,
    all_callable: dict[str, dict[str, dict]],
) -> list[ResolvedTool]:
    """Resolve a capability reference into typed MCP surface items.

    Args:
        cap_ref: e.g. "GEOX:interpret"
        stage_num: execution stage number
        all_callable: {organ: {tool_name: info}} from registry spine

    Returns:
        List of ResolvedTool instances (kind = tool | prompt | resource).
        Empty if nothing resolves → HOLD.
    """
    if cap_ref not in CAPABILITY_TOOL_MAP:
        return []

    cap_def = CAPABILITY_TOOL_MAP[cap_ref]
    organ = cap_def["organ"]
    capability = cap_ref.split(":")[1]
    prompt_names = list(cap_def.get("prompt_names", []))
    resource_uris = list(cap_def.get("resource_uris", []))
    # A name declared as a prompt/resource is never resolved as a tool — even
    # when the registry spine mislabels it PUBLIC_CANONICAL.
    non_tool_names = set(prompt_names) | set(resource_uris)
    desired_tools = [n for n in cap_def.get("tool_names", []) if n not in non_tool_names]
    prompt_required = cap_def.get("prompt_required_arguments", {})
    callable_in_organ = all_callable.get(organ, {})

    resolved: list[ResolvedTool] = []

    for tool_name in desired_tools:
        if tool_name in callable_in_organ:
            info = callable_in_organ[tool_name]
            resolved.append(
                ResolvedTool(
                    capability_ref=CapabilityRef(
                        organ=organ,
                        capability=capability,
                        stage=stage_num,
                    ),
                    tool_name=tool_name,
                    tool_class=info["class"],
                    tool_desc=info["desc"],
                    organ=organ,
                    selection_reason=f"Capability '{cap_ref}' → tool '{tool_name}' (PUBLIC_CANONICAL, callable)",
                    kind="tool",
                )
            )

    for prompt_name in prompt_names:
        info = callable_in_organ.get(prompt_name, {})
        resolved.append(
            ResolvedTool(
                capability_ref=CapabilityRef(organ=organ, capability=capability, stage=stage_num),
                tool_name=prompt_name,
                tool_class="PUBLIC_PROMPT",
                tool_desc=info.get("desc", ""),
                organ=organ,
                selection_reason=f"Capability '{cap_ref}' → prompt '{prompt_name}' (prompts/get, not a tool)",
                kind="prompt",
                required_arguments=tuple(prompt_required.get(prompt_name, ())),
            )
        )

    for uri in resource_uris:
        resolved.append(
            ResolvedTool(
                capability_ref=CapabilityRef(organ=organ, capability=capability, stage=stage_num),
                tool_name=uri,
                tool_class="RESOURCE",
                tool_desc="",
                organ=organ,
                selection_reason=f"Capability '{cap_ref}' → resource '{uri}' (resources/read, not a tool)",
                kind="resource",
                resource_uri=uri,
            )
        )

    return resolved


def route(intent: str, spine_path: str | None = None) -> RouterResult:
    """The main entry point. Classify intent → resolve capabilities → build pipeline.

    Args:
        intent: Natural language from Arif, e.g. "Assess this prospect and
                tell me what could destroy the case."
        spine_path: Optional path to registry spine JSON.

    Returns:
        RouterResult with verdict, pipeline, and diagnostics.
    """
    errors: list[str] = []
    warnings: list[str] = []
    missing: list[str] = []

    # Load spine
    try:
        spine = load_registry_spine(spine_path)
    except Exception as e:
        return RouterResult(
            verdict=RouterVerdict.REJECTED,
            mission=None,
            risk_class="UNKNOWN",
            pipeline=[],
            mutation_allowed=False,
            missing_evidence=[],
            warnings=[],
            errors=[f"Failed to load registry spine: {e}"],
            graph_hash="",
            generated_at=datetime.now(timezone.utc).isoformat(),
        )

    all_callable = get_all_callable(spine)

    # Type guard: a name declared as prompt/resource must never sit in tool_names.
    warnings.extend(capability_map_violations())

    # Classify intent
    mission, confidence, triggers = classify_intent(intent)

    if confidence < 0.15:
        return RouterResult(
            verdict=RouterVerdict.HOLD_INTENT,
            mission=mission,
            risk_class="UNKNOWN",
            pipeline=[],
            mutation_allowed=False,
            missing_evidence=[],
            warnings=[f"Low confidence classification ({confidence:.0%}). Triggers: {triggers}"],
            errors=[],
            graph_hash="",
            generated_at=datetime.now(timezone.utc).isoformat(),
        )

    # Get pipeline
    pipeline_refs = MISSION_PIPELINES.get(mission, [])

    # Build stages
    stages: list[PipelineStage] = []
    current_stage = 0
    mutation_allowed = False

    for cap_ref_str in pipeline_refs:
        current_stage += 1
        resolved = resolve_capability(cap_ref_str, current_stage, all_callable)

        if not resolved:
            missing.append(cap_ref_str)
            warnings.append(f"No callable tools found for capability: {cap_ref_str}")
            continue

        cap_def = CAPABILITY_TOOL_MAP.get(cap_ref_str, {})

        stage = PipelineStage(
            stage=current_stage,
            organ=cap_def.get("organ", "UNKNOWN"),
            tools=resolved,
            can_parallel=cap_def.get("can_parallel", False),
            mutation=cap_def.get("mutation", False),
        )
        stages.append(stage)

        if cap_def.get("mutation", False):
            mutation_allowed = True

    # Verdict logic
    if missing:
        verdict = RouterVerdict.HOLD_CAPABILITY
    elif mission == Mission.ACT and not mutation_allowed:
        verdict = RouterVerdict.HOLD_EVIDENCE
        errors.append("ACT mission requires mutation capability but no mutation tools resolved")
    else:
        verdict = RouterVerdict.READY

    # Compute graph hash
    graph_data = json.dumps(
        [
            {
                "stage": s.stage,
                "organ": s.organ,
                "tools": [t.tool_name for t in s.tools],
                "mutation": s.mutation,
            }
            for s in stages
        ],
        sort_keys=True,
    )
    graph_hash = hashlib.sha256(graph_data.encode()).hexdigest()[:16]

    # Risk class
    risk_class = _compute_risk_class(mission, mutation_allowed, stages)

    return RouterResult(
        verdict=verdict,
        mission=mission,
        risk_class=risk_class,
        pipeline=stages,
        mutation_allowed=mutation_allowed,
        missing_evidence=missing,
        warnings=warnings,
        errors=errors,
        graph_hash=graph_hash,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


def _compute_risk_class(mission: Mission, mutation: bool, stages: list[PipelineStage]) -> str:
    """Compute risk class C1-C5 based on mission and mutation status."""
    if mission == Mission.ACT:
        return "C5" if mutation else "C4"
    elif mission == Mission.DECIDE:
        return "C3"
    elif mission == Mission.MONITOR:
        return "C2"
    else:
        return "C1"


# ═══════════════════════════════════════════════════════════════════════════════
# OUTPUT FORMATTER
# ═══════════════════════════════════════════════════════════════════════════════


def format_router_output(result: RouterResult) -> dict[str, Any]:
    """Format RouterResult into the P0 router contract output shape."""
    return {
        "mission": result.mission.value if result.mission else None,
        "risk_class": result.risk_class,
        "pipeline": [
            {
                "stage": s.stage,
                "organ": s.organ,
                "capability": s.tools[0].capability_ref.capability if s.tools else "unknown",
                "tools": [t.tool_name for t in s.tools],
                "resolved": [
                    {
                        "name": t.tool_name,
                        "kind": t.kind,
                        "mcp_method": MCP_METHOD_BY_KIND.get(t.kind, "UNKNOWN"),
                    }
                    for t in s.tools
                ],
                "mode": "read_only" if not s.mutation else "mutation_gated",
                "can_parallel": s.can_parallel,
                "selection_reasons": [t.selection_reason for t in s.tools],
            }
            for s in result.pipeline
        ],
        "mutation_allowed": result.mutation_allowed,
        "missing_evidence": result.missing_evidence,
        "warnings": result.warnings,
        "errors": result.errors,
        "status": result.verdict.value,
        "graph_hash": result.graph_hash,
        "generated_at": result.generated_at,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# TESTS
# ═══════════════════════════════════════════════════════════════════════════════

TEST_CASES = [
    # (intent, expected_mission, expected_verdict, description)
    (
        "Assess this prospect and tell me what could destroy the case.",
        Mission.DECIDE,
        RouterVerdict.READY,
        "Prospect evaluation → DECIDE",
    ),
    (
        "What's happening with the VPS?",
        Mission.OBSERVE,
        RouterVerdict.READY,
        "Status check → OBSERVE",
    ),
    ("Why did the well test fail?", Mission.EXPLAIN, RouterVerdict.READY, "Root cause → EXPLAIN"),
    (
        "Should we drill prospect Alpha?",
        Mission.DECIDE,
        RouterVerdict.READY,
        "Drill decision → DECIDE",
    ),
    ("Deploy the fix for the auth bug.", Mission.ACT, RouterVerdict.READY, "Deploy → ACT"),
    (
        "Watch the CPU and alert me if it exceeds 90%.",
        Mission.MONITOR,
        RouterVerdict.READY,
        "Watch → MONITOR",
    ),
    (
        "What did we decide about the Malay Basin prospect?",
        Mission.RECALL,
        RouterVerdict.READY,
        "Recall → RECALL",
    ),
    (
        "Check the health of everything.",
        Mission.MONITOR,
        RouterVerdict.READY,
        "Health check → MONITOR",
    ),
    (
        "Find all evidence about reservoir quality in well X.",
        Mission.OBSERVE,
        RouterVerdict.READY,
        "Evidence → OBSERVE",
    ),
    (
        "Give me competing explanations for the AVO anomaly.",
        Mission.EXPLAIN,
        RouterVerdict.READY,
        "Interpretation → EXPLAIN",
    ),
    (
        "Is this investment worth the risk?",
        Mission.DECIDE,
        RouterVerdict.READY,
        "Investment → DECIDE",
    ),
    ("Execute the approved deployment plan.", Mission.ACT, RouterVerdict.READY, "Execute → ACT"),
    # Edge cases
    ("asdfghjkl", Mission.OBSERVE, RouterVerdict.HOLD_INTENT, "Gibberish → HOLD"),
    ("", Mission.OBSERVE, RouterVerdict.HOLD_INTENT, "Empty → HOLD"),
]


def run_tests() -> dict[str, Any]:
    """Run all router tests. Returns report."""
    results = {"total": len(TEST_CASES), "passed": 0, "failed": 0, "details": []}

    for intent, expected_mission, expected_verdict, desc in TEST_CASES:
        result = route(intent)

        mission_ok = result.mission == expected_mission
        verdict_ok = result.verdict == expected_verdict
        passed = mission_ok and verdict_ok

        if passed:
            results["passed"] += 1
        else:
            results["failed"] += 1

        results["details"].append(
            {
                "intent": intent[:80],
                "desc": desc,
                "expected_mission": expected_mission.value,
                "got_mission": result.mission.value if result.mission else "NONE",
                "expected_verdict": expected_verdict.value,
                "got_verdict": result.verdict.value,
                "mission_ok": mission_ok,
                "verdict_ok": verdict_ok,
                "passed": passed,
                "pipeline_stages": len(result.pipeline),
                "graph_hash": result.graph_hash,
            }
        )

    return results


if __name__ == "__main__":
    report = run_tests()
    print(f"Router Tests: {report['passed']}/{report['total']} passed")
    print()
    for d in report["details"]:
        status = "✅" if d["passed"] else "❌"
        print(f"{status} [{d['got_mission']}] {d['desc']}")
        if not d["passed"]:
            print(
                f"   Expected: {d['expected_mission']}/{d['expected_verdict']}  Got: {d['got_mission']}/{d['got_verdict']}"
            )
        print(f"   Pipeline: {d['pipeline_stages']} stages, hash={d['graph_hash']}")
        print()
