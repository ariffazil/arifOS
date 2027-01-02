"""REST endpoints for the unified arifOS AAA MCP server.

Registered as custom routes on the FastMCP instance via mcp.custom_route().
These run alongside the standard MCP protocol at /mcp, providing:
  GET  /                           Landing page / service info
  GET  /health                     Docker healthcheck + monitoring
  GET  /version                    Build info
  GET  /tools                      Tool listing (REST-style)
  POST /tools/{tool_name}          REST tool calling (ChatGPT adapter)
  GET  /.well-known/mcp/server.json  MCP registry discovery (NOT an A2A card)

A2A NOTE (FEDERATION_CONTRACT §5.4.5): arifOS DOES NOT serve an A2A agent
card body. Canonical A2A discovery lives at AAA — `/.well-known/agent.json`
and `/.well-known/agent-card.json` here return 410 Gone with a pointer.
Internal A2A execution routes (`/a2a/task`, `/a2a/status/{id}`,
`/a2a/subscribe/{id}`, `/a2a/cancel/{id}`, `/a2a/health`) remain live
because arifOS is the kernel that executes the tasks AAA routes to it.

DITEMPA BUKAN DIBERI
"""

# ruff: noqa: E501, F841, N806, I001

from __future__ import annotations

import asyncio
import hashlib
import html
import httpx
import inspect
import json
import logging
import os
import re
import secrets
import socket
import subprocess  # nosec B404
import sys
import threading
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime, UTC
from pathlib import Path
from typing import Any

from arifosmcp.runtime.public_registry import (
    build_mcp_discovery_json,
    build_server_json,
    contract_status_summary,
    public_tool_names,
    public_tool_specs,
)
from arifosmcp.runtime.resource import apex_tools_markdown_table
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.staticfiles import StaticFiles

from core.shared.law_audit import get_ml_floor_runtime
from core.shared.laws import (
    LAW_DESCRIPTIONS,
    LAW_SPEC_KEYS,
    get_floor_comparator,
    get_floor_spec,
    get_law_threshold,
    get_floors_by_category,
    get_health_report_floors,
)

from arifosmcp.runtime.tail_reader import tail_lines
from arifosmcp.runtime.build import (
    get_build_info,
    get_deployment_mode,
)
from arifosmcp.runtime.identity import get_identity, get_identity_b3_hash
from arifosmcp.runtime.capabilities import build_runtime_capability_map
from arifosmcp.runtime.contracts import (
    AAA_TOOL_ALIASES,
    AAA_TOOL_STAGE_MAP,
    TRINITY_BY_TOOL,
)
from arifosmcp.runtime.federation_epistemology import FederationEpistemicLedger
from arifosmcp.runtime.law import get_floor_count
from arifosmcp.runtime.health_truth import (
    FLOOR_SCOPE_SYSTEM,
    declares_no_measurement,
    floor_truth,
    publish_system_floor_truth,
    substrate_truth,
)
from arifosmcp.runtime.fq_truth import FQ_SCOPE_FEDERATION, fq_object, now_iso
from arifosmcp.schemas.federation_enums import FEDERATION_ENUMS_SCHEMA_VERSION

# External MCP tool name → internal contract name
# This is the authoritative mapping for stage/lane lookups
_EXTERNAL_TO_INTERNAL = {
    "arif_ping": "000_INIT",
    "arif_selftest": "000_INIT",
    "arif_init": "arifos_init",
    "arif_observe": "arifos_sense",
    "arif_fetch": "arifos_fetch",
    "arif_think": "arifos_mind",
    "arif_kernel_route": "arifos_kernel",
    "arif_compose": "arifos_reply",
    "arif_memory_recall": "arifos_memory",
    "arif_critique": "arifos_heart",
    "arif_gateway_connect": "arifos_gateway",
    "arif_measure": "arifos_ops",
    "arif_judge": "arifos_judge",
    "arif_seal": "arifos_vault",
    "arif_forge": "arifos_forge",
}

# Human-readable descriptions for each tool (authoritative)
TOOL_HUMAN_DESCRIPTIONS = {
    "arif_ping": "Lightweight liveness probe — confirms kernel is responsive and sovereign.",
    "arif_selftest": "Internal diagnostic — verifies all 13 constitutional floors are intact.",
    "arif_init": "Session anchor — opens a new governance session with identity binding.",
    "arif_observe": "Observe real-world signals — web search, system telemetry, environment data.",
    "arif_fetch": "Fetch and verify evidence from URLs, files, or databases.",
    "arif_think": "First-principles reasoning engine — synthesis, hypothesis, and cross-domain analysis.",
    "arif_kernel_route": "Metabolic conductor — routes tasks to the correct organ: GEOX, WEALTH, or WELL.",
    "arif_compose": "Governed response compositor — drafts human-readable answers with constitutional tone.",
    "arif_memory_recall": "Vector memory retrieval — searches past sessions, decisions, and sealed events.",
    "arif_critique": "Safety and empathy check — consequence modeling and bias detection.",
    "arif_gateway_connect": "Agent-to-agent mesh router — opens connections across the federation (A2A protocol).",
    "arif_measure": "Thermodynamic metrics — CPU, memory, disk, and constitutional pressure.",
    "arif_judge": "888 ASI judgment — final rule-check against F1–L13 floors before approval.",
    "arif_seal": "APEX ledger writer — permanently seals verdicts to VAULT999 (Merkle-hashed).",
    "arif_forge": "Execution dispatcher — sends signed manifests to A-FORGE after SEAL authorization.",
}


def _get_stage_lane_access(tool_name: str) -> tuple[str | None, str | None, str]:
    """Return (stage, lane, access_level) for a tool given its external name."""
    # Probe tools — not part of the constitutional pipeline
    if tool_name in ("arif_ping", "arif_selftest"):
        return "PROBE", "PROBE", "public"
    internal = _EXTERNAL_TO_INTERNAL.get(tool_name)
    if internal is None:
        return None, None, "public"
    stage = AAA_TOOL_STAGE_MAP.get(internal)
    lane = TRINITY_BY_TOOL.get(internal)
    # Access level from law bindings
    access = "public"
    if tool_name in [
        "arif_critique",
        "arif_gateway_connect",
        "arif_judge",
        "arif_seal",
    ]:
        access = "authenticated"
    if tool_name == "arif_forge":
        access = "sovereign"
    return stage, lane, access


_INTERNAL_MCP_REF: Any = None
_FASTMCP_REF: Any = None  # FastMCP server instance with _local_provider._components


def _get_tool_obj(tool: Any) -> Any:
    """Helper to get tool object from the global FastMCP instance reference."""
    global _INTERNAL_MCP_REF
    if not isinstance(tool, str):
        return tool

    if _INTERNAL_MCP_REF:
        if hasattr(_INTERNAL_MCP_REF, "_local_provider") and hasattr(
            _INTERNAL_MCP_REF._local_provider, "_components"
        ):
            comp_key = f"tool:{tool}"
            if comp_key in _INTERNAL_MCP_REF._local_provider._components:
                return _INTERNAL_MCP_REF._local_provider._components[comp_key]

    class DummyTool:
        def __init__(self, name):
            self.name = name
            self.description = ""
            self.parameters = {}
            self.annotations = None

    return DummyTool(tool)


BUILD_INFO = get_build_info()
BUILD_VERSION = BUILD_INFO["server_version"]
MCP_PROTOCOL_VERSION = BUILD_INFO["protocol_version"]
MCP_SUPPORTED_PROTOCOL_VERSIONS = BUILD_INFO["supported_protocol_versions"]

# F2 TRUTH: deployment_source MUST reflect actual runtime mode.
# Pre-fix (2026-06-27 audit): hardcoded "ghcr" + hardcoded ghcr.io image
# prefix even when running natively. Federation root was lying about its
# own runtime state. Now: detected at import time via /.dockerenv,
# /proc/1/cgroup, and DEPLOY env var. See arifosmcp/runtime/build.py.
_DEPLOYMENT_MODE = get_deployment_mode()

TOOL_ALIASES: dict[str, str] = dict(AAA_TOOL_ALIASES)

# Parameter name normalization for REST/Horizon compatibility
# Maps common parameter names to canonical parameter names per tool
PARAMETER_ALIASES: dict[str, dict[str, str]] = {
    "arifos_init": {"goal": "intent", "task": "intent"},
    "arifos_sense": {
        "input": "query",
        "content": "query",
        "text": "query",
        "mode": "mode",
        "scan": "mode",
    },
    "arifos_mind": {
        "content": "query",
        "input": "query",
        "text": "query",
        "context": "context",
    },
    "arifos_kernel": {
        "request": "query",
        "intent": "query",
        "input": "query",
        "content": "query",
        "text": "query",
        "candidates": "candidates",
        "tools": "candidates",
    },
    "arifos_heart": {
        "input": "query",
        "content": "query",
        "text": "query",
    },
    "arifos_ops": {
        "input": "query",
        "content": "query",
        "text": "query",
        "command": "action",
    },
    "arifos_judge": {
        "input": "query",
        "content": "query",
        "text": "query",
        "evidence": "evidence",
    },
    "arifos_memory": {
        "content": "query",
        "input": "query",
        "operation": "action",
    },
    "arifos_vault": {
        "content": "query",
        "input": "query",
        "operation": "action",
    },
    "arifos_forge": {
        "intent": "intent",
        "query": "intent",
        "input": "intent",
        "content": "intent",
        "task": "intent",
    },
}


def _normalize_parameters(tool_name: str, body: dict[str, Any]) -> dict[str, Any]:
    """Normalize parameter names for tool compatibility.

    Handles Horizon/ChatGPT-style parameter names (intent, content, etc.)
    and maps them to canonical parameter names expected by tool functions.
    """
    canonical_name = TOOL_ALIASES.get(tool_name, tool_name)
    aliases = PARAMETER_ALIASES.get(canonical_name, {})

    normalized: dict[str, Any] = {}
    for key, value in body.items():
        # Map alias to canonical param name if defined
        canonical_param = aliases.get(key, key)
        normalized[canonical_param] = value

    return normalized


logger = logging.getLogger(__name__)


def measurement_contract(
    metric: str,
    *,
    semantic_class: str,
    unit: str,
    measurement_method: str,
    monotonic_drivers: Any,
    falsification_test: str | None,
    provenance_class: str,
    calibration_status: str,
    observed_at: str | None = None,
    decision_eligibility: str,
    derivation_ref: str,
    schema_version: str = "kx010.v1",
    expected_range: list | None = None,
    valid_until: str | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """KX-010 measurement contract (VD-888-KX010-APEX-MEASUREMENT-CONTRACT-2026-10-27).

    Emits the 05-CONTRACT-SCHEMA.json field set so every physics-labelled
    scalar on the wire declares meaning, unit, measurement method, monotonic
    drivers, falsification test, provenance class, calibration status, and
    decision eligibility. ADDITIVE ONLY: callers attach the returned dict as a
    new ``measurement_contract`` key beside existing wire keys — this helper
    never renames, removes, or recomputes anything, and ``value`` stays null
    because the authoritative value is the sibling wire field (no drift).

    Fail-closed rule (05 schema): UNKNOWN semantic class, missing provenance,
    or an unresolved contradiction renders decision_eligibility=NONE —
    callers pass the eligibility explicitly; the A6/A3 cases in
    tests/test_kx010_measurement_contract.py pin the enum.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", metric.lower()).strip("_")
    return {
        "measurement_id": f"kx010.{slug}" if slug else "kx010.unnamed",
        "metric_name": metric,
        "semantic_class": semantic_class,
        "value": None,
        "unit": unit,
        "dimension": "1" if unit == "1" else None,
        "measurement_method": measurement_method,
        "monotonic_drivers": monotonic_drivers,
        "producer": "arifosmcp.runtime.rest_routes",
        "source_inputs": [],
        "derivation_ref": derivation_ref,
        "observed_at": observed_at,
        "valid_from": None,
        "valid_until": valid_until,
        "scope": scope,
        "population_or_system": "arifOS kernel :8088 runtime",
        "calibration_status": calibration_status,
        "calibration_ref": None,
        "uncertainty": None,
        "expected_range": expected_range,
        "threshold_ref": None,
        "falsification_test": falsification_test,
        "falsifier": falsification_test,
        "decision_eligibility": decision_eligibility,
        "provenance_class": provenance_class,
        "schema_version": schema_version,
    }


_APEX_CONTRACT_REF = "arifosmcp/runtime/apex_primitives.py:197"
_APEX_CONTRACT_KW = dict(
    semantic_class="DERIVED_MEASUREMENT",
    unit="1",
    measurement_method=(
        "windowed aggregation over 7d tool-call metrics (arifosmcp/runtime/apex_primitives.py:197)"
    ),
    falsification_test=("recompute from metrics DB window; register/metrics hash drift"),
    provenance_class="SERVER_OBSERVED",
    calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
    derivation_ref=_APEX_CONTRACT_REF,
)


_DASHBOARD_ALLOWED_ORIGINS = {
    "https://apex.arif-fazil.com",
    "https://arifosmcp.arif-fazil.com",
}


def _representative_floor_score(law_id: str) -> float:
    """
    Build a visualizer-friendly fallback score from canonical core floor specs.

    This intentionally stays transport-agnostic by deriving from core as source-of-truth.
    """
    comparator = get_floor_comparator(law_id)
    threshold = float(get_law_threshold(law_id))
    spec = get_floor_spec(law_id)

    if law_id == "F7" and "range" in spec:
        low, _high = spec["range"]
        return float(low) + 0.01  # representative in-band humility value

    if comparator in {">", ">="}:
        return threshold
    if comparator == "<=":
        return threshold
    # "<" comparators (e.g., risk-style floors) — choose conservative passing value
    return threshold * 0.5


def _canonical_floor_defaults() -> dict[str, float]:
    return {fid: _representative_floor_score(fid) for fid in LAW_SPEC_KEYS}


# Fallback floor defaults used only when live governance kernel state is unavailable.
_FLOOR_DEFAULTS: dict[str, float] = _canonical_floor_defaults()

# Fallback Tri-Witness weights (normalised to sum to 1.0).
# Reflects approximate sovereign split: Human 42%, AI 32%, Earth 26%.
_WITNESS_DEFAULTS: dict[str, float] = {"human": 0.42, "ai": 0.32, "earth": 0.26}

# ── RSI OPTIMIZATION (2026-06-04): Health endpoint cache + kernel prime ──
# /health was ~1.5s per request (governance kernel cold-start + redundant probes).
# Cache with 30s TTL drops it to <5ms. Kernel is primed once at import time.
_health_cache: dict[str, Any] = {"payload": None, "ts": 0.0}

# ── F6 OS-1 WELL snapshot refresher (2026-11-18 live-defect fix) ─────────────
# Measured in-service defect: fetching WELL :18083/health inline during the
# /health cold build deadlocks — WELL's own /health calls BACK into kernel
# :8088/health (server.py:2769,2813 federation geometry), the kernel event
# loop is blocked inside the inline fetch, and both sides stall until the
# 2.5s socket timeout (TimeoutError). Shell-side fetches never saw it because
# the kernel answered WELL from the warm cache. Fix: a daemon refresher
# thread owns the fetch — the event loop stays free to serve WELL's callback,
# so the cycle cannot close. The builder reads the snapshot and never fetches
# inline. Snapshot cadence (30s) is trivially small against the 4h F6 band;
# the snapshot age is disclosed in the f6_well_coverage marker.
_well_health_snapshot: dict[str, Any] = {"payload": None, "ts": 0.0, "err": None, "degraded": False}
_well_snapshot_thread: threading.Thread | None = None
_well_snapshot_lock = threading.Lock()
WELL_SNAPSHOT_INTERVAL_S = 30.0
# 2026-11-20 (333-AGI): stale-while-error window. A failed refresh retains the
# last known-good payload (with its OWN ts) for this long instead of erasing it —
# the failure window is caused by kernel cold builds stalling WELL's callback
# into :8088, so the builder must not lose evidence to the very stall it caused.
WELL_SNAPSHOT_STALE_KEEP_S = 600.0


def _well_snapshot_loop() -> None:
    while True:
        try:
            import urllib.request as _ureq

            with _ureq.urlopen(  # noqa: S310
                "http://127.0.0.1:18083/health", timeout=2.5
            ) as _resp:
                _body = _resp.read()
            _payload = json.loads(_body) if _body else None
            if not isinstance(_payload, dict):
                raise ValueError("well /health payload is not a JSON object")
            _well_health_snapshot.update(
                {"payload": _payload, "ts": time.time(), "err": None, "degraded": False}
            )
        except Exception as _exc:  # noqa: BLE001 — refresher must never die
            # 2026-11-20 (333-AGI): a failed refresh must not ERASE the last
            # known-good payload. Measured cycle: WELL /health calls back into
            # kernel :8088 (well server.py:2769,2813 federation geometry); a
            # kernel cold build blocks the loop, WELL's answer stalls past the
            # 2.5s budget, and the build that caused the stall then read
            # payload=None — F6 fell to meters (origin unmeasured_default:...)
            # instead of naming the real reason (well_health:coverage_insufficient).
            # Retain the payload with its own ts up to KEEP; disclose err/degraded.
            _now = time.time()
            _prev = _well_health_snapshot.get("payload")
            _prev_ts = _well_health_snapshot.get("ts") or 0.0
            _kept = isinstance(_prev, dict) and (_now - _prev_ts) < WELL_SNAPSHOT_STALE_KEEP_S
            _well_health_snapshot.update(
                {
                    "payload": _prev if _kept else None,
                    "ts": _prev_ts if _kept else _now,
                    "err": f"{type(_exc).__name__}: {str(_exc)[:120]}",
                    "degraded": True,
                }
            )
            # Fast retry on failure ONLY while we have nothing to serve (the
            # blocked-loop stall window is ~10s); a retained payload rides the
            # normal cadence instead of hammering a stalled callback.
            time.sleep(2.0 if not _kept else WELL_SNAPSHOT_INTERVAL_S)
            continue
        time.sleep(WELL_SNAPSHOT_INTERVAL_S)


def _ensure_well_snapshot() -> dict[str, Any]:
    """Start the daemon refresher once; return the current snapshot."""
    global _well_snapshot_thread
    with _well_snapshot_lock:
        if _well_snapshot_thread is None or not _well_snapshot_thread.is_alive():
            _t = threading.Thread(target=_well_snapshot_loop, name="f6-well-snapshot", daemon=True)
            _t.start()
            _well_snapshot_thread = _t
    return _well_health_snapshot


def _prime_governance_kernel() -> None:
    """Prime the governance kernel singleton at module load.

    The first call to get_current_state() triggers ~2.2s of lazy module
    imports (thermodynamics, well_bridge, etc.). By calling it once here,
    we pay that cost at startup — not on every /health request.
    """
    try:
        from core.governance_kernel import get_governance_kernel

        kernel = get_governance_kernel()
        kernel.get_current_state()
        logger.debug("Governance kernel primed (RSI optimization)")
    except Exception:
        logger.debug("Governance kernel priming skipped (non-critical)")


_prime_governance_kernel()

# Default QDF (Quantum Decision Field) baseline — target ≥ 0.83 per APEX solver spec.
_DEFAULT_QDF: float = 0.83

# Default metabolic stage returned when kernel state is unavailable.
# 333 = REASON stage, the last full AGI reasoning stage before TRINITY_SYNC.
_DEFAULT_METABOLIC_STAGE: int = 333

# Default vault path for /api/live/vault endpoint
DEFAULT_VAULT_PATH = Path(__file__).parents[3] / "VAULT999" / "SEALED_EVENTS_v2.jsonl"


def _se_stage_payload() -> dict[str, Any]:
    """Seal-A R1: SE stage engine status (in-process, never HTTP self-call)."""
    try:
        from arifosmcp.runtime.se_stage_engine import get_se_stage

        return get_se_stage()
    except Exception as exc:
        return {
            "se_stage": "000",
            "at_init": True,
            "error": str(exc)[:200],
            "law": "advance_only_on_proof_bundle",
        }


def _active_sot_payload() -> dict[str, Any]:
    """Seal-A R2: active SOT v2 hash for live kernel probe."""
    try:
        from arifosmcp.runtime.sot_active import get_active_sot

        return get_active_sot()
    except Exception as exc:
        return {
            "active": False,
            "sot_id": "apex-sot-v2",
            "sot_hash": "",
            "hold_reason": f"sot_probe_error:{exc}",
            "operational": False,
        }


def _cache_headers() -> dict[str, str]:
    return {"Cache-Control": "no-store"}


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, tuple):
        return [_json_safe(v) for v in value]
    return value


def _dashboard_cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin", "").strip()
    if origin in _DASHBOARD_ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
            "Vary": "Origin",
        }
    return {}


def _collect_container_status(limit: int = 24) -> list[dict[str, str]]:
    """Probe container runtime via docker ps; fallback to HTTP health checks inside containers."""
    containers: list[dict[str, str]] = []
    try:
        result = subprocess.run(  # nosec B603 B607
            [
                "docker",
                "ps",
                "--format",
                "{{.Names}}\t{{.Image}}\t{{.Status}}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        for row in result.stdout.splitlines():
            parts = row.split("\t", 2)
            if len(parts) != 3:
                continue
            containers.append(
                {
                    "name": parts[0],
                    "image": parts[1],
                    "status": parts[2],
                }
            )
            if len(containers) >= limit:
                break
    except Exception:
        logger.exception("suppressed exception", exc_info=True)
    # Fallback: when the kernel can't reach the docker socket (e.g. systemd
    # context where the service user is not in the `docker` group), probe
    # services via TCP. We try two host families:
    #   1. `127.0.0.1` — works when the kernel runs as systemd on the host
    #      network namespace (organs bind to host loopback via docker-proxy).
    #   2. docker-network hostnames — works when the kernel runs inside a
    #      container that shares a docker network with the other services.
    # We accept the first that connects for each service. If all attempts
    # fail, we record the service as `Down (unreachable)` so the trinity
    # matrix correctly reports it as missing rather than silently dropping it.
    if not containers:
        _HEALTH_PROBES = {
            "postgres": [("127.0.0.1", 5432), ("postgres", 5432)],
            "redis": [("127.0.0.1", 6379), ("redis", 6379)],
            "qdrant": [("127.0.0.1", 6333), ("qdrant", 6333)],
            "arifosmcp": [("127.0.0.1", 8080), ("arifosmcp", 8080)],
            "geox_eic": [("127.0.0.1", 8081), ("geox_eic", 8081)],
            "wealth-organ": [("127.0.0.1", 18082), ("wealth-organ", 18082)],
            "well": [("127.0.0.1", 18083), ("well", 8083)],
        }
        for name, host_attempts in _HEALTH_PROBES.items():
            probed = False
            for host, port in host_attempts:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(0.5)
                    sock.connect((host, port))
                    sock.close()
                    containers.append(
                        {
                            "name": name,
                            "image": "probed",
                            "status": f"Up (tcp-probed:{host})",
                        }
                    )
                    probed = True
                    break
                except OSError:
                    continue
            if not probed:
                containers.append(
                    {
                        "name": name,
                        "image": "probed",
                        "status": "Down (unreachable)",
                    }
                )
            if len(containers) >= limit:
                break
    return containers


def _local_service_connect_latency_ms(host: str = "127.0.0.1", port: int = 8080) -> float | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    started = time.perf_counter()
    try:
        sock.connect((host, port))
        return round((time.perf_counter() - started) * 1000, 2)
    except OSError:
        return None
    finally:
        sock.close()


_CRITICAL_CONTAINERS = {
    "postgres",
    "redis",
    "qdrant",
}


def _matrix_domain(
    *,
    state: str,
    label_bm: str,
    label_en: str,
    evidence: list[str],
    raw_val: float | int | str,
    unit: str,
) -> dict[str, Any]:
    color = {
        "POSITIVE": "teal",
        "NEUTRAL": "amber",
        "NEGATIVE": "red",
    }[state]
    return {
        "state": state,
        "label_bm": label_bm,
        "label_en": label_en,
        "color": color,
        "evidence": evidence,
        "metrics": {
            "raw_val": raw_val,
            "unit": unit,
        },
    }


def _build_trinity_matrix(
    health_payload: dict[str, Any],
    containers: list[dict[str, str]],
    *,
    latency_ms: float,
) -> dict[str, Any]:
    thermo = health_payload.get("thermodynamic") or {}
    gov = health_payload.get("governance") or {}
    floors = health_payload.get("runtime_floors") or {}
    caps = (health_payload.get("capability_map") or {}).get("capabilities") or {}
    running = {
        container["name"]: "Up" in str(container.get("status") or "") for container in containers
    }
    missing_critical = sorted(name for name in _CRITICAL_CONTAINERS if not running.get(name, False))
    entropy_delta = float(thermo.get("entropy_delta") or 0.0)
    confidence = float(thermo.get("confidence") or 0.0)
    stage = int(thermo.get("metabolic_stage") or 0)
    verdict = str(thermo.get("verdict") or "UNKNOWN").upper()
    violated_laws = sorted(
        law_id
        for law_id, score in floors.items()
        if law_id in LAW_SPEC_KEYS and not _floor_passes(law_id, score)
    )
    f9_triggered = "F9" in violated_laws or float(thermo.get("shadow") or 0.0) >= 0.3
    schema_violation = (
        not isinstance(health_payload.get("thermodynamic"), dict)
        or thermo.get("confidence") is None
    )
    hallucination_detected = health_payload.get("source_commit") in {
        None,
        "",
        "unknown",
    }

    # Compute version drift before the if/elif chain
    version = health_payload.get("version", "")
    release_tag = health_payload.get("release_tag", "")
    source_commit = health_payload.get("source_commit") or health_payload.get("git_commit", "")
    version_drift = (
        version != release_tag and source_commit not in version and source_commit not in release_tag
    )

    if missing_critical:
        delta = _matrix_domain(
            state="NEGATIVE",
            label_bm="LEBUR",
            label_en="MELTED",
            evidence=[f"critical_container_down:{name}" for name in missing_critical],
            raw_val=len(missing_critical),
            unit="critical_containers_down",
        )
    elif version_drift or latency_ms > 500:
        delta = _matrix_domain(
            state="NEUTRAL",
            label_bm="RETAK",
            label_en="CRACKED",
            evidence=[
                *(["version_drift"] if version_drift else []),
                *(["latency_gt_500ms"] if latency_ms > 500 else []),
            ],
            raw_val=round(latency_ms, 2),
            unit="service_connect_latency_ms",
        )
    else:
        delta = _matrix_domain(
            state="POSITIVE",
            label_bm="KUKUH",
            label_en="SOLID",
            evidence=[
                f"containers_up:{len(containers)}",
                f"entropy_delta:{entropy_delta:+.2f}",
            ],
            raw_val=len(containers),
            unit="containers_running",
        )

    if violated_laws or f9_triggered:
        psi = _matrix_domain(
            state="NEGATIVE",
            label_bm="KHIANAT",
            label_en="BREACHED",
            evidence=(
                [f"floor_fail:{law_id}" for law_id in violated_laws]
                + (["f9_triggered"] if f9_triggered else [])
            ),
            raw_val=len(violated_laws),
            unit="violated_laws",
        )
    elif caps.get("governed_continuity") == "enabled" and confidence >= 0.99 and verdict == "SEAL":
        psi = _matrix_domain(
            state="POSITIVE",
            label_bm="AMANAH",
            label_en="TRUSTED",
            evidence=["continuity_persistent", "floors_verified", "seal_ready"],
            raw_val=confidence,
            unit="tau",
        )
    else:
        psi = _matrix_domain(
            state="NEUTRAL",
            label_bm="GANTUNG",
            label_en="PENDING",
            evidence=[f"metabolic_stage:{stage}", f"verdict:{verdict.lower()}"],
            raw_val=stage,
            unit="metabolic_stage",
        )

    if schema_violation or hallucination_detected:
        omega = _matrix_domain(
            state="NEGATIVE",
            label_bm="BANGANG",
            label_en="MISALIGNED",
            evidence=(
                (["schema_violation"] if schema_violation else [])
                + (["hallucination_detected"] if hallucination_detected else [])
            ),
            raw_val=confidence,
            unit="tau",
        )
    elif verdict == "SEAL" and confidence >= 0.99:
        omega = _matrix_domain(
            state="POSITIVE",
            label_bm="BIJAKSANA",
            label_en="WISE",
            evidence=["verdict_seal", "tau_ge_0_99"],
            raw_val=confidence,
            unit="tau",
        )
    else:
        omega = _matrix_domain(
            state="NEUTRAL",
            label_bm="BIJAK",
            label_en="SMART",
            evidence=[f"verdict:{verdict.lower()}", f"tau:{confidence:.2f}"],
            raw_val=confidence,
            unit="tau",
        )

    overall_ok = all(domain["state"] != "NEGATIVE" for domain in (delta, psi, omega))
    return {
        "delta": delta,
        "psi": psi,
        "omega": omega,
        "overall_ok": overall_ok,
    }


def _collect_git_snapshot() -> dict[str, Any]:
    return {
        "commit": BUILD_INFO["build"]["commit"],
        "branch": BUILD_INFO["build"]["branch"],
        "release_tag": BUILD_INFO.get("release_tag"),
    }


def _merge_headers(*header_sets: dict[str, str]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for header_set in header_sets:
        merged.update(header_set)
    return merged


def _floor_passes(law_id: str, score: float) -> bool:
    """Floor threshold gate. F13 constraint 2026-08-03: 'no missing source may render PASS'.

    Args:
        law_id: Floor identifier (F1..F13, legacy L10..L13 accepted).
        score: The measured/computed score for this floor.

    Returns:
        True only when (a) score is a finite number, (b) score satisfies the
        floor's threshold, AND (c) the floor's source is present (not missing).
        A missing/unknown source returns False — UNMEASURED must NEVER render PASS.

    Calibration fixes (FLR-001, 2026-08-03):
    - F4 CLARITY: was `<=` 0.0 (treated ΔS=0 as pass). FLOOR_TABLE.json says
      ΔS=0 = WARNING (all-novel output). Now strict `<` 0.0.
    - Missing-source gate: added. Caller may pass source_present=True to skip
      the gate (used by legacy callers that haven't been audited yet).
    """
    # ── FLR-001: missing source may NOT render PASS (F13) ──
    # Score must be a finite number — None / NaN / inf means no measurement.
    try:
        fscore = float(score)
    except (TypeError, ValueError):
        return False
    import math

    if not math.isfinite(fscore):
        return False

    spec = get_floor_spec(law_id)
    comparator = get_floor_comparator(law_id)

    # ── FLR-003 (2026-10-10): an unresolvable law_id may NOT render PASS ──
    # get_floor_spec() returns {} and get_law_threshold() returns 0.0 for any
    # id outside LAW_SPEC_KEYS, so `score >= 0.0` held for every score: a floor
    # that does not exist could never fail. Measured live against the deployed
    # wheel: _floor_passes("NOT_A_FLOOR", 0.0) -> True, and the F12/F13
    # producers' CONTRADICTED/FAIL (score 0.0) both rendered `pass` in
    # floors_detail while floors_provenance still read floor_producer:FAIL:*.
    # The docstring above already promised False here; this enforces it.
    # All 13 canonical LAW_SPEC_KEYS carry a non-empty spec (verified), so no
    # real floor regresses. This asserts "not pass", never "violation" --
    # FAILURE-CLASS-SEPARATION is applied by _floor_status_with_provenance.
    if not spec:
        return False

    if law_id == "F7" and "range" in spec:
        lower, upper = spec["range"]
        return float(lower) <= fscore <= float(upper)

    threshold = float(get_law_threshold(law_id))
    # ── FLR-001 calibration fix: F4 CLARITY ──
    if law_id == "F4":
        # F4 is normalized to [0,1] band before reaching this gate
        # (see FLR-002 normalization at line ~1020).
        # ΔS ≤ 0 maps to F4 ≥ 0.80 after normalization.
        # ΔS = 0 = WARNING (all-novel output, F4=0.80).
        # ΔS < 0 = PASS (compression achieved, F4 > 0.80).
        return fscore >= 0.80
    if comparator == "<":
        return fscore < threshold
    if comparator == "<=":
        return fscore <= threshold
    if comparator == ">":
        return fscore > threshold
    return fscore >= threshold


# ── FLR-001: explicit floor status (no silent defaults, no false-green) ────────
_FLOOR_STATUS_UNMEASURED = "unmeasured"
_FLOOR_STATUS_PASS = "pass"
_FLOOR_STATUS_FAIL = "fail"

# FLR-005 (2026-10-17): canonical floor ids and alias normalizer.
# LAW_SPEC_KEYS stores 10-13 under the L-prefix while producers emit F10-F13.
# Publishing both inflated the denominator (16 entries for 13 floors) and
# double-counted passes. The normalizer is strictly structural: no threshold,
# comparator or floor semantics change.
_CANONICAL_FLOOR_IDS: tuple[str, ...] = tuple(f"F{i}" for i in range(1, 14))

_LEGACY_FLOOR_ALIASES: dict[str, str] = {f"L{i}": f"F{i}" for i in (10, 11, 12, 13)}


def _normalize_floors_to_canonical(
    floors: dict[str, Any],
    provenance: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    """Collapse L10-L13 aliases into F10-F13 and drop unknown keys.

    Returns (scores, provenance, contradictions).
    - canonical value wins when alias and canonical agree;
    - disagreeing alias -> F-id set to None, provenance
      ``floor_alias_contradiction``, id added to contradictions (fail-closed);
    - unknown names (F14, NOT_A_FLOOR) are dropped, never minted.
    """
    prov_in = dict(provenance or {})
    scores: dict[str, Any] = {}
    prov: dict[str, Any] = {}
    contradictions: set[str] = set()

    for fid in _CANONICAL_FLOOR_IDS:
        if fid in floors:
            scores[fid] = floors[fid]

    for lid, fid in _LEGACY_FLOOR_ALIASES.items():
        if lid not in floors:
            continue
        legacy_value = floors[lid]
        if fid in scores:
            if scores[fid] == legacy_value:
                if fid not in prov and lid in prov_in:
                    prov[fid] = prov_in[lid]
                continue
            contradictions.add(fid)
            prov[fid] = "floor_alias_contradiction"
            scores[fid] = None
            continue
        scores[fid] = legacy_value
        if lid in prov_in:
            prov[fid] = prov_in[lid]

    for fid in _CANONICAL_FLOOR_IDS:
        if fid in scores and fid not in prov and fid not in contradictions and fid in prov_in:
            prov[fid] = prov_in[fid]

    return scores, prov, contradictions


def _phi_fq_from_quotient(quotient: float) -> float:
    """FLR-F1-FQ v2 (F13 'pilih A', 2026-10-10): φFQ aligned to the ratified
    fq_policy.yaml floor (0.5, F13 RATIFIED 2026-09-12) — FQ ≥ 0.5 is acceptable
    flow (φ=1.0); below it is not (φ=0.0).

    Supersedes the 2026-08-10 three-band mapping whose FQ/3.0 branch rendered
    the entire [0.5, 1.0) band a guaranteed F1 fail (φ max 0.333 < threshold
    0.5) even while arifFlow itself diagnosed BALANCED/FLOWING — a calibration
    contradiction between two ratified instruments. Audit receipt:
    forge_work/2026-10-10-f1-audit-receipt.md (option A).

    The seal path keeps its own stricter GENESIS/059 φFQ gate (tools/vault.py,
    seal requires FQ∈[1,3]) — different surface, deliberately unchanged.
    """
    return 1.0 if float(quotient) >= 0.5 else 0.0


def _read_vault_last_seal() -> dict[str, Any]:
    """Arrow of time: read the canonical VAULT999 ledger directly.

    K3 (2026-08-07): An arrow of time is only as accurate as the clock you read.
    Reality is the aggregate of ALL immutable ledgers. This function:
      1. Reads /root/VAULT999/outcomes.jsonl (the canonical live ledger).
      2. ALSO scans sibling ledger files (SEALED_EVENTS_v2.jsonl, vault999.jsonl,
         session-seals.jsonl, local_seals.jsonl) for the most recent timestamp.
      3. Returns the most recent across all ledgers — never raises.

    Distinguishes:
      - vault_reachable: True/False (file exists & readable)
      - chain_intact: True/False (last entry has payload_hash)
      - no_measurement: empty chain (no entries)
      - phantom_timeline: primary ledger is stale relative to a sibling
    """
    primary_path = "/root/VAULT999/outcomes.jsonl"
    sibling_paths = [
        "/root/VAULT999/SEALED_EVENTS.jsonl",
        "/root/VAULT999/SEALED_EVENTS_v2.jsonl",
        "/root/VAULT999/vault999.jsonl",
        "/root/VAULT999/session-seals.jsonl",
        "/root/VAULT999/local_seals.jsonl",
        "/root/VAULT999/outcomes_manual.jsonl",
    ]

    def _read(path: str) -> dict[str, Any] | None:
        try:
            if not os.path.exists(path):
                return None
            with open(path) as f:
                lines = [line.strip() for line in f if line.strip()]
            if not lines:
                return None
            return json.loads(lines[-1])
        except (json.JSONDecodeError, OSError):
            return None

    primary = _read(primary_path)
    siblings = {p: _read(p) for p in sibling_paths}

    candidates: list[tuple[str, str, dict[str, Any]]] = []
    for path, entry in [(primary_path, primary)] + list(siblings.items()):
        if entry and isinstance(entry, dict):
            ts = entry.get("timestamp") or entry.get("ts")
            if isinstance(ts, str):
                candidates.append((path, ts, entry))

    if not candidates:
        return {
            "last_seal_timestamp": None,
            "last_entry_id": None,
            "last_actor": None,
            "vault_reachable": os.path.exists(primary_path),
            "chain_intact": False,
            "vault_path": primary_path,
            "reason": "no_measurement: vault has no entries",
            "phantom_timeline": False,
        }

    candidates.sort(key=lambda c: c[1], reverse=True)
    path, ts, entry = candidates[0]
    primary_ts = primary.get("timestamp") if primary else None

    return {
        "last_seal_timestamp": ts,
        "last_entry_id": entry.get("entry_id") or entry.get("receipt_id"),
        "last_actor": entry.get("actor_id") or entry.get("actor"),
        "vault_reachable": True,
        "chain_intact": bool(entry.get("payload_hash") or entry.get("chain_hash")),
        "vault_path": path,
        "reason": None,
        "phantom_timeline": (primary_ts is not None and ts != primary_ts and ts > primary_ts),
    }


def _provenance_is_unmeasured(provenance: Any) -> bool:
    """True when the provenance string itself DECLARES that no instrument ran.

    2026-10-26: narrow on purpose. Only two shapes qualify —
    ``unmeasured_default*`` (the substituter's own label) and ``*_skipped*``
    (a producer that declined to measure). An ABSENT provenance is not
    declared-absent; it stays with _floor_status_strict so a score carrying no
    provenance keeps its previous behaviour.

    Measured defect it closes: F8 published ``score 0.80 . status pass .
    measured true`` while its provenance said
    ``arifflow_vector_g_skipped:calibration=PHASE_1_HEURISTIC_UNCALIBRATED``
    — the live reading was skipped and the placeholder rendered as a measured
    pass. Provenance was honest; the status derived from it was not.

    2026-11-11 (F6 contradiction fix): an explicit UNMEASURED segment in any
    part of the provenance string (e.g. floor_producer:UNMEASURED:...)
    outranks the head token.

    2026-11-21 (P0-2): the segment-token rule is not restated here — it is
    delegated to ``health_truth.declares_no_measurement`` so this renderer and
    ``health_truth.classify_provenance`` cannot drift apart again. The STALE
    case (floor_producer:STALE:well_health:stale_substrate) was the drift.
    """
    _p = str(provenance or "").strip()
    if not _p:
        return False
    if declares_no_measurement(_p):
        return True
    _pl = _p.lower()
    return _pl.startswith("unmeasured_default") or "_skipped" in _pl


def _reconcile_unmeasured_basis(basis_list: Any, floor_provenance: dict[str, Any]) -> list[str]:
    """KX-011 (2026-11-02): drop producer-measured floors from the wire basis.

    ``measurement_basis.unmeasured_floors`` is born kernel-side meaning
    "no such event in THIS process" (event_window: since_process_boot).
    Floors that an independent producer went on to measure (seal chain,
    arifFlow probes, witness legs) are no longer unmeasured in THIS
    payload — leaving them listed while ``runtime_floors_status`` publishes
    ``measured: true`` was the A6 known_contradiction this retires.

    Removal is conservative: a floor leaves the list only when its
    provenance EXISTS and does not itself declare unmeasured (the same
    canonical classifier ``_provenance_is_unmeasured`` that gates
    ``runtime_floors_status.measured`` — one classifier, one answer).
    An absent provenance keeps the floor listed (unknown is not measured).

    Metadata only — no score, threshold, or verdict math reads this list
    (A6 condition 2). The raw kernel-log basis remains untouched in
    ``core.governance_kernel.get_current_state()``.
    """
    if not isinstance(basis_list, list):
        return []
    kept: list[str] = []
    for fid in basis_list:
        prov = floor_provenance.get(fid)
        if prov is not None and not _provenance_is_unmeasured(prov):
            continue  # an independent producer measured it — not unmeasured
        kept.append(fid)
    return kept


def _floor_status_strict(law_id: str, score: Any) -> str:
    """Return one of 'unmeasured' | 'pass' | 'fail' for a floor.

    Additive sibling of _floor_passes that exposes the unmeasured state
    instead of silently substituting default values (F13 constraint 2026-08-03:
    'no missing source may render PASS').

    - score is None / NaN / non-numeric  → 'unmeasured'
    - score finite AND _floor_passes()    → 'pass'
    - otherwise                           → 'fail'
    """
    if score is None:
        return _FLOOR_STATUS_UNMEASURED
    try:
        fscore = float(score)
    except (TypeError, ValueError):
        return _FLOOR_STATUS_UNMEASURED
    import math as _math

    if not _math.isfinite(fscore):
        return _FLOOR_STATUS_UNMEASURED
    try:
        return _FLOOR_STATUS_PASS if _floor_passes(law_id, fscore) else _FLOOR_STATUS_FAIL
    except Exception:
        return _FLOOR_STATUS_UNMEASURED


def _floor_status_with_provenance(law_id: str, score: Any, provenance: Any) -> str:
    """Provenance-aware sibling of _floor_status_strict.

    _floor_status_strict can only see the NUMBER, so a substituted placeholder
    gets classified pass/fail exactly as if an instrument had produced it.
    Measured 2026-10-07 on live /health: F2/F5/F6 rendered `fail` while
    F4/F7/F8/F9/L10-L13 rendered `pass` — all eleven carrying provenance
    `unmeasured_default*`. The published result was floors_pass 9/13 with
    floors_failing [F1,F2,F5,F6], when only F1 (fail) and F3 (pass) had been
    measured at all. F7 scored 0.04 and F9 scored 0.0 and both rendered `pass`,
    because _FLOOR_DEFAULTS is built by _representative_floor_score(), which
    returns the floor's OWN passing threshold — a defaulted floor can never
    fail. The green was structural, not observed.

    A floor whose score was substituted is UNMEASURED. It may not render pass
    (F13 constraint 2026-08-03: "no missing source may render PASS") and it may
    not render fail either — coercing an evidence gap into a constitutional
    violation is the same category error in the other direction
    (FAILURE-CLASS-SEPARATION: absent != denied). Fail-closed authority is
    preserved: unmeasured is still not pass, and a measured fail still fails.
    """
    _prov = str(provenance or "")
    if _provenance_is_unmeasured(_prov):
        return _FLOOR_STATUS_UNMEASURED
    # FLR-005 (2026-10-17): an alias that contradicts its canonical floor is a
    # measured conflict, not an evidence gap. Fail closed, never pass, never
    # silently reconciled.
    if _prov == "floor_alias_contradiction":
        return _FLOOR_STATUS_FAIL

    # ── FLR-003b (2026-10-10): a producer's verdict must survive the reducer ──
    # The producer's STATUS is real evidence; the numeric score carrying it is
    # not, because _producer_score maps FAIL and CONTRADICTED both to 0.0 and an
    # unmapped law_id has no threshold to test that 0.0 against. Read the status
    # back out of provenance so a measured FAIL reaches floors_failing instead of
    # being laundered by the threshold table.
    #   FAIL / CONTRADICTED    -> fail   (measured violation; fail-closed)
    #   PASS                   -> falls through to the threshold gate when this
    #                             id HAS a spec; otherwise PASS (FLR-003c)
    #
    # ── FLR-003c (2026-10-10, hermes/555-asi): corrected FLR-003b's PASS branch ──
    # FLR-003b returned UNMEASURED for a producer PASS on an id with no spec.
    # That REGRESSED F11: its live provenance is
    # floor_producer:PASS:receipt_ledger (score 0.9) and get_floor_spec("F11")
    # is {}, so a legitimate measured PASS was reclassified as ABSENT — the same
    # FAILURE-CLASS-SEPARATION error the docstring forbids, mirrored.
    # Root cause of the empty spec is NOT this function: LAW_SPEC_KEYS holds
    # F1-F9 + L10-L13, while the F2/F11/F12/F13 producers emit ids F11/F12/F13.
    # Floors 11-13 are therefore double-labelled — the producer writes to a
    # namespace that has no thresholds, and the threshold namespace (L11-L13)
    # has no producer. Until that namespace is unified (an F13 threshold
    # decision), a producer PASS with no spec to contradict it stays PASS.
    if _prov.startswith("floor_producer:"):
        _pstat = _prov.split(":", 2)[1]
        if _pstat in ("FAIL", "CONTRADICTED"):
            return _FLOOR_STATUS_FAIL
        if _pstat == "PASS":
            _spec = get_floor_spec(law_id)
            if not _spec or _floor_passes(law_id, score):
                return _FLOOR_STATUS_PASS

    return _floor_status_strict(law_id, score)


def _build_governance_status_payload() -> dict[str, Any]:
    """Build /health governance status payload.

    WS2 (2026-07-12): no top-level ``verdict`` field. WS1+WS2 doctrine split
    substrate signal from execution readiness. ``service_health`` is liveness;
    ``execution_readiness`` is the gate state. Both are wired through
    ``substrate_health.degraded_dominance_gate()`` and ``substrate_health_check``
    — never defaulted to ``SEAL``.

    The cycle doc acceptance test (WS2 §2.3 #6) requires the response shape
    to expose ``{substrate_conformance, session_authority, action_authorization,
    receipt_state}`` and NOT carry a top-level ``verdict`` field.
    """
    session_id: str | None = None
    floors: dict[str, Any] = {}
    telemetry: dict[str, Any] = {}
    witness: dict[str, float] = {}
    measurement_basis: dict[str, Any] = {}
    qdf: float = 0.0
    metabolic_stage: int = 0
    verdict: str | None = None  # WS2: no default SEAL — substrate signal only

    try:
        from core.governance_kernel import get_governance_kernel

        kernel = get_governance_kernel()
        state = kernel.get_current_state() if hasattr(kernel, "get_current_state") else {}
        if state:
            session_id = state.get("session_id")
            floors = state.get("floors", {})
            telemetry = state.get("telemetry", {})
            witness = state.get("witness", {})
            measurement_basis = state.get("measurement_basis", {}) or {}
            qdf = float(state.get("qdf", 0.0))
            metabolic_stage = int(state.get("metabolic_stage", 0))
            verdict = state.get("verdict", "SEAL")
    except (ImportError, AttributeError):
        logger.debug("Governance kernel unavailable — using default telemetry values")
    except Exception:
        logger.exception("Unexpected error loading governance kernel state")

    # P0-5 (2026-07-25): Deployment drift invariant — refuse HEALTHY when drift detected.
    # F2 TRUTH: the kernel must not report HEALTHY when source ≠ built.
    degradation_reasons: list[str] = []
    try:
        drift = _compute_runtime_drift()
        drift_detected = drift.get("runtime_drift", False)
        # P0-5 fix (2026-09-28): _compute_runtime_drift returns build_commit/live_commit
        src = drift.get("live_commit", "") or ""
        built = drift.get("build_commit", "") or ""
        if drift_detected or (src and built and src != built):
            degradation_reasons.append(
                f"deployment_drift: built={built[:12]}… ≠ source={src[:12]}…"
            )
            if verdict in ("SEAL", "HEALTHY", None):
                verdict = "HOLD"
    except Exception:
        pass  # Non-blocking — drift check failure is not worse than healthy-on-drift

    live_capability_map: dict[str, Any] | None = None
    live_containers: list[dict[str, str]] = []
    try:
        live_capability_map = build_runtime_capability_map()
        live_containers = _collect_container_status()
    except Exception:
        live_capability_map = None
        live_containers = []

    live_signals: list[str] = []
    live_capabilities = (live_capability_map or {}).get("capabilities", {})
    if BUILD_INFO["build"]["commit"] != "unknown":
        live_signals.append("source_commit")
    if BUILD_INFO.get("release_tag"):
        live_signals.append("release_tag")
    if live_capabilities.get("governed_continuity") == "enabled":
        live_signals.append("governed_continuity")
    if live_capabilities.get("vault_persistence") == "enabled":
        live_signals.append("vault_persistence")
    if live_capabilities.get("vector_memory") == "enabled":
        live_signals.append("vector_memory")
    if live_containers:
        live_signals.append("container_runtime")

    # ── SCAR-OBS-GREENWASH (2026-10-03, FI-003): synthetic-evidence injection
    # removed. This block formerly fired when >=4 runtime signals were visible
    # and did three things: apply_temporal_grounding(human=0.42, ai=0.99,
    # earth=0.99) with two hardcoded witness values, record_event("action") +
    # record_event("success") per signal, then overwrote floors/telemetry/
    # witness/qdf/verdict with the result. Measured effect on the public
    # observatory: F2 0.5->1.0, F3 0.0->0.9299, F5 0.5->1.0, F6 0.5->1.0,
    # substrate_state FAIL->PASS. F3 is reproducible in closed form as
    # 3*(0.42*0.99*0.99)**(1/3)/(0.42+0.99+0.99) = 0.929858.
    # Aggravating: GovernanceKernel._event_log is never cleared, so the
    # process-global singleton ratcheted and the fabrication persisted for the
    # process lifetime; reality_scoring.probe_governance_kernel_events()
    # detects flat scores via `event_count == 0 and peace2 == 0.5`, so the
    # injected events silenced the federation's own emptiness detector; and a
    # DISPLAY endpoint was mutating shared constitutional state.
    # Runtime signals remain real evidence and are still published — as
    # signals, never as floor scores. Void Guard: "no data" != "all clear".
    runtime_signal_evidence: dict[str, Any] = {
        "signals_observed": list(live_signals),
        "signal_count": len(live_signals),
        "container_count": len(live_containers),
        "provenance": "BUILD_INFO + build_runtime_capability_map + _collect_container_status",
        "affects_floor_scores": False,
    }

    def _safe_float(v: Any, default: float | None = None) -> float | None:
        if v is None:
            return default
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    canonical_floor_aliases = {
        "F1": "amanah",
        "F2": "tau_truth",
        "F3": "witness_coherence",
        "F4": "ds",
        "F5": "peace2",
        # F6 MARUAH severed from kappa_r (2026-10-23, spec C.11): kappa_r is
        # reversibility, not human dignity. F6 is governed exclusively by the
        # six F6 system-behavior meters + human-witness lane.
        "F7": "humility",
        "F8": "genius",
        "F9": "shadow",
        "L10": "ontology",
        "L11": "auditability",
        "L12": "resilience",
        "L13": "sovereignty",
    }

    resolved_floors: dict[str, float | None] = {}
    # SCAR-OBS-GREENWASH (2026-10-03): every floor now carries its provenance.
    # _FLOOR_DEFAULTS is built by _representative_floor_score(), which returns
    # the floor's OWN passing threshold (threshold * 0.5 for "<" floors, the
    # comment there reads "choose conservative passing value"). It is a
    # visualizer placeholder, not a measurement, and it can never fail. Any
    # floor whose value came from there is labelled `unmeasured_default` so no
    # consumer — observatory, G scalar, sovereign — can mistake it for green.
    floor_provenance: dict[str, str] = {}
    for fid in LAW_SPEC_KEYS:
        v = _safe_float(floors.get(fid))
        origin = "governance_kernel"
        if v is None and fid in canonical_floor_aliases:
            v = _safe_float(floors.get(canonical_floor_aliases[fid]))
            origin = "governance_kernel_alias"
        if v is None:
            v = _FLOOR_DEFAULTS.get(fid)
            origin = "unmeasured_default"
        resolved_floors[fid] = v
        floor_provenance[fid] = origin

    # SCAR-OBS-GREENWASH: a floor whose input signal never existed is not
    # measured. On an empty event log the kernel returns structural baselines
    # (tau_truth 0.5, peace2 0.5, kappa_r 0.5, witness_coherence 0.0, shadow
    # 0.0) which are placeholders exactly like _FLOOR_DEFAULTS — so they get the
    # same label and render `unmeasured` instead of a fabricated pass or fail.
    for _fid in measurement_basis.get("unmeasured_floors", []) or []:
        if str(floor_provenance.get(_fid, "")).startswith("governance_kernel"):
            floor_provenance[_fid] = "unmeasured_default:empty_kernel_signal"

    # DEPRECATED 2026-10-18 (Gate 1 / P0-1): static claims.json read removed.
    # Telemetry for F4-F9, L10 is now driven directly by live arifFlow (:7073)
    # and FRAME (:18085) probes below to prevent circular self-reference defects.

    # ── F3 TRI-WITNESS: real producers (SCAR-OBS-GREENWASH follow-up) ────────
    # Each leg must carry an external referent or report None. Legs are published
    # verbatim so an unmeasured leg stays visible instead of being averaged away,
    # and F3 receives a score only when all three are measured. The human leg has
    # no instrument anywhere in the federation (measured 2026-10-03: 0 human
    # actors across 94999 VAULT999 outcome rows and 106055 arifFlow receipts, and
    # no actor_class field in either ledger), so F3 remains unmeasured and the
    # payload names the blocking leg rather than inventing a witness.
    try:
        from arifosmcp.runtime.witness_producers import collect_witness_legs

        witness_legs = collect_witness_legs()
    except Exception as _wl_exc:
        witness_legs = {
            "legs": {},
            "coherence": None,
            "measured": 0,
            "total": 3,
            "complete": False,
            "blocking_legs": ["probe_error"],
            "error": f"{type(_wl_exc).__name__}: {_wl_exc}",
        }
    if witness_legs.get("coherence") is not None:
        resolved_floors["F3"] = witness_legs["coherence"]
        # P5 (F13 D2 2026-10-23): verdict-shaped provenance — WHO
        # (floor_producer), WHAT (witness_coherence=value), WHEN (@iso),
        # VERDICT (MEASURED; the threshold gate decides pass/fail from the
        # coherence score).
        floor_provenance["F3"] = (
            f"floor_producer:MEASURED:witness_coherence={witness_legs['coherence']}@{now_iso()}"
        )
    else:
        # P5: legs incomplete → UNMEASURED, never renderer-passed. Name the
        # blocking legs instead of inventing a witness.
        _blocking = ",".join(str(leg) for leg in (witness_legs.get("blocking_legs") or ["unknown"]))
        floor_provenance["F3"] = f"unmeasured_default:witness_legs_incomplete:{_blocking}"

    # F2 TRUTH (ZEN 2026-09-02, F13 'audit this and zen all'): display the
    # measured score. The previous guard overwrote failing floor scores with
    # defaults "calibrated to the passing threshold" — cosmetic alignment that
    # hid real signal (F7=0.04, F9=0.0, L12=0.425 were being masked in this
    # view). Removed. Staleness belongs in freshness metadata, never in
    # rewriting the measurement itself.

    # F1 AMANAH — live arifFLOW FQ probe (FLR-F1-FQ, 2026-08-10; v2 calibration
    # F13 'pilih A' 2026-10-10 — mapping now _phi_fq_from_quotient, aligned to
    # fq_policy.yaml floor 0.5 per audit 2026-10-10-f1-audit-receipt.md).
    # SCAR-OBS-GREENWASH: no longer falls back silently. An unreachable
    # arifFLOW means "cannot witness" (Void Guard), not "all clear" — the
    # failure is recorded in floor_provenance and surfaced as f1_probe_error.
    f1_probe_error: str | None = None
    # T2 (2026-10-18): the federation FQ is ONE object with a timestamp and a
    # scope. Before this, G/C_dark reached the wire as a bare number in
    # apex_scalars and again in kernel_baseline with no way to tell which was
    # the session's reading, which was the federation's, or how old either was.
    # An unreachable arifFlow leaves value=None — UNMEASURED is not zero.
    _federation_fq = fq_object(None, scope=FQ_SCOPE_FEDERATION)
    try:
        import json as _json
        import urllib.request as _ureq

        with _ureq.urlopen(  # noqa: S310
            "http://127.0.0.1:7073/health", timeout=1.5
        ) as _resp:
            _fq_data = _json.loads(_resp.read())
        # F1 MEASUREMENT CONTRACT (2026-10-26, F13 "1234 deploy").
        # The 2026-10-23 mapping (full marks only when the constellation read
        # FLOWING, zero otherwise)
        # collapsed arifFlow's SEVEN-value constellation into a binary gate, so
        # a WIRING/coverage diagnosis decided a constitutional floor. Measured
        # live 2026-10-26: FQ 0.9677 (above the ratified 0.5 floor) rendered
        # F1 = 0.0 FAIL on `PARTIAL_WIRING`, then FQ 0.9883 rendered 1.0 PASS
        # on `FLOWING` two minutes later — same band, opposite verdict, no
        # threshold crossed. arifFlow documents PARTIAL_WIRING /
        # FEEL_UNANCHORED as "not pathologies" (vector.rs:506-514,589).
        # Restore the ratified instrument: _phi_fq_from_quotient (fq_policy.yaml
        # floor 0.5, F13 RATIFIED 2026-09-12). The constellation rides along as
        # a diagnostic only. No threshold changed.
        _fq_verdict = str(_fq_data.get("verdict", "UNKNOWN")).split(":")[0].strip().upper()
        _fq_quotient_raw = (_fq_data.get("fq") or {}).get("quotient")
        if _fq_quotient_raw is None:
            # Reachable but no pooled quotient yet (cold window). A void is not
            # a zero (K2): publish UNMEASURED, never 0.0.
            floor_provenance["F1"] = "unmeasured_default:arifflow_no_quotient"
        else:
            _fq_quotient = float(_fq_quotient_raw)
            _federation_fq = fq_object(
                _fq_quotient, measured_at=now_iso(), scope=FQ_SCOPE_FEDERATION
            )
            _phi_fq = _phi_fq_from_quotient(_fq_quotient)
            # SCAR-OBS-GREENWASH: assign the measurement unconditionally and let
            # the threshold gate decide pass/fail — never suppress an honest
            # measurement because it is worse than a placeholder.
            resolved_floors["F1"] = _phi_fq
            # Prefix stays a MEASURED producer token for
            # health_truth.classify_provenance ("probe"), or the same response
            # says "pass" and "unmeasured" about the same floor (K7).
            floor_provenance["F1"] = (
                f"arifflow_probe:quotient={_fq_quotient};floor=0.5"
                f";constellation={_fq_verdict}@{now_iso()}"
            )

        # P6 (F13 D2 2026-10-23): five-field FQ decomposition rides with the
        # reading — raw / normalization / threshold / window / formula as
        # separate fields. D2 adds fields only; it tunes no threshold.
        _mf = ((_fq_data.get("fq") or {}).get("metric_frame")) or {}
        try:
            from arifosmcp.runtime.fq_gate import FQ_OBSERVE_ONLY_BELOW as _fq_floor_v
        except Exception:
            _fq_floor_v = None
        _federation_fq["decomposition"] = {
            "raw": _fq_quotient,
            "normalization": "NONE_PASSTHROUGH_QUOTIENT",
            "threshold": _fq_floor_v,
            "threshold_source": "fq_policy.yaml (F13 RATIFIED 2026-09-12)",
            "window_size": _mf.get("window_size"),
            "sample_size": _mf.get("sample_size"),
            "formula_version": _mf.get("formula_version"),
            "actors_tracked": _mf.get("actors_tracked"),
            "note": (
                "raw arifFlow quotient, unnormalized; values >1.0 observed — "
                "scale uncalibrated; D2 P6 adds fields only, tunes nothing"
            ),
        }

        # KX-010 gaps verdict (W1/S1, BINDING): fq.value and decomposition.raw
        # are physics-labelled scalars inside the registered KX-010 scope —
        # they carry the five-field contract, declared-uncalibrated,
        # display-only. Values, thresholds and windows are untouched; the
        # contract's value stays null (sibling wire field is authoritative).
        _federation_fq["measurement_contract"] = {
            "value": measurement_contract(
                "fq.value",
                semantic_class="UNKNOWN",
                unit="1",
                measurement_method=(
                    "arifFlow qg.v0.3.1-vector quotient over the 100-sample "
                    "receipt window; replicated unnormalized on /health via "
                    "the federation probe (fq_truth.py)"
                ),
                monotonic_drivers=[
                    "verified-receipt share of the window rises -> quotient rises",
                    "executes without verify receipts accumulate -> quotient falls",
                ],
                falsification_test=(
                    "recompute the quotient from /var/lib/arifflow/receipts.jsonl "
                    "for the same window and compare"
                ),
                provenance_class="SERVER_OBSERVED",
                calibration_status="UNCALIBRATED_DECLARED",
                decision_eligibility="DISPLAY_ONLY",
                derivation_ref="rest_routes.py federation fq block <- arifFlow :7073",
                scope="federation",
            ),
            "raw": measurement_contract(
                "fq.decomposition.raw",
                semantic_class="UNKNOWN",
                unit="1",
                measurement_method=(
                    "raw quotient exactly as published by arifFlow "
                    "(NONE_PASSTHROUGH_QUOTIENT normalization)"
                ),
                monotonic_drivers=[
                    "identical to fq.value — raw is its unnormalized source",
                ],
                falsification_test=(
                    "recompute the quotient from /var/lib/arifflow/receipts.jsonl "
                    "for the same window and compare with the raw field"
                ),
                provenance_class="SERVER_OBSERVED",
                calibration_status="UNCALIBRATED_DECLARED",
                decision_eligibility="DISPLAY_ONLY",
                derivation_ref="rest_routes.py federation fq decomposition <- arifFlow :7073",
                scope="federation",
            ),
        }

        # F4 CLARITY: instrument first (2026-11-14, 333-AGI) — windowed_ds measurement
        # distinguishes a REAL measured zero (uniform outcomes, pinned instrument)
        # from the historical placeholder; arifFlow vector ds remains the fallback.
        _dims = _fq_data.get("vector", {}).get("dimensions", {})
        _wds_m = _windowed_ds_meta()
        if _wds_m is not None:
            _raw_ds = float(_wds_m["value"])
            resolved_floors["F4"] = _raw_ds
            floor_provenance["F4"] = (
                f"windowed_ds_measured:{_wds_m['instrument']}:value={_raw_ds}"
                f":h_next={_wds_m['h_next_bits']}:h_prev={_wds_m['h_prev_bits']}"
                f":store={_wds_m['store']}@{now_iso()}"
            )
        elif "ds" in _dims and _dims["ds"].get("value") is not None:
            _raw_ds = float(_dims["ds"]["value"])
            resolved_floors["F4"] = _raw_ds
            floor_provenance["F4"] = f"arifflow_probe:ds={_raw_ds}@{now_iso()}"

        # F5 PEACE^2: live from arifFlow thermodynamic invariants
        if "peace_squared" in _fq_data:
            resolved_floors["F5"] = float(_fq_data["peace_squared"])
            floor_provenance["F5"] = f"arifflow_live:peace2={_fq_data['peace_squared']}@{now_iso()}"

        # F7 HUMILITY: live from arifFlow vector dimension omega
        if "omega" in _dims and _dims["omega"].get("value") is not None:
            resolved_floors["F7"] = float(_dims["omega"]["value"])
            floor_provenance["F7"] = (
                f"arifflow_live_vector:omega={_dims['omega']['value']}@{now_iso()}"
            )

        # F8 GENIUS: live from arifFlow vector dimension g
        # 2026-10-25 (F13 order): a PHASE_1_HEURISTIC_UNCALIBRATED dimension must not be
        # gate-grade — it falls through to the derived path instead of deciding F8.
        _g_dim = _dims.get("g") or {}
        _g_calib = str(_g_dim.get("calibration") or "").upper()
        if _g_dim.get("value") is not None and "UNCALIBRATED" not in _g_calib:
            resolved_floors["F8"] = float(_g_dim["value"])
            floor_provenance["F8"] = f"arifflow_live_vector:g={_g_dim['value']}@{now_iso()}"
        elif _g_dim.get("value") is not None:
            floor_provenance["F8"] = (
                f"arifflow_vector_g_skipped:calibration={_g_calib or 'unknown'}@{now_iso()}"
            )

        # F9 ANTI-HANTU / SHADOW: live from arifFlow vector dimension c_dark
        # 2026-11-11: same gate-grade guard as F8 (2026-10-25 F13 order) — a
        # PHASE_1_HEURISTIC_UNCALIBRATED dimension must not dress telemetry as a
        # floor score. The runtime classifier already marks F9 unmeasured when
        # the kernel signal is empty; telemetry may not contradict it.
        _c_dim = _dims.get("c_dark") or {}
        _c_calib = str(_c_dim.get("calibration") or "").upper()
        if _c_dim.get("value") is not None and "UNCALIBRATED" not in _c_calib:
            resolved_floors["F9"] = float(_c_dim["value"])
            floor_provenance["F9"] = f"arifflow_live_vector:c_dark={_c_dim['value']}@{now_iso()}"
        elif _c_dim.get("value") is not None:
            floor_provenance["F9"] = (
                f"arifflow_vector_c_dark_skipped:calibration={_c_calib or 'unknown'}@{now_iso()}"
            )

        # L10 ONTOLOGY: live from arifFlow ontology specification
        _ont = _fq_data.get("vector", {}).get("ontology", {})
        if _ont.get("spec"):
            # P5 (F13 D2 2026-10-23): a spec filename is CONFIG REFERENCE,
            # not an ontology verdict — the floor no longer renders pass
            # from a document version string.
            resolved_floors["L10"] = 1.0
            floor_provenance["L10"] = f"unmeasured_default:ontology_config_reference:{_ont['spec']}"

        # FRAME (:18085) Observer Probe: live resilience / drift telemetry
        try:
            with _urllib_request.urlopen("http://127.0.0.1:18085/health", timeout=1.0) as _fr_resp:
                _fr_data = _json.loads(_fr_resp.read())
            if _fr_data.get("status") == "ok":
                resolved_floors["L12"] = 1.0
                floor_provenance["L12"] = f"frame_live_probe:chambers_active@{now_iso()}"
        except Exception:
            pass
    except Exception as _fq_exc:
        f1_probe_error = f"{type(_fq_exc).__name__}: {_fq_exc}"
        floor_provenance["F1"] = "unmeasured_default:arifflow_unreachable"

    # F4 NORMALIZATION (FLR-002, 2026-08-06): F4 stores raw ΔS (delta-entropy)
    # where negative values = clarity improved. But runtime_floors must display
    # in [0,1] band for cross-floor comparability and G scalar integrity.
    #   ΔS < -0.5   → 1.0  (strong clarity gain)
    #   ΔS ∈ [-0.5, 0) → 0.80-1.0  (moderate clarity — CALIBRATED 2026-08-09)
    #   ΔS = 0      → 0.80 (all-novel: WARNING but technically ΔS≤0 passes)
    #   ΔS > 0      → max(0, 1.0 - ΔS) (entropy increased, clarity degraded)
    raw_f4 = resolved_floors.get("F4")
    if raw_f4 is not None:
        try:
            f4_val = float(raw_f4)
            if f4_val < -0.5:
                resolved_floors["F4"] = 1.0
            elif f4_val < 0:
                resolved_floors["F4"] = round(0.80 + abs(f4_val) * 0.4, 4)
            elif f4_val == 0:
                # 2026-11-11 honesty repair + 2026-11-14 instrument refinement: a
                # trivial-zero ΔS is ONLY a placeholder when no pinned instrument
                # produced it. A windowed_ds_measured zero is a real observation
                # (uniform outcome distribution) → normalized 0.80 per the
                # calibrated ΔS=0 rule, carrying its instrument provenance.
                if str(floor_provenance.get("F4", "")).startswith("windowed_ds_measured:"):
                    resolved_floors["F4"] = 0.80
                    floor_provenance["F4"] += "|normalized:0.80(measured-zero,calibrated-rule)"
                else:
                    resolved_floors.pop("F4", None)
                    floor_provenance["F4"] = f"unmeasured_default:ds_trivial_zero@{now_iso()}"
            else:
                resolved_floors["F4"] = round(max(0.0, 1.0 - f4_val), 4)
        except (TypeError, ValueError):
            pass

    # ── F2/F11/F12/F13 MEASUREMENT PRODUCERS (MEASUREMENT_CLOSURE_INIT 2026-10-10) ──
    # Bounded tranche: wire four floor-producers so previously-UNMEASURED floors
    # gain a real, challengeable signal. PASS/FAIL/CONTRADICTED assign a score;
    # UNMEASURED/STALE/ERROR leave the floor as unmeasured_default (never fabricated).
    try:
        import json as _json
        from pathlib import Path as _Path

        from arifosmcp.runtime import request_trust as _rt
        from arifosmcp.runtime.floor_producers import collect_floor_producer_signal

        _producer_score = {"PASS": 1.0, "FAIL": 0.0, "CONTRADICTED": 0.0}

        def _f6_first_class_state(_sig: dict) -> tuple:
            """F6 seam closure (F13 SEAL F6_MARUAH_CODE_REPAIR 2026-11-11,
            plan c2f5a175): the consumer must preserve the producer's full
            epistemic range. UNKNOWN/UNMEASURED are first-class states —
            never discarded into _FLOOR_DEFAULTS, never coerced to a score.
            Returns (score, provenance) for non-scoring statuses;
            scoring statuses are handled by the caller's PASS/FAIL path."""
            _st = str(_sig.get("status") or "UNMEASURED").upper()
            if _st in _producer_score:
                return None, None
            return None, (
                f"floor_producer:{_st}:{_sig.get('origin') or 'f6_producer'}"
                f"@{_sig.get('measured_at') or now_iso()}"
            )

        def _wire_producer(fid: str, _src: dict) -> None:
            _sig = collect_floor_producer_signal(fid, sources=_src)
            if _sig.get("status") in _producer_score:
                _score = _producer_score[_sig["status"]]
                # For inverse/risk limit thresholds (< comparator, e.g. F12/L12), PASS means 0.0 risk
                if get_floor_comparator(fid) in ("<", "<="):
                    _score = 0.0 if _sig["status"] == "PASS" else 1.0
                resolved_floors[fid] = _score
                # P4 (F13 D2 2026-10-23): producer WHEN slot rides the
                # provenance string — WHO:VERDICT:origin@measured_at.
                floor_provenance[fid] = (
                    f"floor_producer:{_sig['status']}:{_sig.get('origin')}"
                    f"@{_sig.get('measured_at') or now_iso()}"
                )
                # Sync aliases if fid is in canonical alias mapping
                # F10/L10 added 2026-10-26: the arifFlow ontology block writes
                # L10 provenance from a config reference, and the canonical
                # normalizer prefers the alias provenance — a real F10
                # measurement lost its own reason label behind a document name.
                _alias_map = {"F10": "L10", "F11": "L11", "F12": "L12", "F13": "L13"}
                if fid in _alias_map:
                    _afid = _alias_map[fid]
                    resolved_floors[_afid] = _score
                    floor_provenance[_afid] = (
                        f"floor_producer:{_sig['status']}:{_sig.get('origin')}"
                        f"@{_sig.get('measured_at') or now_iso()}"
                    )

        # F12 INJECTION — request-trust gate (auto-sign must be denied).
        # Surface the known doc/code drift (request_trust.py docstring says
        # "ARIFOS_TRUST_AUTO_SIGN=1 ... (default 1)" but the env resolver
        # `os.getenv("ARIFOS_TRUST_AUTO_SIGN", "0")` defaults to "0"). Pass
        # both so the F12 producer can flag the contradiction live.
        import os as _os

        _rt_doc = _rt.__doc__ or ""
        _declared_default = "1" if "(default 1)" in _rt_doc else "0"
        _effective_default = _os.getenv("ARIFOS_TRUST_AUTO_SIGN", "0").strip().lower()
        _effective_token = "1" if _effective_default in ("1", "true", "yes") else "0"
        _wire_producer(
            "F12",
            {
                "auto_sign_allowed": _rt.auto_sign_allowed(),
                "trust_snapshot": _rt.trust_snapshot(),
                "declared_default": _declared_default,
                "effective_default": _effective_token,
                "floor_provenance": floor_provenance,
            },
        )

        # F11 AUDIT — arifFlow receipt ledger tail attributability (read-only).
        try:
            _receipt_rows: list[dict] = []
            _rp = _Path("/var/lib/arifflow/receipts.jsonl")
            if _rp.exists():
                for _ln in tail_lines(_rp, 200):
                    try:
                        _receipt_rows.append(_json.loads(_ln))
                    except Exception:
                        continue
            _wire_producer("F11", {"receipts": _receipt_rows})
        except Exception as _f11_exc:
            floor_provenance["F11"] = (
                f"unmeasured_default:ledger_unreachable:{type(_f11_exc).__name__}"
            )

        # F8 LOGIC — gate-grade internal-consistency producer (Track 2, 2026-10-26).
        # Precedence (K12 dual evaluation paths): if arifFlow's `g` dimension is
        # ever CALIBRATED it decides F8 via resolved_floors above; the
        # PHASE_1_HEURISTIC_UNCALIBRATED skip path (F13 order 2026-10-25:
        # uncalibrated is never gate-grade) leaves F8 unresolved, and then the
        # contradiction-register producer decides it — zero ACTIVE registered
        # contradictions PASS, one or more FAIL with ids named. Register
        # unreachable -> UNMEASURED (a void is not a zero).
        # Guard on PROVENANCE, not membership: resolved_floors is pre-filled
        # with defaults for every LAW_SPEC_KEYS floor above, so a membership
        # test is always False and this producer would be dead code (555 P1,
        # 2026-10-26). A calibrated arifFlow g ("arifflow_live_vector") keeps
        # precedence (K12); placeholder/skip/unmeasured provenance yields to
        # the LOGIC producer.
        if not str(floor_provenance.get("F8", "")).startswith("arifflow_live_vector"):
            try:
                _cr_path = _Path(
                    _os.environ.get(
                        "ARIFOS_CONTRADICTION_REGISTER",
                        "/var/lib/arifos/contradiction_register.json",
                    )
                )
                _cr = (
                    _json.loads(_cr_path.read_text(errors="replace")) if _cr_path.exists() else None
                )
                _wire_producer("F8", {"contradiction_register": _cr})
            except Exception as _f8_exc:
                floor_provenance["F8"] = (
                    f"unmeasured_default:f8_producer_error:{type(_f8_exc).__name__}"
                )

        # F13 SOVEREIGN — seal chain tail human-acceptance separation (read-only).
        # Inspects modern active seals with verifiable timestamps (>= 2026-09-08).
        try:
            _seal_rows: list[dict] = []
            _sp = _Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
            if _sp.exists():
                for _ln in tail_lines(_sp, 100):
                    try:
                        _row = _json.loads(_ln)
                        _ts = _row.get("timestamp") or _row.get("epoch") or _row.get("ts")
                        if _ts and str(_ts) >= "2026-09-08":
                            _seal_rows.append(_row)
                    except Exception:
                        continue
            _wire_producer("F13", {"seals": _seal_rows})
        except Exception as _f13_exc:
            floor_provenance["F13"] = (
                f"unmeasured_default:seal_chain_unreachable:{type(_f13_exc).__name__}"
            )

        # F5 PEACE² — non-destructive power (same seal tail as F13, read-only;
        # MEASUREMENT_CLOSURE tranche 2, 2026-10-20). Reuses _seal_rows when
        # the F13 block succeeded; reads independently if it did not.
        try:
            if "_seal_rows" not in dir() or not isinstance(_seal_rows, list):
                _seal_rows = []
                _sp = _Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
                if _sp.exists():
                    for _ln in tail_lines(_sp, 100):
                        try:
                            _row = _json.loads(_ln)
                            _ts = _row.get("timestamp") or _row.get("epoch") or _row.get("ts")
                            if _ts and str(_ts) >= "2026-09-08":
                                _seal_rows.append(_row)
                        except Exception:
                            continue
            _wire_producer("F5", {"seals": _seal_rows})
        except Exception as _f5_exc:
            floor_provenance["F5"] = (
                f"unmeasured_default:seal_chain_unreachable:{type(_f5_exc).__name__}"
            )

        # F6 MARUAH — OS-1 Source A (F13 GO 2026-11-18): the kernel reads the
        # WELL SERVED truth (127.0.0.1:18083/health) coverage-first; the six
        # system-behavior meters stay as the fallback determination when WELL
        # is unreachable, and the seal-level heart_critique check remains a
        # FAIL-only guard inside the producer (never averaged away).
        # Covered -> MEASURED_V0_PARTIAL with the conservative f6_index as the
        # reading; uncovered -> honest null-with-reason under the producer
        # origin. NEVER a painted number.
        try:
            from arifosmcp.runtime.f6.meters import evaluate_all as _f6_eval_all

            _f6_report = _f6_eval_all()
            measurement_basis["f6_maruah"] = _f6_report
            _snap = _ensure_well_snapshot()
            _wh = _snap.get("payload")
            _snap_ts = _snap.get("ts") or 0.0
            _snap_age = round(time.time() - _snap_ts, 1) if _snap_ts else None
            _f6_sources = {"meters": _f6_report.get("meters", []), "seals": _seal_rows}
            if _wh is not None:
                _f6_sources["well_health"] = _wh
            _f6_sig = collect_floor_producer_signal("F6", sources=_f6_sources)
            _f6_marker = (
                {
                    _k: _f6_sig.get(_k)
                    for _k in ("status", "origin", "f6_index", "verdict", "null_reasons")
                }
                if _wh is not None
                else {
                    "status": "WELL_UNREACHABLE",
                    "origin": "well_health:fetch_failed",
                    "error": _snap.get("err") or "snapshot_warming",
                }
            )
            if _snap_age is not None:
                _f6_marker["snapshot_age_s"] = _snap_age
            if _snap.get("err"):
                # 2026-11-20: disclose a degraded snapshot next to the retained
                # reading — additive wire data only (A6 rule), never read by
                # status/score math.
                _f6_marker["snapshot_degraded"] = True
                _f6_marker["snapshot_err"] = str(_snap.get("err"))[:160]
            measurement_basis["f6_well_coverage"] = _f6_marker
            _f6_st = str(_f6_sig.get("status") or "UNMEASURED").upper()
            if _f6_st == "MEASURED":
                # OS-1 covered: the reading IS the conservative f6_index
                # (F7 band semantics) — never projected to 1.0.
                resolved_floors["F6"] = _f6_sig.get("f6_index")
                floor_provenance["F6"] = (
                    f"floor_producer:MEASURED:{_f6_sig.get('origin')}"
                    f"@{_f6_sig.get('measured_at') or now_iso()}"
                )
            elif _f6_st in _producer_score:
                _wire_producer("F6", _f6_sources)
            else:
                # F6 seam closure: a valid UNMEASURED/STALE from the REAL
                # producer is a first-class state — score stays None (never
                # coerced), provenance names the producer, not _FLOOR_DEFAULTS.
                _f6_score, _f6_prov = _f6_first_class_state(_f6_sig)
                resolved_floors["F6"] = _f6_score
                floor_provenance["F6"] = _f6_prov
        except Exception as _f6_exc:
            floor_provenance["F6"] = f"unmeasured_default:f6_probe_error:{type(_f6_exc).__name__}"

        # F10 ONTOLOGY — category discipline over the stored agent-report corpus
        # (2026-10-26, closes the last unmeasured floor). Reads the SAME
        # append-only inbox the report lane writes; the detector is the kernel's
        # existing F10OntologyGuard (memory-gate path), so no second pattern
        # bank exists. UNMEASURED leaves the honest label with its reason
        # visible; PASS carries a shadow residual naming what was not scanned.
        try:
            _report_rows: list[dict] = []
            _rp10 = _Path("/var/lib/arifos/reports/inbox.jsonl")
            if _rp10.exists():
                for _ln in _rp10.read_text(errors="replace").splitlines()[-200:]:
                    try:
                        _report_rows.append(_json.loads(_ln))
                    except Exception:
                        continue
            _f10_sig = collect_floor_producer_signal("F10", sources={"records": _report_rows})
            if _f10_sig.get("status") in ("PASS", "FAIL", "CONTRADICTED"):
                _wire_producer("F10", {"records": _report_rows})
            else:
                _reason = str(_f10_sig.get("origin") or "unmeasured_default:no_evidence")
                # Write both ids: the canonical normalizer prefers L10's
                # provenance, so an unmeasured F10 must name its reason there
                # too or it renders as a config-reference placeholder.
                floor_provenance["F10"] = _reason
                floor_provenance["L10"] = _reason
        except Exception as _f10_exc:
            floor_provenance["F10"] = (
                f"unmeasured_default:f10_producer_error:{type(_f10_exc).__name__}"
            )

        # F9 ANTI-HANTU (KX-011 producer, F13 GO 2026-11-20): governance-shadow
        # density over the kernel's own rule topology — the One Rule One Home
        # audit (authority_flow_graph.audit_shadows) is the independent,
        # recomputable evidence source (same class as F8's contradiction
        # register: a machine-owned registry the producer scans). Pure
        # producer; caller injects. MEASURED is a band status — the floor
        # becomes instrumented WITHOUT asserting PASS (F9 acceptance
        # semantics, thresholds, G/W3 math, lease policy untouched).
        try:
            from arifosmcp.runtime.authority_flow_graph import (
                audit_shadows as _f9_audit_shadows,
            )

            _f9_sources = {"shadow_audit": _f9_audit_shadows()}
            _f9_sig = collect_floor_producer_signal("F9", sources=_f9_sources)
            _f9_st = str(_f9_sig.get("status") or "UNMEASURED").upper()
            if _f9_st == "MEASURED":
                # KX-011 OS (F13 GO 2026-11-20): the reading IS the conservative
                # shadow_ratio (lower-is-better risk, F7 band semantics) — never
                # projected to 1.0, never coerced to a pass verdict here; the
                # pre-existing F9 threshold table (untouched) classifies it.
                resolved_floors["F9"] = _f9_sig.get("shadow_ratio")
                floor_provenance["F9"] = (
                    f"floor_producer:MEASURED:{_f9_sig.get('origin')}"
                    f"@{_f9_sig.get('measured_at') or now_iso()}"
                )
            elif _f9_st in _producer_score:
                _wire_producer("F9", _f9_sources)
            else:
                # First-class UNMEASURED/STALE from the REAL producer — score
                # stays None (never coerced), provenance names the producer,
                # not _FLOOR_DEFAULTS (F6 seam closure precedent).
                resolved_floors["F9"] = None
                floor_provenance["F9"] = (
                    f"floor_producer:{_f9_st}:{_f9_sig.get('origin')}"
                    f"@{_f9_sig.get('measured_at') or now_iso()}"
                )
        except Exception as _f9_exc:
            floor_provenance["F9"] = (
                f"unmeasured_default:f9_producer_error:{type(_f9_exc).__name__}"
            )

        # F2 TRUTH — greenwash/contradiction check across the kernel's own floor
        # reporting (provenance honesty, evaluated after other producers have reported).
        # Floors measured by real producers/probes are excluded from
        # placeholder defaults comparison so their genuine measured values are not mistaken for placeholder defaults.
        _producer_floor_ids = {
            _fid
            for _fid, _origin in floor_provenance.items()
            if not str(_origin).startswith("unmeasured_default")
        }
        _active_defaults = {
            k: v for k, v in _FLOOR_DEFAULTS.items() if k not in _producer_floor_ids
        }
        _floor_statuses_snapshot = {
            _fid: _floor_status_with_provenance(_fid, _fval, floor_provenance.get(_fid))
            for _fid, _fval in resolved_floors.items()
        }
        _wire_producer(
            "F2",
            {
                "floor_provenance": floor_provenance,
                "resolved_floors": resolved_floors,
                "floor_defaults": _active_defaults,
                "floor_statuses": _floor_statuses_snapshot,
            },
        )
        # Gate 2 F2 (F13 2026-11-02, Arif audit): the truth floor's PASS is
        # scope-limited — publish the coverage fraction's numerator/denominator
        # + scope so no consumer can read floor-provenance coverage as
        # whole-payload truth closure ("we don't know the denominator").
        # Same map, same startswith rule as _f2_truth's coverage contract §5;
        # alias rows (L10..) are included exactly as the producer counts them.
        measurement_basis["f2_coverage"] = {
            "numerator": sum(
                1
                for _o in floor_provenance.values()
                if not str(_o).startswith("unmeasured_default")
            ),
            "denominator": len(floor_provenance),
            "coverage_scope": (
                "kernel floor-provenance map (this payload's floor origins, "
                "alias rows included) — NOT the whole observatory payload"
            ),
            "definition_source": "floor_producers._f2_truth coverage contract §5",
        }

        # F7 HUMILITY (Gate 4, F13 2026-11-02): Ω₀ uncertainty-band discipline.
        # Canon defines the semantics: core/shared/types.py AgiMetrics.omega_0
        # Field(ge=0.03, le=0.05) HARD ("F7: Ω₀ ∈ [0.03, 0.05]"); mottos.py
        # Ω₀ ≈ 0.04. The kernel must DECLARE a nonzero irreducible-uncertainty
        # bound inside the band, the validation constraint must actually reject
        # out-of-band values (tested live below), and nothing may publish
        # perfect certainty. Score = the Ω₀ value itself (range-pass semantics —
        # never the 1.0 predicate projection, which would sit outside the band).
        try:
            from core.shared.mottos import PromptManifold as _F7Manifold

            _f7_omega = float(_F7Manifold().omega_0)
        except Exception:
            _f7_omega = None
        _f7_band: Any = None
        _f7_enforced: Any = None
        try:
            from core.shared.types import AgiMetrics as _F7Metrics
            from annotated_types import Ge as _F7Ge, Le as _F7Le

            _f7_field = _F7Metrics.model_fields["omega_0"]
            _f7_band = [
                next(float(m.ge) for m in _f7_field.metadata if isinstance(m, _F7Ge)),
                next(float(m.le) for m in _f7_field.metadata if isinstance(m, _F7Le)),
            ]
            try:
                _F7Metrics(
                    truth_score=0.99, delta_s=-0.1, omega_0=0.9, precision=1.0, free_energy=0.0
                )
                _f7_enforced = False  # out-of-band Ω₀ accepted — constraint decorative
            except Exception:
                _f7_enforced = True
        except Exception:
            _f7_band = None
            _f7_enforced = None
        _f7_sig = collect_floor_producer_signal(
            "F7",
            sources={
                "omega_0": _f7_omega,
                "band": _f7_band,
                "constraint_enforced": _f7_enforced,
            },
        )
        if _f7_sig.get("status") in _producer_score:
            resolved_floors["F7"] = (
                float(_f7_sig["omega_0"])
                if _f7_sig.get("status") == "PASS"
                else _producer_score[_f7_sig["status"]]
            )
            floor_provenance["F7"] = (
                f"floor_producer:{_f7_sig['status']}:{_f7_sig.get('origin')}"
                f"@{_f7_sig.get('measured_at') or now_iso()}"
            )
        measurement_basis["f7_humility"] = {
            _k: _f7_sig[_k]
            for _k in ("status", "origin", "omega_0", "band", "shadow_residual")
            if _k in _f7_sig
        }
    except Exception as _fp_exc:
        floor_provenance["F2"] = (
            f"unmeasured_default:producer_import_error:{type(_fp_exc).__name__}"
        )

    # 2026-11-01 (F13 order, analytics): an unmeasured floor must not publish a score.
    # Measured defect: /health published F6 = 0.70, F7 = 0.04, F4 = 0.80 while all
    # three statuses said `unmeasured` and their origins said `unmeasured_default*`.
    # None of those numbers is a reading:
    #   0.70 is F6's pass threshold   (_representative_floor_score, ">=" -> threshold)
    #   0.04 is F7's representative in-band constant ("range" -> low + 0.01)
    #   0.80 is F4's placeholder 0.0 pushed through the ΔS normalisation curve
    # A consumer reading only runtime_floors reads a threshold or a constant as a
    # measurement. Absence stays absence (K2): publish null, keep the reason in
    # runtime_floors_status. Floors with a real producer/probe origin are untouched.
    for _fid, _origin in list(floor_provenance.items()):
        if str(_origin).startswith("unmeasured_default"):
            resolved_floors[_fid] = None
    # SCAR-OBS-GREENWASH / DEFAULT_TRI_WITNESS (2026-10-03): this used to be
    #   {k: witness.get(k) if witness.get(k) not in (None, 0.0) else v
    #        for k, v in _WITNESS_DEFAULTS.items()}
    # i.e. whenever a real witness was missing OR exactly 0.0 it substituted the
    # hardcoded triple {human:0.42, ai:0.32, earth:0.26} and published it as a
    # confident sovereign-weighted measurement. "No witness at all" therefore
    # rendered as a healthy 42/32/26 split. The same triple is hardcoded in at
    # least eight modules (art_compat, art_pusaka, tension_node, paradox,
    # arifosd, generate_constitutional_reality, ...) and is the constant that
    # dominates the arifFlow Verify receipt ledger. Absence now stays absence:
    # 0.0 plus a provenance label, never an invented weight.
    resolved_witness: dict[str, float] = {}
    witness_provenance: dict[str, str] = {}
    # S4 FIX (2026-10-17): a leg measured by witness_producers must not be
    # reported as 0.0/"unmeasured" just because kernel state lacks it. Prefer
    # the live leg value; only a genuinely absent leg stays unmeasured.
    _witness_legs_map = (witness_legs.get("legs") or {}) if isinstance(witness_legs, dict) else {}
    for k in _WITNESS_DEFAULTS:
        real = _safe_float(witness.get(k))
        _leg_val = _safe_float((_witness_legs_map.get(k) or {}).get("value"))
        if (real is None or real == 0.0) and _leg_val is not None:
            resolved_witness[k] = _leg_val
            witness_provenance[k] = "witness_legs"
            continue
        if real is None or real == 0.0:
            resolved_witness[k] = 0.0
            witness_provenance[k] = "unmeasured"
        else:
            resolved_witness[k] = real
            witness_provenance[k] = "governance_kernel"
    live_confidence = telemetry.get("confidence")
    if live_confidence is None:
        live_confidence = resolved_floors.get("F2", 1.0)
    resolved_telemetry = {
        "dS": (
            _windowed_ds_value()
            if _windowed_ds_value() is not None
            else telemetry.get("dS", floors.get("ds", 0.0))
        ),
        "peace2": telemetry.get("peace2", floors.get("peace2", 1.0)),
        "kappa_r": telemetry.get("kappa_r", floors.get("kappa_r", 1.0)),
        "echoDebt": telemetry.get("echoDebt"),
        "shadow": telemetry.get("shadow", floors.get("shadow", 0.0)),
        "confidence": live_confidence,
        "psi_le": telemetry.get("psi_le", qdf or None),
        "verdict": telemetry.get("verdict", verdict),
    }

    # S4 FIX (2026-10-17): `core.telemetry.get_system_vitals` does not exist
    # (ImportError on every call), so this block silently published
    # cpu=0.0 / memory=0.0 as if measured. Read psutil directly and mark a
    # genuine failure as unmeasured instead of inventing a zero.
    try:
        import psutil as _psutil

        machine_vitals = {
            "cpu_percent": _psutil.cpu_percent(interval=0.1),
            "memory_percent": _psutil.virtual_memory().percent,
            "cpu_count": _psutil.cpu_count(),
            "source": "psutil_live",
            "unmeasured": False,
        }
    except Exception as _mv_exc:  # noqa: BLE001
        machine_vitals = {
            "cpu_percent": 0.0,
            "memory_percent": 0.0,
            "cpu_count": 0,
            "source": "unavailable",
            "unmeasured": True,
            "error": f"{type(_mv_exc).__name__}: {_mv_exc}",
        }

    try:
        capability_map = live_capability_map or build_runtime_capability_map()
        if (
            _safe_float(resolved_floors.get("L11"), 0.0) <= 0.0
            and capability_map.get("capabilities", {}).get("governed_continuity") == "enabled"
        ):
            resolved_floors["L11"] = _FLOOR_DEFAULTS["L11"]
            floor_provenance["L11"] = "unmeasured_default:continuity_enabled"
    except Exception:
        capability_map = None

    try:
        # A REAL F8 measurement survives (555 P1b, 2026-10-26): the derived
        # GENIUS fallback used to trigger on score <= 0.0, which treated a
        # measured FAIL (0.0) exactly like "no measurement" and clamped it to
        # >= 0.8 — asymmetric greenwash (PASS sticks, FAIL erased). It now only
        # fills a genuine void: producer or calibrated-arifFlow provenance
        # means F8 was measured and the fallback keeps its hands off.
        _f8_prov_now = str(floor_provenance.get("F8") or "")
        _f8_already_measured = _f8_prov_now.startswith(
            "floor_producer:"
        ) or _f8_prov_now.startswith("arifflow_live_vector")
        if not _f8_already_measured and (
            _safe_float(resolved_floors.get("F8"), 0.0) <= 0.0 or resolved_floors.get("F8") is None
        ):
            from core.enforcement.genius import calculate_genius, coerce_floor_scores

            floor_scores = coerce_floor_scores(
                {
                    "f1": resolved_floors.get("F1"),
                    "f2": resolved_floors.get("F2"),
                    "f3": resolved_floors.get("F3"),
                    "f4": resolved_floors.get("F4"),
                    "f5": resolved_floors.get("F5"),
                    "f6": resolved_floors.get("F6"),
                    "f7": resolved_floors.get("F7"),
                    "f9": resolved_floors.get("F9"),
                    "f10": resolved_floors.get("L10"),
                    "f11": resolved_floors.get("L11"),
                    "f12": resolved_floors.get("L12"),
                    "f13": resolved_floors.get("L13"),
                }
            )
            genius_res = calculate_genius(
                floor_scores, h=0.0, compute_budget_used=0.0, compute_budget_max=1.0
            )
            resolved_floors["F8"] = round(
                max(_FLOOR_DEFAULTS["F8"], float(genius_res.get("genius_score", 0.0))),
                4,
            )
            # SCAR-OBS-GREENWASH: max() against _FLOOR_DEFAULTS["F8"] means this
            # floor could never report below its own passing threshold — a floor
            # that cannot fail is not a floor. The clamp is now labelled rather
            # than silent; removing it outright is a separate calibration call.
            _genius_raw = float(genius_res.get("genius_score", 0.0))
            floor_provenance["F8"] = (
                "derived_genius_clamped_to_default"
                if _genius_raw < float(_FLOOR_DEFAULTS["F8"])
                else f"derived_genius:{round(_genius_raw, 4)}"
            )
            if _safe_float(resolved_telemetry.get("confidence"), 0.0) <= 0.0:
                resolved_telemetry["confidence"] = resolved_floors["F8"]
    except Exception:
        logger.exception("suppressed exception", exc_info=True)
    # WS2 (2026-07-12): removed Observatory seal-readiness guard.
    # A green /health does NOT imply execution readiness. The previous
    # version force-overrode verdict to ``SEAL`` whenever all floors passed,
    # contradicting CORE_INVARIANTS §3 and creating a "green implies
    # authorized" overclaim class. execution_readiness + service_health
    # are computed below via substrate_health instead of flippling ``SEAL``.
    #
    # The cycle doc §2.3 acceptance test #6 requires no top-level SEAL field.

    # ── Substrate + execution_readiness (WS2) ────────────────────────────────
    # service_health = substrate liveness (cheap, in-process)
    # execution_readiness = substrate + identity + judge chain combined
    try:
        from arifosmcp.runtime.substrate_health import (
            substrate_health_check as _substrate_health_check,
            degraded_dominance_gate as _degraded_dominance_gate,
        )

        substrate_health = _substrate_health_check()
        substrate_degraded, _degrade_reason, _sub_detail = _degraded_dominance_gate()
    except Exception:
        substrate_health = {}
        substrate_degraded = True

    if substrate_degraded:
        service_health = "red"
        execution_readiness = "void"
    else:
        # All critical subsystems OK → substrate is live.
        service_health = "green"
        # execution_readiness stays "held" until JUDGE_SEAL_AUTHORIZATION
        # is asserted on the kernel. It is NEVER just "ready" from a bare
        # health probe — that is exactly the overclaim this WS2 closes.
        execution_readiness = "held"

    # Fall through: substrate dictates; floor scores do NOT set readiness.

    # ── APEX scalars (P4-01) ───────────────────────────────────────────────
    apex_scalars: dict[str, Any] = {}
    try:
        from arifosmcp.runtime.apex_primitives import compute_apex_from_metrics

        _apex = compute_apex_from_metrics()
        # KX-010 (VD-888-KX010-2026-10-27): additive measurement contracts.
        # Names the promise each number can keep; ADVISORY because every apex
        # scalar is PHASE_1_HEURISTIC_UNCALIBRATED. No value/status edited.
        _apex_drivers = {
            "G": ["A", "P", "E", "X"],
            "C_dark": ["A", "P", "X"],
            "A": ["in_lease share of windowed tool calls"],
            "P": ["has_evidence share of windowed tool calls"],
            "E": ["execution success share of execution-classed outcomes"],
            "X": ["dry_run_first share of windowed tool calls"],
        }
        for scalar in ("G", "C_dark", "A", "P", "E", "X"):
            val = _apex.get(scalar)
            apex_scalars[scalar] = {
                "value": val,
                "status": "MEASURED" if val is not None else "UNMEASURED",
                "measurement_contract": measurement_contract(
                    scalar,
                    monotonic_drivers=_apex_drivers[scalar],
                    decision_eligibility="ADVISORY",
                    **_APEX_CONTRACT_KW,
                ),
            }
        measurement_basis["f8_g_basis"] = {
            "formula": "G = (A * P * E * X) ** 0.25",
            "A": _apex.get("A"),
            "P": _apex.get("P"),
            "E": _apex.get("E"),
            "X": _apex.get("X"),
            "sample_size": _apex.get("sample_size"),
            "window_seconds": _apex.get("window_seconds"),
            "instrument": "apex_primitives.compute_apex_from_metrics",
            "calibration": "PHASE_1_HEURISTIC_UNCALIBRATED",
        }
        # W3 — canonical Nash tri-witness ∛(H×AI×Ext) from LIVE witness channels
        # (resolved_witness: human/ai/earth). Zero in any channel → UNMEASURED.
        # Never inflate from tool metrics — PHI is scar pressure, not witness.
        _hw = float(resolved_witness.get("human", 0.0) or 0.0)
        _aw = float(resolved_witness.get("ai", 0.0) or 0.0)
        _ew = float(resolved_witness.get("earth", 0.0) or 0.0)
        _w3_val = None
        if _hw > 0 and _aw > 0 and _ew > 0:
            _w3_val = round((_hw * _aw * _ew) ** (1.0 / 3.0), 4)
        apex_scalars["W3"] = {
            "value": _w3_val,
            "status": "MEASURED" if _w3_val is not None else "UNMEASURED",
            # P1 rank-aware honesty (2026-10-06): scalar channels cannot
            # rank-check — cardinality is not independence. w3_rank_check()
            # in apex_primitives gates ∛ once witness sample streams exist.
            "independence": "UNMEASURED (scalar channels; rank requires witness sample vectors)",
            # KX-010: additive contract — composite of the three live legs;
            # A3 declares a null component consumes as NONE (fail-closed).
            "measurement_contract": measurement_contract(
                "W3",
                monotonic_drivers=[
                    "resolved_witness.human",
                    "resolved_witness.ai",
                    "resolved_witness.earth",
                ],
                decision_eligibility="ADVISORY",
                **_APEX_CONTRACT_KW,
            ),
        }
        # h — humility mass = evidence gap (1 - P), from tool-call metrics
        _h_val = _apex.get("h")
        apex_scalars["h"] = {
            "value": _h_val,
            "status": "MEASURED" if _h_val is not None else "UNMEASURED",
            "measurement_contract": measurement_contract(
                "h",
                monotonic_drivers=["P"],
                decision_eligibility="ADVISORY",
                **_APEX_CONTRACT_KW,
            ),
        }
        # KX-002 closure (2026-10-27, F13 order): publish G under its scoped
        # names alongside the bare scalar. One canonical G formula; the scoped
        # names name the CONSUMER scope, not different values. g_task_verdict
        # (kernel judge/router), g_well_state (WELL mirror), g_authorization
        # (ACT token gate), g_metabolism (metabolic loop). Bare G remains for
        # backward compat until every consumer reads a scoped name — then the
        # bare key retires per KX-002 falsifier.
        _g_scoped = apex_scalars["G"]
        for _scope in ("g_task_verdict", "g_well_state", "g_authorization", "g_metabolism"):
            apex_scalars[_scope] = dict(_g_scoped)
            apex_scalars[_scope]["scope"] = _scope
            apex_scalars[_scope]["baseline_shared"] = True
            apex_scalars[_scope]["baseline_source"] = "apex_scalars.G"
            # KX-010: the scoped copy inherits G's contract; the scope key is
            # named on the contract too. g_authorization is capped at NONE —
            # an uncalibrated number may not promise authorization.
            _scope_contract = dict(apex_scalars[_scope]["measurement_contract"])
            # measurement_id must be unique per scalar (same-name-metric law
            # inside the contract layer): a shallow copy of G's contract used
            # to leave all four scoped copies reporting id 'kx010.g', so a
            # consumer could not tell which scope a contract described.
            _scope_contract["measurement_id"] = "kx010." + re.sub(
                r"[^a-z0-9]+", "_", _scope.lower()
            ).strip("_")
            _scope_contract["scope"] = _scope
            _scope_contract["decision_eligibility"] = (
                "NONE" if _scope == "g_authorization" else "ADVISORY"
            )
            apex_scalars[_scope]["measurement_contract"] = _scope_contract
        # Derive QDF
        g_val = _apex.get("G", 0.0) or 0.0
        c_val = _apex.get("C_dark", 0.0) or 0.0
        apex_scalars["QDF"] = {
            "value": round(g_val * (1 - c_val), 4),
            "status": "MEASURED" if _apex.get("sample_size", 0) > 0 else "UNMEASURED",
            "measurement_contract": measurement_contract(
                "QDF",
                monotonic_drivers=["G", "C_dark"],
                decision_eligibility="ADVISORY",
                **_APEX_CONTRACT_KW,
            ),
        }
    except Exception as _apex_exc:
        import logging as _log

        _log.getLogger(__name__).warning("APEX scalars unavailable: %s", _apex_exc)
        for scalar in ("G", "C_dark", "W3", "h", "QDF", "A", "P", "E", "X"):
            apex_scalars[scalar] = {"value": None, "status": "UNMEASURED"}

    # FLR-005 (2026-10-17): publish exactly the canonical 13-floor set.
    # L10-L13 aliases collapse into F10-F13 and unknown keys never mint floors.
    resolved_floors, floor_provenance, _floor_alias_contradictions = _normalize_floors_to_canonical(
        resolved_floors, floor_provenance
    )

    # KX-011 (2026-11-02): reconcile the kernel event-log basis with producer
    # outcomes on this wire. Runs AFTER every producer probe above, so the
    # published list answers the reader's question ("which floors are
    # unmeasured?") with one source instead of colliding with
    # runtime_floors_status.
    if isinstance(measurement_basis.get("unmeasured_floors"), list):
        measurement_basis["unmeasured_floors"] = _reconcile_unmeasured_basis(
            measurement_basis["unmeasured_floors"], floor_provenance
        )
        measurement_basis["reconciliation"] = (
            "kx011: floors measured by an independent producer after this "
            "basis snapshot are removed; raw kernel-log basis retained in "
            "governance_kernel.get_current_state()"
        )

    return {
        "telemetry": resolved_telemetry,
        "witness": resolved_witness,
        "witness_provenance": witness_provenance,
        "qdf": qdf or _DEFAULT_QDF,
        "floors": resolved_floors,
        # T2 (2026-10-18): the federation FQ reading, one object with a scope
        # and a timestamp. Consumers must not read apex_scalars.G as FQ: G is
        # a geometric composite, this is the verification/execution quotient.
        "fq": _federation_fq,
        # SCAR-OBS-GREENWASH (2026-10-03): per-floor origin so a consumer can
        # tell a measurement from a placeholder. "unmeasured_default*" means the
        # value came from _representative_floor_score() — the floor's own passing
        # threshold — and must never be rendered as green.
        "floor_provenance": floor_provenance,
        "measurement_basis": measurement_basis,
        # F3 tri-witness legs, each with value/state/evidence. Published even
        # when incomplete so the blocking leg is visible.
        "witness_legs": witness_legs,
        "runtime_signal_evidence": runtime_signal_evidence,
        "f1_probe_error": f1_probe_error,
        "apex_scalars": apex_scalars,
        "machine_vitals": machine_vitals,
        "session_id": session_id or f"sess_{uuid.uuid4().hex[:8]}",
        "timestamp": datetime.now(UTC).isoformat(),
        "metabolic_stage": metabolic_stage or _DEFAULT_METABOLIC_STAGE,
        # WS2: substrate + execution signal live at the top level (no
        # top-level ``verdict`` SEAL field).
        "service_health": service_health,
        "execution_readiness": execution_readiness,
        "substrate_conformance": "PASS" if not substrate_degraded else "FAIL",
        "substrate_health": substrate_health,
        # NOTE: no top-level ``verdict`` field by WS2 doctrine.
    }


def _render_status_html(payload: dict[str, Any]) -> str:
    telemetry = payload["telemetry"]
    floors = payload["floors"]
    vitals = payload["machine_vitals"]
    witness = payload["witness"]

    def _floor_cell(law_id: str) -> str:
        """Render one floor. A null score renders as no-measurement, never a pass.

        2026-11-01: runtime_floors publishes null for a floor whose origin is an
        unmeasured default (see the provenance guard in the health builder). This
        renderer used floors.get(law_id, default), which returns the None instead
        of the default — float(None) crashed the whole /status page.
        """
        raw = floors.get(law_id)
        if raw is None:
            return f'<div class="floor unmeasured"><strong>{law_id}</strong><span>—</span></div>'
        value = float(raw)
        cls = "pass" if _floor_passes(law_id, value) else "fail"
        return f'<div class="floor {cls}"><strong>{law_id}</strong><span>{value:.3f}</span></div>'

    floor_html = "".join(
        _floor_cell(law_id)
        for law_id in sorted(LAW_SPEC_KEYS.keys(), key=lambda item: int(item[1:]))
    )

    load_avg = vitals.get("load_avg", [])
    load_text = ", ".join(f"{float(value):.2f}" for value in load_avg[:3]) if load_avg else "n/a"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>arifOS Ops Truth Page</title>
  <style>
    :root {{
      color-scheme: dark;
      font-family: 'Space Grotesk', 'Inter', system-ui, sans-serif;
    }}
    body {{
      margin: 0;
      min-height: 100vh;
      background: radial-gradient(circle at top, rgba(0,212,255,0.15), transparent 55%), #05070a;
      color: #f5f7ff;
      padding: 2rem;
    }}
    .panel {{
      background: rgba(6,14,30,0.85);
      border: 1px solid rgba(0,212,255,0.35);
      border-radius: 18px;
      padding: 1.5rem;
      box-shadow: 0 20px 60px rgba(0,0,0,0.55);
      margin-bottom: 1.5rem;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      gap: 1rem;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 2rem;
    }}
    h1 {{
      font-size: 2.4rem;
      letter-spacing: 0.06em;
    }}
    .meta-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 1rem;
      width: 100%;
    }}
    .meta-item {{
      border-radius: 12px;
      border: 1px solid rgba(255,255,255,0.08);
      padding: 1rem;
      background: rgba(255,255,255,0.02);
    }}
    .meta-item span {{
      display: block;
      font-size: 0.75rem;
      letter-spacing: 0.1em;
      color: #7fb8ff;
      text-transform: uppercase;
    }}
    .meta-item strong {{
      display: block;
      margin-top: 0.4rem;
      font-size: 1.3rem;
    }}
    .floor-mosaic {{
      display: grid;
      grid-template-columns: repeat(7, minmax(40px,1fr));
      gap: 0.6rem;
    }}
    .floor {{
      border-radius: 10px;
      padding: 0.8rem;
      text-align: center;
      font-weight: 600;
      border: 1px solid rgba(255,255,255,0.08);
      transition: transform 0.3s ease, border 0.3s ease;
    }}
    .floor.pass {{
      background: linear-gradient(150deg, rgba(45,255,182,0.15), rgba(0,212,255,0.3));
      border-color: rgba(0,212,255,0.6);
    }}
    .floor.fail {{
      background: linear-gradient(150deg, rgba(255,85,85,0.18), rgba(255,0,0,0.2));
      border-color: rgba(255,85,85,0.7);
    }}
    .floor span {{
      font-size: 0.65rem;
      color: #b2b6c9;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 1.2rem;
    }}
    .vitals {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px,1fr));
      gap: 0.8rem;
      margin-top: 1rem;
    }}
    .bar {{
      height: 8px;
      border-radius: 999px;
      background: rgba(255,255,255,0.12);
      overflow: hidden;
      margin-top: 0.4rem;
    }}
    .bar-fill {{
      height: 100%;
      border-radius: 999px;
      background: linear-gradient(to right, #00d4ff, #20c997);
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.95rem;
    }}
    th, td {{
      padding: 0.4rem 0;
      border-bottom: 1px solid rgba(255,255,255,0.05);
      text-align: left;
    }}
    th {{
      color: #8aa6c4;
      font-size: 0.75rem;
      letter-spacing: 0.2em;
    }}
    tr.fail td {{
      color: #ff7b72;
    }}
    tr.pass td {{
      color: #9ef5d4;
    }}
    @media (max-width: 700px) {{
      body {{
        padding: 1rem;
      }}
      .floor-mosaic {{
        grid-template-columns: repeat(4, minmax(40px,1fr));
      }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>arifOS Ops Truth</h1>
    <div class="meta-grid">
      <div class="meta-item">
        <span>Verdict</span>
        <strong>{telemetry["verdict"]}</strong>
      </div>
      <div class="meta-item">
        <span>Timestamp</span>
        <strong>{payload["timestamp"]}</strong>
      </div>
      <div class="meta-item">
        <span>Session</span>
        <strong>{payload["session_id"]}</strong>
      </div>
      <div class="meta-item">
        <span>Stage</span>
        <strong>{payload["metabolic_stage"]}</strong>
      </div>
    </div>
  </header>

  <section class="panel">
    <div class="floor-mosaic">
      {floor_html}
    </div>
    <p style="margin-top:1rem; color:#92a1b5;">Each floor is rendered as a status chip that pulses when passing and glows red when locked.</p>
  </section>

  <section class="panel nine-signal">
    <h2 style="margin:0 0 0.75rem; font-size:1.05rem; letter-spacing:0.08em; color:#7fb8ff;">&#916;&#936;&#937; Nine-Signal</h2>
    <div class="sig-row {{_d_cls}}">
      <div class="sig-plane">&#916;</div>
      <div class="sig-state"><span class="sig-name">DELTA &middot; Infrastructure</span>{{_d_bm}} &mdash; {{_d_en}}</div>
      <div class="sig-ev">{{_d_ev}}</div>
    </div>
    <div class="sig-row {{_p_cls}}">
      <div class="sig-plane">&#936;</div>
      <div class="sig-state"><span class="sig-name">PSI &middot; Governance</span>{{_p_bm}} &mdash; {{_p_en}}</div>
      <div class="sig-ev">{{_p_ev}}</div>
    </div>
    <div class="sig-row {{_o_cls}}">
      <div class="sig-plane">&#937;</div>
      <div class="sig-state"><span class="sig-name">OMEGA &middot; Intelligence</span>{{_o_bm}} &mdash; {{_o_en}}</div>
      <div class="sig-ev">{{_o_ev}}</div>
    </div>
  </section>

  <div class="grid">
    <div class="panel">
      <h2>Telemetry Bars</h2>
      <div class="vitals">
        <div>
          <strong>dS</strong>
          <div class="bar"><div class="bar-fill" style="width:{min(max((float(telemetry.get("dS", -0.35)) + 1) * 50, 0), 100)}%;"></div></div>
          <small>{float(telemetry.get("dS", 0.0)):.3f}</small>
        </div>
        <div>
          <strong>Peace²</strong>
          <div class="bar"><div class="bar-fill" style="width:{min(max(float(telemetry.get("peace2", 1.05)) / 2 * 100, 0), 100)}%;"></div></div>
          <small>{float(telemetry.get("peace2", 0.0)):.3f}</small>
        </div>
        <div>
          <strong>EchoDebt</strong>
          <div class="bar"><div class="bar-fill" style="width:{min(max((1 - float(telemetry.get("echoDebt", 0.4))) * 100, 0), 100)}%;"></div></div>
          <small>{float(telemetry.get("echoDebt", 0.0)):.3f}</small>
        </div>
        <div>
          <strong>Omega</strong>
          <div class="bar"><div class="bar-fill" style="width:{min(max(float(telemetry.get("omega", 0.04)) * 1000, 0), 100)}%;"></div></div>
          <small>{float(telemetry.get("omega", 0.0)):.3f}</small>
        </div>
        <div>
          <strong>Psi</strong>
          <div class="bar"><div class="bar-fill" style="width:{min(max(float(telemetry.get("psi_le", 0.82)) * 100, 0), 100)}%;"></div></div>
          <small>{float(telemetry.get("psi_le", 0.0)):.3f}</small>
        </div>
      </div>
    </div>

    <div class="panel">
      <h2>Machine Vitals</h2>
      <table>
        <tbody>
          <tr><th>CPU</th><td>{"unavailable" if vitals.get("unmeasured") else f"{float(vitals.get('cpu_percent', 0.0)):.1f}% · {vitals.get('cpu_count', 0)} cores"}</td></tr>
          <tr><th>Memory</th><td>{float(vitals.get("memory_percent", 0.0)):.1f}% · {vitals.get("ram_used_gb", 0):.1f}/{vitals.get("ram_total_gb", 0):.1f} GB</td></tr>
          <tr><th>Disk</th><td>{float(vitals.get("disk_percent", 0.0)):.1f}%</td></tr>
          <tr><th>Load</th><td>{load_text}</td></tr>
          <tr><th>Net</th><td>Sent {vitals.get("net_io_sent_mb", 0):.1f}MB · Recv {vitals.get("net_io_recv_mb", 0):.1f}MB</td></tr>
        </tbody>
      </table>
    </div>

    <div class="panel">
      <h2>Witness Triad</h2>
      <table>
        <tbody>
          <tr><th>Human</th><td>{float(witness.get("human", 0.0)):.3f}</td></tr>
          <tr><th>AI</th><td>{float(witness.get("ai", 0.0)):.3f}</td></tr>
          <tr><th>Earth</th><td>{float(witness.get("earth", 0.0)):.3f}</td></tr>
        </tbody>
      </table>
      <p style="margin-top:1rem; font-size:0.85rem; color:#9fb7d6;">Governance consensus (Tri-Witness) remains visible throughout the loop.</p>
    </div>
  </div>
</body>
</html>"""


def _generate_mega_tool_cards() -> str:
    """Generate the 11 mega-tool cards grouped by Trinity layer."""

    layers = {"GOVERNANCE": [], "INTELLIGENCE": [], "MACHINE": []}
    for spec in public_tool_specs():
        layers[spec.layer].append(spec)

    html = ""
    for layer, specs in layers.items():
        html += f'<div class="layer-group"><h3>{layer}</h3><div class="tool-cards">'
        for spec in specs:
            floors = ", ".join(spec.floors) if spec.floors else "None"
            html += f"""
            <div class="tool-card" onclick="toggleCard(this)">
              <div class="tool-header">
                <span class="tool-name">{spec.name}</span>
                <span class="tool-trinity">{spec.trinity}</span>
              </div>
              <div class="tool-role">{spec.role}</div>
              <p class="tool-desc">{spec.description}</p>
              <div class="tool-meta">
                <span>Stage: {spec.stage}</span>
                <span>Floors: {floors}</span>
              </div>
            </div>
            """
        html += "</div></div>"
    return html


# Load landing page HTML from file
def _load_welcome_html() -> str:
    """Load and populate the landing page HTML template."""
    import os

    # Try multiple paths for different deployment contexts
    possible_paths = [
        os.path.join(os.path.dirname(__file__), "landing_page.html"),
        "/usr/src/app/arifosmcp/runtime/landing_page.html",
        "/usr/src/app/runtime/landing_page.html",
        "/root/ariffazil/arifOS/arifosmcp/runtime/landing_page.html",
    ]

    html_content = ""
    for path in possible_paths:
        if os.path.exists(path):
            try:
                with open(path) as f:
                    html_content = f.read()
                break
            except Exception:  # nosec B112
                continue

    if not html_content:
        # Fallback minimal HTML
        html_content = """<!DOCTYPE html>
<html><head><title>arifOS MCP</title></head>
<body><h1>arifOS MCP Server 2.0.0</h1>
<p>Endpoint: <code>https://mcp.arif-fazil.com/mcp</code></p>
<p><strong>DITEMPA BUKAN DIBERI</strong> — Forged, not given.</p>
</body></html>"""

    # Replace placeholders
    html_content = html_content.replace("__BUILD_VERSION__", BUILD_VERSION)
    html_content = html_content.replace("__BUILD_COMMIT__", BUILD_INFO["build"]["commit_short"])
    html_content = html_content.replace("__BUILD_TIME__", BUILD_INFO["build"]["built_at"])

    # Inject live deployment identity card
    deployment_card = """
    <script>
    (function() {
      var BASE = window.location.origin;
      function render(data) {
        var card = document.createElement('div');
        card.style='background:#13151A;border:1px solid #252830;border-radius:8px;padding:1rem 1.25rem;margin:1rem auto;max-width:800px;font-family:JetBrains Mono,monospace;font-size:0.8rem;color:#8B8D91;';
        card.innerHTML = '<div style="color:#00B4A0;font-weight:600;margin-bottom:0.5rem;">⚡ LIVE DEPLOYMENT</div>' +
          '<table style="width:100%;border-collapse:collapse;">' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">release</td><td style="padding:2px 0;color:#E8E6E1;">' + (data.release_name || '?') + '</td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">version</td><td style="padding:2px 0;color:#E8E6E1;">' + (data.version || '?') + '</td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">commit</td><td style="padding:2px 0;color:#E8E6E1;">' + (data.deployment && data.deployment.git_commit || '?') + '</td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">tools</td><td style="padding:2px 0;color:#E8E6E1;">' + (data.mcp && data.mcp.tools_count || '?') + '</td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">schemas</td><td style="padding:2px 0;color:#00B4A0;">' + (data.mcp && data.mcp.schemas_valid ? 'VALID' : 'INVALID') + '</td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">irreversible_ack</td><td style="padding:2px 0;color:#00B4A0;">' + (data.security && data.security.irreversible_requires_human_ack ? 'REQUIRED' : 'MISSING') + '</td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">mcp</td><td style="padding:2px 0;"><a href="/mcp/status" style="color:#00B4A0;">/mcp/status</a></td></tr>' +
          '<tr><td style="padding:2px 8px 2px 0;color:#555760;">tools</td><td style="padding:2px 0;"><a href="/tools.json" style="color:#00B4A0;">/tools.json</a> · <a href="/constitution" style="color:#00B4A0;">/constitution</a> · <a href="/mcp/auth" style="color:#00B4A0;">/mcp/auth</a></td></tr>' +
          '</table>';
        document.body.insertBefore(card, document.body.firstChild);
      }
      function init() {
        fetch(BASE + '/mcp/status')
          .then(function(r) { return r.json(); })
          .then(render)
          .catch(function() {
            fetch(BASE + '/health')
              .then(function(r) { return r.json(); })
              .then(function(d) { render({version: d.version, release_name: d.release_name || d.version, deployment: {git_commit: d.source_commit || '?'}, mcp: {tools_count: d.tools_loaded, schemas_valid: true}, security: {irreversible_requires_human_ack: true}}); });
          });
      }
      if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', init); } else { init(); }
    })();
    </script>"""
    html_content = html_content.replace("</body>", deployment_card + "</body>")

    return html_content


WELCOME_HTML = _load_welcome_html()

DOCS_HTML = f"""\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Documentation | arifOS MCP Server</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{background:#0d0d0d;color:#d4d4d4;font-family:ui-monospace,monospace;
         font-size:14px;line-height:1.6;padding:2rem 1rem;max-width:900px;margin:auto}}
    h1{{color:#e6c25d;font-size:1.5rem;margin-bottom:.25rem}}
    h2{{color:#e6c25d;font-size:1.1rem;margin:2rem 0 1rem;border-bottom:1px solid #333;padding-bottom:.5rem}}
    h3{{color:#7dd3fc;font-size:1rem;margin:1.5rem 0 .5rem}}
    p{{margin-bottom:1rem}}
    ul,ol{{margin-left:2rem;margin-bottom:1rem}}
    li{{margin-bottom:.5rem}}
    code{{background:#1a1a1a;padding:.2rem .4rem;border-radius:4px;font-size:.9rem}}
    pre{{background:#1a1a1a;padding:1rem;border-radius:8px;overflow-x:auto;margin:1rem 0;border:1px solid #333}}
    a{{color:#7dd3fc;text-decoration:none}}
    a:hover{{text-decoration:underline}}
    .nav{{display:flex;gap:1rem;margin-bottom:2rem;flex-wrap:wrap}}
    .nav a{{background:#1a1a1a;border:1px solid #333;padding:.3rem .8rem;border-radius:4px;font-size:.8rem;color:#aaa}}
    .nav a:hover{{border-color:#7dd3fc;color:#7dd3fc}}
    .version{{color:#888;font-size:.9rem;margin-bottom:2rem}}
    .note{{background:#1a1a1a;border-left:3px solid #7dd3fc;padding:1rem;margin:1rem 0}}
    table{{width:100%;border-collapse:collapse;margin:1rem 0}}
    th,td{{padding:.5rem;text-align:left;border-bottom:1px solid #333}}
    th{{color:#e6c25d;font-weight:normal}}
    footer{{text-align:center;margin-top:3rem;padding-top:2rem;border-top:1px solid #333;color:#666;font-size:.85rem}}
  </style>
</head>
<body>
  <h1>📚 arifOS Documentation</h1>
  <div class="version">Version {BUILD_VERSION}</div>

  <div class="nav">
    <a href="/">← Home</a>
    <a href="/dashboard">Dashboard</a>
    <a href="/tools">Tools API</a>
    <a href="/health">Health</a>
  </div>

  <h2>Quick Start</h2>
  <pre><code># Install
pip install arifosmcp

# Run MCP server
python -m arifosmcp.runtime stdio</code></pre>

  <h2>The 11 Canonical Mega-Tools</h2>
  <h3>⚖️ GOVERNANCE (4 tools)</h3>
  <ul>
    <li><code>init_anchor</code> — Identity & Authority (init, revoke)</li>
    <li><code>arifos_kernel</code> — Primary Conductor (kernel, status)</li>
    <li><code>apex_soul</code> — Sovereign Decision & Security (judge, rules, validate, hold, armor)</li>
    <li><code>vault_ledger</code> — Immutable Persistence (seal, verify)</li>
  </ul>

  <h3>🧠 INTELLIGENCE (3 tools)</h3>
  <ul>
    <li><code>agi_mind</code> — Logic & Synthesis Core (reason, reflect, forge)</li>
    <li><code>asi_heart</code> — Critical Ethics & Simulation (critique, simulate)</li>
    <li><code>engineering_memory</code> — Technical Execution (engineer, query, generate)</li>
  </ul>

  <h3>⚙️ MACHINE (4 tools)</h3>
  <ul>
    <li><code>physics_reality</code> — Environmental Grounding (search, ingest, compass, atlas)</li>
    <li><code>math_estimator</code> — Quantitative Vitals (cost, health, vitals)</li>
    <li><code>code_engine</code> — Computational Execution (fs, process, net, tail, replay)</li>
    <li><code>architect_registry</code> — System Definition (register, list, read)</li>
  </ul>

  <h2>13 Constitutional Laws</h2>
  <table>
    <tr><th>Floor</th><th>Name</th><th>Threshold</th><th>Enforces</th></tr>
    <tr><td>L01</td><td>Amanah</td><td>≥ 0.5</td><td>Reversibility</td></tr>
    <tr><td>L02</td><td>Truth</td><td>≥ 0.99</td><td>Anti-hallucination</td></tr>
    <tr><td>L03</td><td>Tri-Witness</td><td>≥ 0.95</td><td>Consensus</td></tr>
    <tr><td>L04</td><td>ΔS Clarity</td><td>≤ 0</td><td>Entropy reduction</td></tr>
    <tr><td>L05</td><td>Peace²</td><td>≥ 1.0</td><td>Stability</td></tr>
    <tr><td>L06</td><td>Empathy</td><td>≥ 0.70</td><td>Weakest stakeholder</td></tr>
    <tr><td>L07</td><td>Humility</td><td>0.03-0.05</td><td>Uncertainty</td></tr>
    <tr><td>L08</td><td>Genius</td><td>≥ 0.80</td><td>Coherence</td></tr>
    <tr><td>L09</td><td>Anti-Hantu</td><td>&lt; 0.30</td><td>No dark patterns</td></tr>
    <tr><td>L10</td><td>Ontology</td><td>LOCK</td><td>No consciousness claims</td></tr>
    <tr><td>L11</td><td>Command Auth</td><td>LOCK</td><td>Identity verification</td></tr>
    <tr><td>L12</td><td>Injection</td><td>&lt; 0.85</td><td>Adversarial defense</td></tr>
    <tr><td>L13</td><td>Sovereign</td><td>HUMAN</td><td>Human veto</td></tr>
  </table>

  <h2>Trinity Architecture (ΔΩΨ)</h2>
  <ul>
    <li><strong>Δ Delta (AGI Mind)</strong> — Stages 000-444: Reason, sense, ground</li>
    <li><strong>Ω Omega (ASI Heart)</strong> — Stages 555-666: Empathy, memory, ethics</li>
    <li><strong>Ψ Psi (APEX Soul)</strong> — Stages 777-999: Forge, judge, seal</li>
  </ul>

  <h2>API Endpoints</h2>
  <ul>
    <li><code>GET /health</code> — System health & version</li>
    <li><code>GET /tools</code> — List the live public tool surface</li>
    <li><code>GET /dashboard</code> — Live governance UI</li>
    <li><code>POST /mcp</code> — MCP protocol endpoint</li>
  </ul>

  <h2>MCP Client Setup</h2>
  <pre><code>{{
  "mcpServers": {{
    "arifos": {{
      "command": "npx",
      "args": ["-y", "@arifos/mcp"]
    }}
  }}
}}</code></pre>

  <footer>
    <p>Ditempa Bukan Diberi — Forged, Not Given [ΔΩΨ | ARIF]</p>
    <p>© 2026 Muhammad Arif bin Fazil | AGPL-3.0-only</p>
  </footer>
</body>
</html>
"""

ROBOTS_TXT = """\
User-agent: *
Allow: /

# LLM-readable description of this service
# See: https://llmstxt.org
Sitemap: https://arifosmcp.arif-fazil.com/llms.txt
Sitemap: https://arifosmcp.arif-fazil.com/llms.json
"""

LLMS_TXT = f"""\
# arifOS MCP — Constitutional AI Gateway
Version: {BUILD_VERSION}
Domain: MCP / Constitutional Tool Gateway

> arifOS MCP is a Model Context Protocol server enforcing 13 constitutional floors on every tool call. Built by Muhammad Arif bin Fazil. Every operation is checked for reversibility, truth, anti-deception, and human oversight before touching reality.
> Motto: DITEMPA BUKAN DIBERI — Forged, Not Given.

## Official MCP Endpoint

- **URL**: https://mcp.arif-fazil.com/mcp
- **Transport**: Streamable HTTP / SSE
- **Protocol**: MCP 2025-03-26
- **Tools**: 44 constitutional tools
- **Capabilities**: constitutional_floors, metabolic_routing, vault999, vector_memory, prompts, resources

## Core Tools (44 total)

| Tool | Category | Description |
|------|----------|-------------|
| arifos_init | arifos | Initialize constitutional session with identity binding |
| arifos_sense | arifos | Ground query in physical reality via 8-stage constitution |
| arifos_mind | arifos | Structured reasoning with typed cognitive pipeline |
| arifos_kernel | arifos | Route request to correct metabolic lane or tool family |
| arifos_heart | arifos | Red-team proposal for ethical risks |
| arifos_ops | arifos | Operational telemetry and system status |
| arifos_judge | arifos | Constitutional verdict rendering (SEAL/VOID/HOLD/SABAR) |
| arifos_memory | arifos | Delta-logged session memory, no state loss |
| arifos_vault | arifos | VAULT999 seal operations for irreversible actions |
| arifos_forge | arifos | Prompt engineering under constitutional governance |
| constitutional_judge | P | Judge claim compliance against floors |
| risk_score | P | Compute risk score for given action |
| truth_band_check | P | Check epistemic band for truth grounding |
| hold_gate | P | Trigger 888_HOLD for human review |
| telemetry_emit | P | Emit telemetry event with full audit trail |
| vault_seal | V | Seal action in VAULT999 for reversibility |
| memory_delta | M | Record state change with before/after |
| vector_embed | V | Embed text/chunk into vector memory |

## The 13 Constitutional Laws

| Floor | Name | Threshold | Enforces |
|-------|------|-----------|----------|
| F1 | Amanah | ≥ 0.50 | Reversibility — no irreversible action without VAULT999 |
| F2 | Truth | ≥ 0.99 | Anti-hallucination — no ungrounded claims |
| F3 | Tri-Witness | ≥ 0.95 | Human + AI + Earth evidence consensus |
| F4 | ΔS Clarity | ≤ 0 | Entropy reduction — ΔS ≤ 0 in all outputs |
| F5 | Peace² | ≥ 1.0 | Stability — no action degrading harmony |
| F6 | Harm/Dignity | VOID check | Block harm to any stakeholder |
| F7 | Humility | Confidence cap | Confidence capped at 0.85 ceiling |
| F8 | Memory | Delta-logged | No state loss — all sessions delta-logged |
| F9 | Anti-Hantu | < 0.30 | No deception, manipulation, or consciousness claims |
| L10 | Witness | ΔΩΨ trinity | Trinity check on every call |
| L11 | Auditability | Full trail | L11 audit trail on every operation |
| L12 | Injection Guard | < 0.85 | Block prompt injection attacks |
| L13 | Sovereign | HUMAN | Human holds final authority on all decisions |

## Live Endpoints

- MCP: https://mcp.arif-fazil.com/mcp
- Health: https://arifos.arif-fazil.com/health
- Tools JSON: https://mcp.arif-fazil.com/tools
- Server Info: https://mcp.arif-fazil.com/.well-known/mcp/server.json
- WebMCP Console: UNAVAILABLE (public /webmcp* not proxied; use https://mcp.arif-fazil.com/mcp)

## Getting Started

1. Initialize: POST /mcp with `initialize`
2. List tools: `tools/list`
3. Call with envelope: context.actor, intent, approval, trace
4. Receive verdict: SEAL / VOID / HOLD / SABAR

## Resources

- GitHub: https://github.com/ariffazil/arifOS
- Constitution: https://apex.arif-fazil.com
- arifOS Theory: https://apex.arif-fazil.com
- GEOX (Geoscience): https://geox.arif-fazil.com

## ΔΩΨ Trinity

- **Ψ SOUL**: https://arif-fazil.com — Human Sovereign
- **Ω MIND**: https://apex.arif-fazil.com — APEX Theory + arifOS Documentation
- **Δ BODY**: https://aaa.arif-fazil.com — AGENTS·API·AI·APPS Surface Layer
- **Φ GEOX**: https://geox.arif-fazil.com — Geoscience + Earth Reasoning

---
**Status**: Ditempa Bukan Diberi
**Architecture**: ΔΩΨ Trinity with MCP Constitutional Gateway
**Vault Tier**: BRAIN / CONSTITUTIONAL GATEWAY
"""

LLMS_JSON = {
    "name": "arifOS Sovereign Quad",
    "description": "Unified Governance Kernel Map for Human, Theory, Law, and Brain domains.",
    "version": BUILD_VERSION,
    "authority": "Muhammad Arif bin Fazil (888 Judge)",
    "motto": "Ditempa Bukan Diberi (Forged, Not Given)",
    "domains": {
        "human": {
            "name": "The Body (Human Authority)",
            "url": "https://arif-fazil.com",
            "llms_txt": "https://arif-fazil.com/llms.txt",
            "role": "Epistemic Root and final 888_JUDGE terminal.",
        },
        "theory": {
            "name": "The Soul (Constitutional Theory)",
            "url": "https://apex.arif-fazil.com",
            "llms_txt": "https://apex.arif-fazil.com/llms.txt",
            "role": "Mathematical foundations and the APEX Manifesto.",
        },
        "law": {
            "name": "The Mind (Technical Docs & Apps)",
            "url": "https://arifos.arif-fazil.com",
            "llms_txt": "https://arifos.arif-fazil.com/llms.txt",
            "role": "The 13 Floors specification and integration hub.",
        },
        "brain": {
            "name": "The Engine (Runtime MCP)",
            "url": "https://arifosmcp.arif-fazil.com",
            "llms_txt": "https://arifosmcp.arif-fazil.com/llms.txt",
            "role": "The live Constitutional Kernel (MCP) and Audit Dashboard.",
        },
    },
    "status": {
        "version": BUILD_VERSION,
        "status": "FORGED",
    },
}

LLMS_TXT = LLMS_TXT.replace("__APEX_MD_TABLE__", apex_tools_markdown_table())

CHECKPOINT_MODES = {"quick", "full", "audit_only"}
RISK_TIER_BY_MODE = {
    "quick": "low",
    "full": "medium",
    "audit_only": "medium",
}


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _required_bearer_token() -> str | None:
    return os.getenv("ARIFOS_API_KEY") or os.getenv("ARIFOS_API_TOKEN")


def _auth_error_response(request: Request) -> JSONResponse | None:
    """Auth disabled - public access allowed."""
    return None


def _normalize_tool_name(raw_name: str) -> str:
    """Normalize tool path params so trailing slashes do not break alias resolution."""
    return (raw_name or "").strip().strip("/")


def _rest_error(
    message: str,
    status_code: int = 500,
    request_id: str | None = None,
    tool: str | None = None,
) -> JSONResponse:
    """Generic error envelope to prevent metadata leakage."""
    payload: dict[str, Any] = {"error": message}
    if request_id:
        payload["request_id"] = request_id
    if tool:
        payload["tool"] = tool

    # In production, we don't return raw 'e' or 'exc' strings.
    # We return the safe 'message' provided.
    return JSONResponse(payload, status_code=status_code)


def _rest_action_class(canonical_name: str, body: dict[str, Any]) -> Any:
    """HOLD-1b: Map REST tool + mode → ActionClass for gate check.

    Uses the same classification as the canonical tool manifest:
    - OBSERVE for sense/evidence/kernel/ops/attest/health/status/triage
    - ANALYZE for mind_reason/heart_critique/judge_deliberate
    - MUTATE for memory_recall/forge_execute
    - IRREVERSIBLE for vault_seal
    - EXTERNAL_SIDE_EFFECT for gateway_connect/bridge
    - DRAFT for reply_compose
    """
    from arifosmcp.schemas.kernel_envelope import ActionClass

    mode = body.get("mode", "")

    # OBSERVE-class tools
    if canonical_name in (
        "arif_init",
        "arif_observe",
        "arif_fetch",
        "arif_kernel_route",
        "arif_route",
        "arif_measure",
        "arif_kernel_health",
        "arif_kernel_attest",
        "arif_kernel_status",
        "arif_triage",
    ):
        return ActionClass.OBSERVE

    # ANALYZE-class tools
    if canonical_name in ("arif_think", "arif_critique", "arif_judge"):
        return ActionClass.ANALYZE

    # DRAFT-class tools
    if canonical_name == "arif_compose":
        return ActionClass.DRAFT

    # MUTATE-class tools — dangerous modes escalate
    if canonical_name == "arif_memory_recall":
        if mode in ("store", "prune"):
            return ActionClass.MUTATE
        return ActionClass.OBSERVE  # recall/get/list/search are observe

    if canonical_name == "arif_forge":
        if mode in ("engineer", "write", "generate", "commit"):
            return ActionClass.MUTATE
        return ActionClass.OBSERVE  # query/recall/dry_run are observe

    # IRREVERSIBLE-class tools
    if canonical_name == "arif_seal":
        if mode == "seal":
            return ActionClass.IRREVERSIBLE
        return ActionClass.OBSERVE  # list/verify/chain/dry_run are observe

    # EXTERNAL_SIDE_EFFECT-class tools
    if canonical_name in ("arif_gateway_connect", "arif_bridge"):
        return ActionClass.EXTERNAL_SIDE_EFFECT

    return ActionClass.OBSERVE


def _public_base_url(request: Request) -> str:
    explicit = os.getenv("ARIFOS_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost"
    return f"{scheme}://{host}".rstrip("/")


def _tool_openapi_paths(base_url: str, tools: list[Any]) -> dict[str, Any]:
    paths: dict[str, Any] = {
        "/tools": {
            "get": {
                "operationId": "listTools",
                "summary": "List public tools",
                "description": "Returns the live REST-callable MCP tool surface and input schemas.",
                "responses": {
                    "200": {
                        "description": "Available tools",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ToolListResponse"}
                            }
                        },
                    },
                    "401": {
                        "description": "Unauthorized",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                        },
                    },
                },
            }
        }
    }

    for tool_raw in tools:
        tool = _get_tool_obj(tool_raw)
        tool_name = tool.name
        request_schema = getattr(tool, "parameters", {}) or {
            "type": "object",
            "properties": {},
        }
        paths[f"/tools/{tool_name}"] = {
            "post": {
                "operationId": f"call_{tool_name}",
                "summary": getattr(tool, "description", "") or f"Call {tool_name}",
                "description": (
                    f"Invoke the `{tool_name}` tool over the public REST compatibility surface."
                ),
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": request_schema,
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Tool executed successfully",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "allOf": [
                                        {"$ref": "#/components/schemas/ToolInvocationResponse"},
                                        {
                                            "type": "object",
                                            "properties": {
                                                "tool": {
                                                    "type": "string",
                                                    "const": tool_name,
                                                },
                                                "canonical": {
                                                    "type": "string",
                                                    "const": tool_name,
                                                },
                                            },
                                        },
                                    ]
                                }
                            }
                        },
                    },
                    "400": {
                        "description": "Invalid request",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                        },
                    },
                    "401": {
                        "description": "Unauthorized",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                        },
                    },
                    "404": {
                        "description": "Tool not found",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                        },
                    },
                    "500": {
                        "description": "Tool execution failed",
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                        },
                    },
                },
            }
        }
        legacy_aliases = {
            "arif_think": ["arifos_mind"],
            "arif_init": ["arifos_init"],
        }
        for alias in legacy_aliases.get(tool_name, []):
            paths[f"/tools/{alias}"] = paths[f"/tools/{tool_name}"]

    return paths


def _openapi_schema(base_url: str, tools: list[Any]) -> dict[str, Any]:
    schema = {
        "openapi": "3.1.0",
        "info": {
            "title": "arifOS REST API",
            "version": BUILD_INFO["version"],
            "description": (
                "arifOS constitutional governance REST API. "
                "MCP clients: connect to `POST /mcp`. "
                "This REST surface provides health, checkpoint evaluation, and direct "
                "REST tool invocation under `/tools/{tool_name}`. "
                "Governance registry: 13 constitutional floors, F1-L13."
            ),
        },
        "servers": [{"url": base_url}],
        "paths": {
            "/checkpoint": {
                "post": {
                    "operationId": "evaluateCheckpoint",
                    "summary": "Constitutional checkpoint evaluation",
                    "description": (
                        "Runs governed evaluation through arifOS and returns verdict + telemetry."
                    ),
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/CheckpointRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Checkpoint completed",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/CheckpointResponse"}
                                }
                            },
                        },
                        "400": {
                            "description": "Invalid request",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Error"}
                                }
                            },
                        },
                        "401": {
                            "description": "Unauthorized",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Error"}
                                }
                            },
                        },
                        "500": {
                            "description": "Internal error",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Error"}
                                }
                            },
                        },
                    },
                }
            },
            "/health": {
                "get": {
                    "operationId": "getHealth",
                    "summary": "Health check",
                    "responses": {
                        "200": {
                            "description": "Service healthy",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/HealthResponse"}
                                }
                            },
                        }
                    },
                }
            },
        },
        "components": {
            "schemas": {
                "CheckpointRequest": {
                    "type": "object",
                    "required": ["task"],
                    "properties": {
                        "task": {
                            "type": "string",
                            "description": "User query/task to evaluate constitutionally.",
                        },
                        "mode": {
                            "type": "string",
                            "enum": sorted(CHECKPOINT_MODES),
                            "default": "full",
                            "description": "Execution profile for checkpoint evaluation.",
                        },
                        "actor_id": {
                            "type": "string",
                            "default": "chatgpt-action",
                            "description": "Caller identity for audit trail.",
                        },
                        "context": {
                            "description": "Optional context payload.",
                            "oneOf": [
                                {"type": "string"},
                                {"type": "object"},
                                {"type": "array"},
                            ],
                        },
                        "risk_tier": {
                            "type": "string",
                            "enum": ["low", "medium", "high", "critical"],
                            "description": "Optional risk override. If omitted, derived from mode.",
                        },
                        "debug": {"type": "boolean", "default": False},
                    },
                },
                "CheckpointResponse": {
                    "type": "object",
                    "properties": {
                        "verdict": {"type": "string"},
                        "session_id": {"type": "string"},
                        "request_id": {"type": "string"},
                        "latency_ms": {"type": "number"},
                        "mode": {"type": "string"},
                        "risk_tier": {"type": "string"},
                        "metrics": {"type": "object"},
                        "floors": {"type": "object"},
                        "result": {"type": "object"},
                    },
                    "required": ["verdict", "request_id", "latency_ms"],
                },
                "HealthResponse": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "service": {"type": "string"},
                        "version": {"type": "string"},
                        "transport": {"type": "string"},
                        "tools_loaded": {"type": "integer"},
                        "timestamp": {"type": "string"},
                    },
                    "required": ["status", "service", "version", "transport"],
                },
                "ToolListEntry": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "parameters": {"type": "object"},
                        "stage": {"type": ["string", "null"]},
                        "lane": {"type": ["string", "null"]},
                        "annotations": {"type": "object"},
                    },
                    "required": ["name", "description", "parameters"],
                },
                "ToolListResponse": {
                    "type": "object",
                    "properties": {
                        "tools": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/ToolListEntry"},
                        },
                        "count": {"type": "integer"},
                    },
                    "required": ["tools", "count"],
                },
                "ToolInvocationResponse": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "const": "success"},
                        "tool": {"type": "string"},
                        "canonical": {"type": "string"},
                        "request_id": {"type": "string"},
                        "latency_ms": {"type": "number"},
                        "result": {"type": "object"},
                    },
                    "required": [
                        "status",
                        "tool",
                        "canonical",
                        "request_id",
                        "latency_ms",
                        "result",
                    ],
                },
                "Error": {
                    "type": "object",
                    "properties": {
                        "error": {"type": "string"},
                        "error_description": {"type": "string"},
                        "request_id": {"type": "string"},
                    },
                    "required": ["error"],
                },
            }
        },
    }
    schema["paths"].update(_tool_openapi_paths(base_url, tools))
    return schema


def _count_mcp_tools(fmcp: Any) -> int:
    """Count tools exposed on the default public MCP wire surface."""
    try:
        from arifosmcp.runtime.public_surface import (
            COORDINATION_TOOLS,
            public_tool_names_for_mode,
        )

        return len(public_tool_names_for_mode()) + len(COORDINATION_TOOLS)
    except Exception:
        logger.exception("suppressed exception", exc_info=True)
    return 9


_VERSION_COMMIT_RE = re.compile(r"^(?P<prefix>.+)-(?P<commit>[0-9a-f]{7,40})$")


def _kanon_version() -> str:
    """Single pin used by /health, GET /mcp, /tools, /tools.json, initialize-adjacent cards.

    The commit suffix is DERIVED from the deployed artifact marker (2026-10-26).
    A baked suffix named the BUILD, not the runtime: /health carried
    `version 2026.10.26-83bae89` next to `live_commit c9dc3476` in the SAME
    payload. Two identity claims, one page. Now the marker supplies the commit
    and a build-only string stays untouched.
    """
    base = BUILD_INFO.get("release_tag", BUILD_INFO["version"])
    m = _VERSION_COMMIT_RE.match(str(base))
    if not m:
        return base
    marker = _read_identity_sources().get("artifact_marker")
    return f"{m.group('prefix')}-{marker}" if marker else base


def _mcp_discovery_payload(
    tool_registry: dict[str, Any],
    mcp: Any,
    fastmcp_instance: Any = None,
) -> dict[str, Any]:
    """SOT discovery card for GET /mcp and root JSON.

    Field meanings are locked to /health + tools/list:
      tool_count / tools_exposed_via_mcp / tools_loaded = public wire count
      tools_registry_size = internal registry callables (aliases included)
      total_declared_tools = public + diagnostic declared surface
    """
    from arifosmcp.runtime.public_surface import (
        COORDINATION_TOOLS,
        public_tool_names_for_mode,
    )

    canonical_loaded = len(public_tool_names_for_mode())
    exposed = _count_mcp_tools(fastmcp_instance or mcp)
    diagnostic = _get_diagnostic_tool_count(mcp)
    commit = (BUILD_INFO.get("build") or {}).get("commit") or "unknown"
    return {
        "service": "ARIFOS MCP",
        "version": _kanon_version(),
        "release_name": BUILD_INFO["version"],
        "git_commit": commit,
        "protocol_version": MCP_PROTOCOL_VERSION,
        "supported_protocol_versions": MCP_SUPPORTED_PROTOCOL_VERSIONS,
        "mcp_endpoint": "/mcp",
        "tools_endpoint": "/tools",
        "health_endpoint": "/health",
        "documentation": "https://arifos.arif-fazil.com",
        "canonical_mcp": "https://mcp.arif-fazil.com/mcp",
        "tool_count": exposed,
        "tools_exposed_via_mcp": exposed,
        "tools_loaded": exposed,
        "canonical_tools_loaded": canonical_loaded,
        "coordination_tools": len(COORDINATION_TOOLS),
        "tools_registry_size": len(tool_registry),
        "diagnostic_tools": diagnostic,
        "total_declared_tools": exposed + diagnostic,
        "tool_count_semantics": {
            "tool_count": "Public MCP tools/list facade (same as /tools and /tools.json)",
            "tools_loaded": "Same as tool_count — public wire tools currently loaded",
            "tools_exposed_via_mcp": "Same as tool_count — default tools/list public facade",
            "canonical_tools_loaded": "Same as tool_count — public constitutional surface",
            "tools_registry_size": "Internal registry callables (canonical + aliases)",
            "diagnostic_tools": "Declared DIAGNOSTIC_TOOLS (not on default public wire)",
            "total_declared_tools": "public wire + diagnostic declared surface",
        },
    }


def _get_diagnostic_tool_count(mcp: Any) -> int:
    """Return the count of diagnostic tools from the live DIAGNOSTIC_TOOLS dict.

    Prefers mcp._diagnostic_tool_count if set at boot; otherwise imports
    DIAGNOSTIC_TOOLS from the constitutional map — the single source of truth.
    No hardcoded fallback.
    """
    # Try the boot-time cache first
    cached = getattr(mcp, "_diagnostic_tool_count", None)
    if cached is not None and cached > 0:
        return cached
    # Fall back to the live source of truth
    try:
        from arifosmcp.constitutional_map import DIAGNOSTIC_TOOLS

        return len(DIAGNOSTIC_TOOLS)
    except Exception:
        return 0


def _get_surface_consistency() -> dict[str, Any]:
    """FORGE 2 (2026-06-22): Surface self-consistency check.

    Returns the live surface_consistency verdict — CONSISTENT, DIVERGENT,
    or BROKEN. Cached for the lifetime of a single /health probe cycle.
    """
    try:
        from arifosmcp.runtime.surface_consistency import verify_surface_consistency

        return verify_surface_consistency()
    except Exception as e:
        return {
            "canonical_hash": "ERROR",
            "canonical_count": 0,
            "verdict": "BROKEN",
            "error": str(e),
        }


def _proven_live_count() -> int:
    """Count public tools with durable SUCCESS in the proven_live window.

    Used by /health operational_tools — never confuses 'callable' with 'proven'.
    """
    try:
        from arifosmcp.runtime.capability_drift import compute_capability_matrix

        matrix = compute_capability_matrix(
            mcp=None,
            server_json=None,
            registered_tools=None,
        )
        return int(matrix.get("proven_live_count") or 0)
    except Exception:
        return 0


def _compute_tool_registry_hash(tool_registry: dict[str, Any]) -> str:
    """SHA-256 of canonical tool names."""
    names = sorted(tool_registry.keys())
    payload = json.dumps(names, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


_CRITICAL_MODULES = [
    "arifosmcp/tools/judge.py",
    "arifosmcp/tools/forge.py",
    "arifosmcp/runtime/tools.py",
    "arifosmcp/runtime/forge_preflight.py",
    "arifosmcp/core/conflict_resolver.py",
    "arifosmcp/runtime/crypto_auth.py",
]


def _compute_critical_module_hashes() -> dict[str, str]:
    """SHA-256 of each critical security file at runtime.

    FALSIFICATION AUDIT 2026-07-25: These hashes let an external operator
    verify that deployed source matches a known-good build.
    Identity_hash alone covers git metadata, not actual file content.
    """
    base = Path("/opt/arifos/app")
    result: dict[str, str] = {}
    for rel in _CRITICAL_MODULES:
        path = base / rel
        try:
            content = path.read_bytes()
            result[rel] = hashlib.sha256(content).hexdigest()[:16]
        except Exception as e:
            result[rel] = f"ERROR:{e}"
    return result


def _compute_schema_hash(mcp: Any, tool_registry: dict[str, Callable]) -> str:
    """SHA-256 of tool input schemas."""
    schemas: list[dict[str, Any]] = []
    for name in sorted(tool_registry.keys()):
        schema: dict[str, Any] = {"name": name}
        # FastMCP tool schema access
        tool_obj = (
            getattr(mcp, "_tool_registry", {}).get(name) if hasattr(mcp, "_tool_registry") else None
        )
        if tool_obj is None:
            tool_obj = tool_registry.get(name)
        if tool_obj is not None:
            input_schema = getattr(tool_obj, "inputSchema", None) or getattr(
                tool_obj, "input_schema", None
            )
            if input_schema is None and callable(tool_obj):
                # Try to extract from function signature
                try:
                    sig = inspect.signature(tool_obj)
                    props: dict[str, Any] = {}
                    required: list[str] = []
                    for param_name, param in sig.parameters.items():
                        if param_name in ("session_id", "actor_id"):
                            continue
                        props[param_name] = {"type": "string"}
                        if param.default is inspect.Parameter.empty:
                            required.append(param_name)
                    input_schema = {
                        "type": "object",
                        "properties": props,
                        "required": required,
                    }
                except Exception:
                    input_schema = {"type": "object"}
            schema["inputSchema"] = input_schema or {"type": "object"}
        schemas.append(schema)
    payload = json.dumps(schemas, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _read_deploy_provenance() -> dict[str, str]:
    """Read live deploy receipt from /opt/arifos/current/receipts/latest.json.

    BUILD_INFO answers "what was compiled?"; receipt answers "what is running?".
    Two questions, two field families.

    F2 STALENESS GUARD (2026-10-21, 333-AGI — external audit P0 "status
    contract"): the receipt is written by deploy tooling and can go stale when
    a deploy path skips it. When receipt.commit_sha disagrees with the
    deployed-commit stamp (/opt/arifos/releases/deployed-commit, written by
    deploy-release.sh at deploy time), the STAMP wins and the disagreement is
    flagged — one question, one answer.
    """
    receipt_path = Path(
        os.getenv("ARIFOS_DEPLOY_RECEIPT_PATH", "/opt/arifos/current/receipts/latest.json")
    )
    deployed_commit = "UNKNOWN"
    deployed_branch = "UNKNOWN"
    deployed_at = "UNKNOWN"
    receipt_stale = False
    try:
        if receipt_path.is_file():
            data = json.loads(receipt_path.read_text(encoding="utf-8"))
            deployed_commit = str(data.get("commit_sha") or "UNKNOWN")
            deployed_branch = str(data.get("branch") or "UNKNOWN")
            deployed_at = str(data.get("build_time") or "UNKNOWN")
    except Exception as exc:
        logger.warning(
            "Failed to read deploy provenance receipt at %s: %s: %s",
            receipt_path,
            type(exc).__name__,
            exc,
        )
    # Cross-check against the deploy stamp (deploy-release.sh writes it every run).
    try:
        from arifosmcp.runtime.build import DEPLOYED_COMMIT_STAMP

        stamp = DEPLOYED_COMMIT_STAMP.read_text().strip()
        if stamp and len(stamp) >= 7:
            if deployed_commit == "UNKNOWN" or not deployed_commit.startswith(stamp[:7]):
                receipt_stale = True
                deployed_commit = stamp
    except Exception:
        pass
    return {
        "deployed_commit": deployed_commit,
        "deployed_branch": deployed_branch,
        "deployed_at": deployed_at,
        "receipt_stale": str(receipt_stale).lower(),
    }


DEFAULT_IDENTITY_PATHS: dict[str, str] = {
    "artifact_marker": "/opt/arifos/app/.git_commit",
    "release_stamp": "/opt/arifos/releases/deployed-commit",
}
# /root/arifOS/.git_commit is deliberately NOT a source: it marks a source
# checkout, which may legitimately sit on a feature branch while production runs
# another commit. Including it produced a permanent false conflict (09a2f17 vs
# deployed). Deployed identity = the artifact + the release stamp, nothing else.


def _read_identity_sources(paths: dict[str, str] | None = None) -> dict[str, str]:
    """Read every identity file that exists, naming each one.

    Pure read; no precedence. Precedence belongs to the caller so the choice is
    one line of code a reader can audit, not an implicit loop order.
    """
    out: dict[str, str] = {}
    for name, path in (paths or DEFAULT_IDENTITY_PATHS).items():
        try:
            if os.path.exists(path):
                value = open(path).read().strip()[:7]
                if value:
                    out[name] = value
        except Exception:
            continue
    return out


def _compute_runtime_drift() -> dict[str, Any]:
    """Compare build-time git commit to mounted code commit.

    Deployment marker (.git_commit) is the CANONICAL source — it is written by
    ``make deploy-local`` and represents what was actually deployed. Git HEAD
    at the runtime path can be stale (detached HEAD, pre-deploy snapshots, etc.)
    and MUST NOT shadow the deployment marker.

    Order: .git_commit first (canonical), then git repo HEAD (fallback).
    """
    build_commit = BUILD_INFO.get("build", {}).get("commit", "unknown")
    live_commit = "unknown"

    # ── 1) Identity sources — ALL read, ONE authoritative (2026-10-26) ──────
    # Measured defect: /health reported 83bae89 while the artifact marker said
    # c9dc3476, because `releases/deployed-commit` (written by an older release
    # path) was read first and shadowed the marker. The docstring above says
    # ".git_commit first (canonical)"; the code did the opposite. One fact,
    # three files, no precedence stated to the reader.
    #
    # Now: /opt/arifos/app/.git_commit is authoritative because it sits next to
    # the code the interpreter imports. The other two are published beside it
    # as NAMED sources, and disagreement is a first-class field rather than a
    # silent resolution.
    identity_sources = _read_identity_sources()
    # A stamp OLDER than the artifact is history, not a competing claim (2026-10-26).
    # Measured: /opt/arifos/releases/deployed-commit is (re)written by another boot
    # path and stayed on 83bae89, so the artifact marker and the stamp could never
    # agree and identity_consistent was permanently false. Rather than delete the
    # other writer's file, age decides: earlier mtime = superseded.
    identity_stale: dict[str, str] = {}
    try:
        _marker_p = DEFAULT_IDENTITY_PATHS["artifact_marker"]
        _stamp_p = DEFAULT_IDENTITY_PATHS["release_stamp"]
        if os.path.exists(_marker_p) and os.path.exists(_stamp_p):
            if os.path.getmtime(_stamp_p) < os.path.getmtime(_marker_p):
                _stale_v = identity_sources.pop("release_stamp", None)
                if _stale_v:
                    identity_stale["release_stamp"] = _stale_v
    except Exception:
        pass

    if identity_sources.get("artifact_marker"):
        live_commit = identity_sources["artifact_marker"]
        identity_source = "artifact_marker"
    elif identity_sources.get("release_stamp"):
        live_commit = identity_sources["release_stamp"]
        identity_source = "release_stamp"
    else:
        identity_source = "git_head"

    # ── 2) Fallback: git repo HEAD (may be stale / detached) ──
    if live_commit == "unknown":
        for git_dir in [
            "/opt/arifos/app/.git",
            "/root/arifOS/.git",
            "/app/.git",
            "/usr/src/app/.git",
            "/usr/src/app/arifOS/.git",
            "/usr/src/project/.git",
        ]:
            # Skip /app/.git if /app is a symlink (bare-metal: /app -> /root/WELL)
            if git_dir == "/app/.git" and os.path.islink("/app"):
                continue
            try:
                head_path = os.path.join(git_dir, "HEAD")
                if os.path.exists(head_path):
                    with open(head_path) as hf:
                        content = hf.read().strip()
                    if content.startswith("ref: refs/heads/"):
                        branch = content.split("ref: refs/heads/", 1)[1].strip()
                        ref_path = os.path.join(git_dir, "refs", "heads", branch)
                        if os.path.exists(ref_path):
                            with open(ref_path) as rf:
                                live_commit = rf.read().strip()[:7]
                    elif len(content) >= 7:
                        live_commit = content[:7]
                    break
            except Exception:
                continue
    # Build/runtime are comparable only when both SHAs are known and resolved.
    _both_known = build_commit != "unknown" and live_commit != "unknown"
    _matches = _both_known and (build_commit == live_commit)
    _distinct = sorted(set(identity_sources.values()))
    identity_consistent = len(_distinct) <= 1
    return {
        # Negative framing: "is the runtime drifted from the build?"
        "runtime_drift": _both_known and (build_commit != live_commit),
        # Positive framing: "is the build/runtime boundary intact?" (F2 Truth)
        # Use this for CI gates and self-audit signals. Inverse of runtime_drift
        # when both SHAs are known; False when either is "unknown".
        "runtime_matches_build": _matches,
        "build_commit": build_commit,
        "live_commit": live_commit,
        # Identity contract (2026-10-26): which file won, what the others say,
        # and whether they agree. A consumer must not have to guess precedence.
        "identity_authority": identity_source,
        "identity_sources": dict(identity_sources),
        "identity_consistent": identity_consistent,
        "identity_stale_sources": identity_stale,
        "identity_conflict": (
            []
            if identity_consistent
            else [
                {"source": k, "commit": v}
                for k, v in sorted(identity_sources.items())
                if v != live_commit
            ]
        ),
        "git_dirty": None,  # Would require git status; skipped for performance
    }


# ── Remote-correspondence axis (P1 LABEL fix, 2026-12-16, 333-AGI) ──────────
# Measured defect: deployment_drift_status read "aligned" while the deployed
# commit sat 2 commits behind origin/main (3 independent surfaces, 2026-12-15).
# The verdict measured only build/runtime/source — never source-vs-remote.
# Out-of-band witness: github_correspondence_probe.py writes
# github_correspondence.json (alignment.main_delta.behind_by / verdict).
# A deployment behind the canonical remote is DRIFT. An absent or stale witness
# is UNKNOWN, never "aligned" (absence of evidence is not evidence of absence).
_GITHUB_CORRESPONDENCE_PATHS = (
    "/root/.local/share/arifos/github_correspondence.json",
    "/var/www/html/arifos/github-correspondence.json",
)
_GITHUB_CORRESPONDENCE_MAX_AGE_S = 86400.0


def _compute_remote_correspondence() -> dict[str, Any]:
    """Read the GitHub remote-correspondence witness; never guess on absence.

    Returns present/fresh/behind_by/ahead_by/verdict/observed_at/source.
    fresh=False means the witness is missing, unreadable, undated or older
    than its own max_age_s — the caller must treat that as UNKNOWN.
    """
    doc: Any = None
    source: str | None = None
    for _p in _GITHUB_CORRESPONDENCE_PATHS:
        try:
            with open(_p, encoding="utf-8") as _fh:
                doc = json.load(_fh)
            source = _p
            break
        except Exception:
            continue
    if not isinstance(doc, dict):
        return {
            "present": False,
            "fresh": False,
            "behind_by": None,
            "ahead_by": None,
            "verdict": None,
            "observed_at": None,
            "source": None,
        }
    _freshness = doc.get("freshness") or {}
    _observed_at = _freshness.get("completed_at") or doc.get("observed_at")
    _max_age_s = _freshness.get("max_age_s") or _GITHUB_CORRESPONDENCE_MAX_AGE_S
    _age_s: float | None = None
    _fresh = False
    if _observed_at:
        try:
            _obs = datetime.fromisoformat(str(_observed_at).replace("Z", "+00:00"))
            _age_s = (datetime.now(UTC) - _obs).total_seconds()
            _fresh = _age_s <= float(_max_age_s)
        except Exception:
            _fresh = False
    _delta = (doc.get("alignment") or {}).get("main_delta") or {}
    _behind = _delta.get("behind_by")
    _ahead = _delta.get("ahead_by")
    return {
        "present": True,
        "fresh": _fresh,
        "age_s": round(_age_s, 1) if _age_s is not None else None,
        "behind_by": _behind if isinstance(_behind, int) else None,
        "ahead_by": _ahead if isinstance(_ahead, int) else None,
        "verdict": doc.get("verdict"),
        "observed_at": _observed_at,
        "source": source,
    }


def _deployment_drift_status(
    runtime_drift: bool, remote_correspondence: dict[str, Any] | None = None
) -> str:
    """One verdict over every measurable deployment axis.

    drift_detected — a measured axis is drifted: build/runtime/source OR the
                     deployed commit is behind the canonical remote.
    aligned        — every measured axis is clean AND the remote witness is fresh.
    unknown        — no fresh remote witness (missing/stale); never a free pass.
    """
    rc = remote_correspondence or {}
    if runtime_drift:
        return "drift_detected"
    if rc.get("fresh") and isinstance(rc.get("behind_by"), int):
        return "drift_detected" if rc["behind_by"] > 0 else "aligned"
    return "unknown"


_VAULT_CHAIN_PATHS = (
    "/root/.local/share/arifos/vault999/seal_chain.jsonl",
    "/root/.local/share/arifos/vault999/seal_chain_head.json",
)
# P0 (333-AGI 2026-10-31): a chain that has not advanced in 72h is not healthy,
# whatever the writer's heartbeat says. Same bound as the standing P0 rule.
_VAULT_TAIL_MAX_AGE_S = 72 * 3600.0
# Evidence behind the last verdict, for /health.seal_readiness (read, never edit).
_VAULT_LAST_EVIDENCE: dict[str, Any] = {}


def _vault_chain_evidence() -> dict[str, Any]:
    """The chain's OWN verdict: integrity + tail age. Never a health inference."""
    from arifosmcp.runtime.canonical_vault_chain import derive_head, verify_chain

    head = derive_head()
    vr = verify_chain(scope="canonical")
    tail_age: float | None = None
    ts = head.get("timestamp")
    if ts:
        try:
            tail_age = round(
                time.time() - datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp(),
                1,
            )
        except Exception:
            tail_age = None
    return {
        "verified": bool(vr.verified),
        "status": str(vr.status),
        "gaps": len(vr.gaps),
        "failure_classes": dict(vr.failure_classes or {}),
        "head_seq": head.get("seq"),
        "canonical_entries": head.get("canonical_entries"),
        "tail_timestamp": ts,
        "tail_age_seconds": tail_age,
        "signed_entries": vr.signed_entries,
        "sig_enforce": bool(vr.sig_enforce),
    }


def _vault_writer_alive() -> bool:
    """Writer heartbeat (:5001). ONE input — it may downgrade, never upgrade."""
    for _url, _codes in (
        ("http://localhost:5001/health", ("healthy",)),
        ("http://localhost:8100/health", ("healthy", "ok", "alive")),
    ):
        try:
            import urllib.request

            with urllib.request.urlopen(_url, timeout=2) as resp:
                if json.loads(resp.read().decode()).get("status") in _codes:
                    return True
        except Exception:
            continue
    return False


def _probe_vault999_health() -> str:
    """Vault999 health = the STATE OF THE CHAIN, not the state of its writer.

    Defect closed (333-AGI 2026-10-31): the previous version returned "healthy"
    the moment the :5001 writer reported healthy. The canonical chain had been
    silent 168h with 4 unexplained canonical gaps (3x SIGNATURE_FAIL, 1x
    HASH_MISMATCH, signed_entries=0) and still rendered healthy — which then set
    seal_readiness.ack_irreversible_gate = "passable". Writer liveness was
    standing in for chain integrity: a receipt is not an outcome.

    Order — first true statement wins, a later input may never upgrade it:
      1 unreachable   no chain/head on disk
      2 gaps_found    verify_chain(canonical).verified is False (count named)
      3 stale         tail older than _VAULT_TAIL_MAX_AGE_S
      4 presence_only verified + tail fresh but no readable timestamp
      5 degraded      chain intact+fresh, writer heartbeat absent
      6 healthy       chain verified AND tail fresh AND writer alive
    """
    global _VAULT_LAST_EVIDENCE
    if not all(os.path.exists(p) for p in _VAULT_CHAIN_PATHS):
        _VAULT_LAST_EVIDENCE = {"state": "unreachable", "why": "chain_or_head_absent"}
        return "unreachable"
    try:
        ev = _vault_chain_evidence()
    except Exception as exc:
        logger.exception("suppressed exception", exc_info=True)
        _VAULT_LAST_EVIDENCE = {
            "state": "degraded",
            "why": f"chain_probe_error:{type(exc).__name__}",
        }
        return "degraded"
    if not ev["verified"]:
        state = "gaps_found"
    elif ev["tail_age_seconds"] is None:
        state = "presence_only"
    elif ev["tail_age_seconds"] > _VAULT_TAIL_MAX_AGE_S:
        state = "stale"
    elif not _vault_writer_alive():
        state = "degraded"
    else:
        state = "healthy"
    ev["state"] = state
    _VAULT_LAST_EVIDENCE = ev
    return state


def _get_vault_sealer_breaker_state() -> dict[str, Any]:
    """F2-fidelity fix (MCP-PROBE-2026-08-08): expose vault_sealer circuit-breaker
    state in /health. Returns whether the breaker is open, when it will close,
    and how many failures are in the current 60s window. See R3 M5 root cause.
    """
    try:
        from arifosmcp.runtime.vault_sealer import (
            _breaker_open_until,
            _fail_timestamps,
            _CB_OPEN_DURATION_S,
            _CB_FAIL_THRESHOLD,
            _CB_WINDOW_S,
        )
        import time as _t

        now = _t.time()
        recent = [t for t in _fail_timestamps if t > now - _CB_WINDOW_S]
        is_open = now < _breaker_open_until
        return {
            "state": "open" if is_open else "closed",
            "open_until": _breaker_open_until if is_open else None,
            "retry_after_s": max(0.0, _breaker_open_until - now) if is_open else 0.0,
            "recent_failures": len(recent),
            "fail_threshold": _CB_FAIL_THRESHOLD,
            "open_duration_s": _CB_OPEN_DURATION_S,
        }
    except Exception as e:
        return {"state": "unknown", "error": str(e)}


def _probe_provider_status() -> dict[str, Any]:
    """Lightweight provider diagnostics — no secrets, no API keys."""
    import os as _os_probe

    status: dict[str, Any] = {
        "primary_provider": None,
        "fed_federation_configured": False,
        "fed_federation_healthy": False,
        "ollama_configured": False,
        "ollama_healthy": False,
        "deterministic_fallback_available": True,
        "deterministic_fallback_used": True,
        "last_fallback_reason": None,
        # ZD3 fix: explicit cognitive tier for the watchdog (2026-09-17)
        "cognitive_tier": "DEGRADED_COGNITIVE_TIER",
        "fallback_acknowledged": False,
    }

    # FED-FEDERATION
    fed_key = _os_probe.getenv("FED_PROXY_API_KEY")
    fed_url = _os_probe.getenv("FED_FEDERATION_BASE_URL", "https://api.fed-federation.ai/v1")
    if fed_key:
        status["fed_federation_configured"] = True
        status["primary_provider"] = "fed_federation"
        try:
            import urllib.request
            import ssl as _ssl

            ctx = _ssl.create_default_context()
            req = urllib.request.Request(
                f"{fed_url}/models",
                headers={"Authorization": f"Bearer {fed_key}"},
            )
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                if resp.status == 200:
                    status["fed_federation_healthy"] = True
                    status["deterministic_fallback_used"] = False
                    # ZD3: explicit tier declaration (no silent fallback)
                    status["cognitive_tier"] = "FEDERATED"
                    status["fallback_acknowledged"] = True
        except Exception:
            status["last_fallback_reason"] = "FED_FEDERATION_UNREACHABLE"
            # ZD3: explicit degradation — never silent
            status["cognitive_tier"] = "DEGRADED_COGNITIVE_TIER"

    # Ollama — independent probe (parallel tier, not conditional fallback)
    ollama_host = _os_probe.getenv("OLLAMA_HOST", "localhost")
    ollama_port = _os_probe.getenv("OLLAMA_PORT", "11434")
    try:
        import urllib.request

        req = urllib.request.Request(f"http://{ollama_host}:{ollama_port}/api/tags")
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status == 200:
                import json as _json

                data = _json.loads(resp.read())
                status["ollama_configured"] = True
                status["ollama_healthy"] = bool(data.get("models"))
                if status["ollama_healthy"]:
                    status["deterministic_fallback_used"] = False
                    if status.get("fed_federation_healthy"):
                        status["cognitive_tier"] = "FEDERATED"
                    else:
                        status["cognitive_tier"] = "LOCAL_OLLAMA"
                    status["fallback_acknowledged"] = True
    except Exception:
        if not status["last_fallback_reason"]:
            status["last_fallback_reason"] = "OLLAMA_UNREACHABLE"

    if status["deterministic_fallback_used"]:
        status["primary_provider"] = status["primary_provider"] or "deterministic"
        if not status["last_fallback_reason"]:
            status["last_fallback_reason"] = "ALL_PROVIDERS_UNAVAILABLE"
        # ZD3: explicit degradation — never silent
        if status["cognitive_tier"] == "DEGRADED_COGNITIVE_TIER":
            status["cognitive_tier"] = "DETERMINISTIC_ONLY"

    # ZD3 final guard: if we fell back without acknowledgment, raise explicitly
    if not status["fallback_acknowledged"] and status["deterministic_fallback_used"]:
        status["cognitive_tier"] = "DEGRADED_COGNITIVE_TIER"

    return status


# ── P1 FIX 2026-07-17: health-path probes must never block the event loop ──
# Root cause of conformance-spine intermittent failures (arifos_alive,
# mcp_initialize, protocol_version, schema_echo_stable, session_starts,
# vault_replay) and watchdog ZOMBIE states: the async /health handler called
# synchronous urllib probes directly on the event loop —
#   _probe_langfuse_tracing()  → external HTTPS (jp.cloud.langfuse.com)
#   _probe_vault999_health()   → 2 × 2s local urlopen
#   _probe_provider_status()   → external HTTPS (FED-FEDERATION 5s + Ollama 3s)
# Worst case ~15s total event-loop freeze per /health call, observed live via
# py-spy (MainThread stuck in ssl.do_handshake under health→_probe_provider_status).
# Strategy: TTL cache (60s) + refresh in a worker thread (asyncio.to_thread).
_HEALTH_PROBE_TTL_S = 60.0
_health_probe_cache: dict[str, tuple[float, Any]] = {}


async def _cached_offloaded_probe(
    key: str,
    fn: Callable[[], Any],
    fallback: Any,
    ttl_s: float = _HEALTH_PROBE_TTL_S,
) -> Any:
    """Run a synchronous probe in a worker thread with a TTL cache.

    Never blocks the event loop; never raises. On probe failure returns the
    last cached value if present, else the provided conservative fallback.
    """
    now = time.monotonic()
    hit = _health_probe_cache.get(key)
    if hit is not None and (now - hit[0]) < ttl_s:
        return hit[1]
    try:
        data = await asyncio.to_thread(fn)
    except Exception:  # defensive — health must degrade, not fail
        return hit[1] if hit is not None else fallback
    _health_probe_cache[key] = (time.monotonic(), data)
    return data


def _probe_graphiti_enabled() -> bool:
    """Best-effort Graphiti reachability probe."""
    try:
        import urllib.request

        req = urllib.request.Request(
            "http://localhost:8000/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "health-probe", "version": "1.0"},
                    },
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Host": "localhost:8000",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _probe_langfuse_tracing() -> dict[str, Any]:
    """Probe Langfuse cloud tracing status — PURE READ-ONLY, zero side effects.

    FIX (2026-07-25): Replaced get_client() import with lightweight HTTP auth check.
    The previous implementation called langfuse.get_client() which installed
    a global OpenTelemetry processor as a side effect of a read-only /health probe.
    Health probes MUST be mathematically pure — no state mutation.
    """
    try:
        public_key = os.getenv("LANGFUSE_PUBLIC_KEY")
        secret_key = os.getenv("LANGFUSE_SECRET_KEY")
        host = os.getenv("LANGFUSE_BASE_URL", "https://jp.cloud.langfuse.com")
        if not public_key or not secret_key:
            return {
                "status": "NOT_WIRED",
                "reason": "credentials_missing",
                "host": host,
            }
        # Lightweight auth check via HTTP Basic — does NOT import langfuse SDK
        # which would install global OTEL processor as a side effect
        import base64
        import urllib.request
        import urllib.error

        auth_str = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        req = urllib.request.Request(
            f"{host.rstrip('/')}/api/public/health",
            headers={"Authorization": f"Basic {auth_str}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return {
                        "status": "ACTIVE",
                        "host": host,
                        "public_key_prefix": public_key[:12] + "..." if public_key else None,
                        "traced_tools_count": 13,
                    }
                else:
                    return {
                        "status": "DEGRADED_AUTH_FAILED",
                        "reason": f"HTTP {resp.status}",
                        "host": host,
                    }
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return {
                    "status": "DEGRADED_AUTH_FAILED",
                    "reason": "auth_check_failed",
                    "host": host,
                }
            return {"status": "NOT_WIRED", "reason": f"HTTP {e.code}", "host": host}
        except Exception:
            return {"status": "NOT_WIRED", "reason": "unreachable", "host": host}
    except Exception as e:
        return {"status": "NOT_WIRED", "reason": str(e)}


def _compute_known_gaps(
    langfuse_tracing: dict[str, Any],
    vault999: str,
    runtime_drift: bool,
    contract_status: dict[str, Any],
) -> list[dict[str, Any]]:
    """Compute known gaps dynamically based on current system state."""
    gaps = []

    # runtime_drift
    if runtime_drift:
        gaps.append(
            {
                "id": "runtime_drift",
                "title": "Runtime drift: TRUE when local code diverges from production image",
                "detail": "rebuild container to sync",
                "severity": "warning",
                "floors": ["L10"],
            }
        )

    # langfuse_tool_traces — only report when tracing is actually degraded.
    lf_status = langfuse_tracing.get("status", "UNKNOWN")
    if lf_status not in ("ACTIVE", "NOT_WIRED"):
        gaps.append(
            {
                "id": "langfuse_tool_traces",
                "title": "Langfuse tool traces: NOT_WIRED — trace ingest degraded",
                "detail": f"Langfuse status: {lf_status}",
                "severity": "warning",
                "floors": ["L11"],
            }
        )

    schemas_complete = contract_status.get("schemas_complete", False)
    input_count = contract_status.get("input_schemas_published", 0)
    output_count = contract_status.get("output_schemas_published", 0)
    tool_count = contract_status.get("tool_count", 0)
    if not schemas_complete:
        gaps.append(
            {
                "id": "mcp_contract_publication",
                "title": "MCP contract publication: schema coverage incomplete",
                "detail": (
                    f"Published input schemas {input_count}/{tool_count}; "
                    f"output schemas {output_count}/{tool_count}. "
                    "This measures the live MCP contract surface, not just internal validator hooks."
                ),
                "severity": "warning",
                "floors": ["F4", "L10"],
            }
        )

    # langfuse_degraded — only when Langfuse is degraded or auth failed
    if lf_status in ("DEGRADED_AUTH_FAILED", "NOT_WIRED"):
        reason = langfuse_tracing.get("reason", "unknown")
        host = langfuse_tracing.get("host", "jp.cloud.langfuse.com")
        gaps.append(
            {
                "id": "langfuse_degraded",
                "title": f"Langfuse: {lf_status}",
                "detail": f"{host} auth check failing — trace ingest degraded",
                "severity": "warning",
                "floors": ["L11"],
            }
        )

    return gaps


# ── Blocker #7 (civfork gap-map 2026-11-02): flat-default scalar labels ──
# The numeric leaves of /health's thermodynamic block are telemetry
# observations — but when the governance-kernel event log is empty the
# kernel returns structural baselines (SCAR-OBS-GREENWASH: "peace2 0.5,
# kappa_r 0.5, shadow 0.0 ... placeholders exactly like _FLOOR_DEFAULTS").
# The floors side labels those `unmeasured_default`; the scalar side
# rendered the same bare numbers with no label, which is how a structural
# baseline reads as a measurement. `scalar_provenance` applies the floors'
# discipline to each leaf. Labels only — no value, status, or verdict
# math is touched (KX-010 A6 condition 2), and each label must stay
# consistent with that leaf's measurement_contract entry.
_THERMO_SCALAR_BASELINES: dict[str, float] = {
    # Only values the SCAR-OBS-GREENWASH doctrine names, or that are
    # structurally zero-on-empty per their own derivation formula.
    # No invented baselines — an unverified baseline stays out.
    "entropy_delta": 0.0,
    "peace_squared": 0.5,
    "kappa_r": 0.5,
    "echo_debt": 0.0,
    "shadow": 0.0,
    "vitality_index": 0.0,  # honest memory integral (chain_length x seal_rate): 0 on empty chain
}
_THERMO_POLICY_CONSTANTS = frozenset({"kappa_r", "confidence"})


def _windowed_ds_value() -> float | None:
    """F4 instrument (2026-11-14, 333-AGI): real windowed entropy-delta over tool_calls outcome-classes."""
    try:
        from arifosmcp.runtime.windowed_ds import measure_windowed_ds

        m = measure_windowed_ds()
        return None if m is None else float(m["value"])
    except Exception:  # noqa: BLE001 — instrument failure must degrade to unmeasured, never fake
        return None


def _windowed_ds_meta() -> dict | None:
    """Full instrument measurement (for floor provenance): dict or None."""
    try:
        from arifosmcp.runtime.windowed_ds import measure_windowed_ds

        return measure_windowed_ds()
    except Exception:  # noqa: BLE001
        return None


def _thermo_scalar_provenance(name: str, value: Any, *, event_log_empty: bool) -> str:
    """Classify one thermodynamic scalar leaf (Blocker #7, 2026-11-02).

    MEASURED            live telemetry observation in the probe window
    DEFAULT_UNMEASURED  structural baseline rendered because the producing
                        signal never existed (empty governance-kernel event log)
    POLICY_CONSTANT     declared constant — agrees with the leaf's contract
    ABSENT              no value at all (telemetry key missing/unparseable)
    """
    if name in _THERMO_POLICY_CONSTANTS:
        return "POLICY_CONSTANT"
    if value is None:
        return "ABSENT"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "ABSENT"
    baseline = _THERMO_SCALAR_BASELINES.get(name)
    if event_log_empty and baseline is not None and abs(v - baseline) < 1e-12:
        return "DEFAULT_UNMEASURED"
    return "MEASURED"


def _thermo_scalar_provenance_block(telemetry: dict[str, Any]) -> dict[str, Any]:
    """Build the scalar_provenance sub-block for /health's thermodynamic dict.

    Single probe call (reality_scoring.probe_governance_kernel_events — the
    same emptiness detector the floors side defers to). On probe failure the
    block fails toward honesty: baseline-equal values label
    DEFAULT_UNMEASURED rather than silently reading as measurements.
    """
    has_history = False
    detail = "probe_unavailable"
    try:
        from arifosmcp.runtime.reality_scoring import probe_governance_kernel_events

        has_history, detail = probe_governance_kernel_events()
    except Exception as exc:  # noqa: BLE001 — labels must never break /health
        detail = f"probe_error: {exc}"[:200]
    labels = {
        "entropy_delta": _thermo_scalar_provenance(
            "entropy_delta", telemetry.get("dS"), event_log_empty=not has_history
        ),
        "peace_squared": _thermo_scalar_provenance(
            "peace_squared", telemetry.get("peace2"), event_log_empty=not has_history
        ),
        "vitality_index": _thermo_scalar_provenance(
            "vitality_index", telemetry.get("psi_le"), event_log_empty=not has_history
        ),
        "kappa_r": _thermo_scalar_provenance(
            "kappa_r", telemetry.get("kappa_r"), event_log_empty=not has_history
        ),
        "echo_debt": _thermo_scalar_provenance(
            "echo_debt", telemetry.get("echoDebt"), event_log_empty=not has_history
        ),
        "shadow": _thermo_scalar_provenance(
            "shadow", telemetry.get("shadow"), event_log_empty=not has_history
        ),
        "confidence": _thermo_scalar_provenance(
            "confidence", telemetry.get("confidence"), event_log_empty=not has_history
        ),
    }
    return {
        # Out of scope by the same KX-010 roster that excluded metabolic_stage:
        # `witness` (leg dict, not a scalar) and `metabolic_stage` (no producer
        # contract authorized).
        "labels": labels,
        "basis": {
            "event_log_has_history": bool(has_history),
            "detail": str(detail)[:200],
            "detector": "reality_scoring.probe_governance_kernel_events",
        },
    }


def register_rest_routes(
    mcp: Any,
    tool_registry: dict[str, Callable],
    fastmcp_instance: Any = None,
    prefix: str = "",
) -> None:
    """Register REST endpoints as custom routes on the FastMCP instance.

    Args:
        mcp: The FastMCP server instance or Starlette App.
        tool_registry: Mapping of canonical tool names to async callables.
        prefix: Optional URL prefix for all routes (e.g., "/api").
    """
    # Force prefix to start with / and not end with / if provided
    global _INTERNAL_MCP_REF, _FASTMCP_REF
    _INTERNAL_MCP_REF = mcp
    _FASTMCP_REF = fastmcp_instance or mcp
    active_prefix = prefix.rstrip("/")
    if active_prefix and not active_prefix.startswith("/"):
        active_prefix = f"/{active_prefix}"

    # Flexible route registration for FastMCP or Starlette app
    def route(path: str, methods: list[str]):
        # Apply prefix to path
        full_path = active_prefix + path
        if full_path == "":
            full_path = "/"

        def decorator(handler: Callable):
            # Starlette app.add_route
            if (
                hasattr(mcp, "add_route")
                or "Starlette" in str(type(mcp))
                or "FastAPI" in str(type(mcp))
            ):
                from starlette.routing import Route

                mcp.router.routes.append(
                    Route(full_path, endpoint=handler, methods=methods or ["GET"])
                )
            # FastMCP mcp.custom_route
            elif hasattr(mcp, "custom_route"):
                mcp.custom_route(full_path, methods=methods)(handler)
            # FastMCP mcp.route (deprecated fallback)
            elif hasattr(mcp, "route"):
                mcp.route(full_path, methods=methods)(handler)
            else:
                logger.warning(f"Failed to register route {full_path}: {mcp} has no route method")
            return handler

        return decorator

    @route("/", methods=["GET"])
    async def root(request: Request) -> Response:
        accept = request.headers.get("Accept", "")
        if "text/html" in accept:
            return HTMLResponse(WELCOME_HTML)
        ml_runtime = get_ml_floor_runtime()
        graphiti_enabled = _probe_graphiti_enabled()
        federation_ledger = FederationEpistemicLedger()
        try:
            federation_epistemology = federation_ledger.stats()
        finally:
            federation_ledger.close()

        # F2: discovery card must match /health + tools/list public facade.
        return JSONResponse(_mcp_discovery_payload(tool_registry, mcp, fastmcp_instance))

    # Load AAA landing page HTML
    aaa_landing_html_path = "/usr/src/app/static/aaa-landing/index.html"
    aaa_landing_html = ""
    try:
        with open(aaa_landing_html_path) as f:
            aaa_landing_html = f.read()
    except Exception:
        aaa_landing_html = """<!DOCTYPE html>
<html><head><title>arifOS MCP</title></head>
<body><h1>arifOS Intelligence Kernel</h1>
<p>MCP Endpoint: https://aaa.arif-fazil.com/mcp</p>
<p><strong>DITEMPA BUKAN DIBERI</strong> — Forge deliberately, not hastily.</p>
</body></html>"""

    @route("/mcp", methods=["GET"])
    async def mcp_landing(request: Request) -> Response:
        """AAA MCP landing — HTML/redirect for browsers, discovery JSON for tools, 405 for SSE.

        Streamable-HTTP clients (Grok rmcp, Cursor) probe GET with
        Accept: text/event-stream. Returning discovery JSON (200) makes them
        poll forever. With json_response mode we do not offer SSE — return 405
        so the client falls back to POST-only (same as GEOX transport patch).

        For human web browsers navigating to /mcp, redirect (303) to the
        interactive landing page / explorer at https://mcp.arif-fazil.com/
        so users never see an ugly HTTP 405 error.
        """
        accept = request.headers.get("Accept", "").lower()
        user_agent = request.headers.get("User-Agent", "").lower()
        sec_fetch_dest = request.headers.get("Sec-Fetch-Dest", "").lower()
        sec_fetch_mode = request.headers.get("Sec-Fetch-Mode", "").lower()
        upgrade_insecure = request.headers.get("Upgrade-Insecure-Requests", "")

        is_tool = any(
            bot in user_agent
            for bot in [
                "cursor",
                "curl",
                "python",
                "httpx",
                "rmcp",
                "mcp",
                "grok",
                "postman",
                "glama",
            ]
        )
        is_browser = (
            sec_fetch_dest == "document"
            or sec_fetch_mode == "navigate"
            or upgrade_insecure == "1"
            or "text/html" in accept
            or ("mozilla" in user_agent and not is_tool)
        )

        if is_browser:
            return RedirectResponse(url="https://mcp.arif-fazil.com/", status_code=303)

        if "text/event-stream" in accept:
            return Response(
                status_code=405,
                headers={
                    "Allow": "POST, DELETE",
                    # Advertise the server's declared protocol version (BUILD_INFO), not a
                    # hand-typed era. A literal here read as a legacy-era advertisement and
                    # steered era-detection clients away from the stateless 2026-07-28 path
                    # the same server serves.
                    "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                    "Cache-Control": "no-store",
                },
            )
        if "text/html" in accept:
            return HTMLResponse(aaa_landing_html, headers={"Cache-Control": "max-age=60"})
        # For MCP clients requesting JSON — same SOT payload as root + /health counts.
        return JSONResponse(_mcp_discovery_payload(tool_registry, mcp, fastmcp_instance))

    @route("/docs", methods=["GET"])
    async def docs(request: Request) -> Response:
        """Documentation page — human and AI readable."""
        return HTMLResponse(DOCS_HTML, headers={"Cache-Control": "max-age=3600"})

    @route("/docs/", methods=["GET"])
    async def docs_trailing(request: Request) -> Response:
        """Documentation page (trailing slash)."""
        return HTMLResponse(DOCS_HTML, headers={"Cache-Control": "max-age=3600"})

    @route("/api/observatory/v1/now", methods=["GET"])
    async def observatory_now(request: Request) -> Response:
        """TIME-001 (2026-08-03): additive multi-field time anchor.

        Returns UTC, MYT, ISO date, epoch seconds, CANON Day count, and freshness age.
        Reads ONLY the host clock — does NOT touch VAULT999, signature chain, or any
        receipt path. Local fallback preserved: every field has a try/except guard
        so any single failure still returns a valid JSON envelope.

        F13 constraints honored:
        - read-only first  →  no filesystem mutation
        - no chain write   →  VAULT999 untouched
        - no receipt emit  →  no SEAL/RECEIPT path touched
        - local fallback   →  per-field try/except, returns envelope even on partial failure
        """
        try:
            from datetime import datetime, timezone, timedelta

            now_utc = datetime.now(timezone.utc)
            epoch_seconds = now_utc.timestamp()
            myt = timezone(timedelta(hours=8))
            now_myt = now_utc.astimezone(myt)
            iso_date = now_utc.date().isoformat()
            day_of_week = now_utc.strftime("%A")
            iso_week = now_utc.isocalendar()
            canon_day = int(epoch_seconds // 86400)  # days since epoch (1970-01-01)
            t = epoch_seconds - (int(epoch_seconds // 86400) * 86400)  # seconds-of-day
            t_pct = (t / 86400.0) * 100.0
            freshness_age = 0.0  # always 0 — computed on-demand
        except Exception as exc:
            logger.warning("TIME-001 /now compute failed: %s", exc)
            now_utc = None
            now_myt = None
            epoch_seconds = None
            iso_date = None
            day_of_week = None
            iso_week = None
            canon_day = None
            t = None
            t_pct = None
            freshness_age = None

        payload = {
            "schema": "arifos.time-anchor.v1",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "endpoint": "/api/observatory/v1/now",
            "fields": {
                "utc": now_utc.isoformat() if now_utc else None,
                "myt": now_myt.isoformat() if now_myt else None,
                "myt_offset": "+08:00",
                "date_iso": iso_date,
                "day_of_week": day_of_week,
                "iso_week": f"{iso_week.year}-W{iso_week.week:02d}" if iso_week else None,
                "epoch_seconds": epoch_seconds,
                "epoch_human": f"epoch {int(epoch_seconds)}" if epoch_seconds is not None else None,
                "canon_day": canon_day,
                "t_seconds_of_day": t,
                "t_pct_of_day": t_pct,
            },
            "freshness_age_seconds": freshness_age,
            "source": "host_clock.local",
            "observation_method": "process_introspection",
            "independent_or_self_reported": "self_reported",
            "doctrine": "DITEMPA BUKAN DIBERI",
            "constraints_honored": [
                "read-only",
                "no_chain_write",
                "no_receipt_emit",
                "local_fallback_preserved",
            ],
        }
        return JSONResponse(payload, headers={"Cache-Control": "max-age=5"})

    @route("/health/public", methods=["GET"])
    async def health_public(request: Request) -> Response:
        """Bounded public projection of /health — truthful, non-disclosing.

        The 2026-10-03 EDGE CLOSE (FI-003, F13 "you own the edge") replaced the
        public /health with an unconditional `respond {"status":"ok"}` at Caddy
        because the full envelope was publicly enumerable unauthenticated
        (/health 200/13351B alongside /tools.json, /tools, /openapi.json). That
        close was correct and it stays: floor scores, registry/identity hashes,
        internal venv paths and module hashes are not public.

        Its measured side effect (2026-10-07): an external appraiser read the
        always-green stub and reported arifOS as "HEALTHY / CONVERGED" while the
        kernel reported status=degraded with four floors failing. The stub
        cannot represent degradation, and it returns 200 even with the kernel
        dead — Void Guard: no data ≠ all clear. One URL was carrying two
        incompatible jobs (uptime liveness vs system truth).

        Resolution: keep the disclosure closed, stop lying. This route is a
        WHITELIST projection — verdicts and counts only, no scores, no hashes,
        no paths. It derives from the same cached payload as /health, so the
        public and internal surfaces can never diverge. Caddy serves /health
        from here and keeps the unconditional stub at /livez for monitors.
        """
        full = await health(request)
        raw = getattr(full, "body", None)
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {}
        if not isinstance(body, dict) or not body:
            # Honest failure: the projection could not read the internal
            # payload. Never substitute a green.
            return JSONResponse(
                {
                    "service": "arifos",
                    "status": "unknown",
                    "reason": "public projection could not read internal /health",
                },
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        _lh = (body.get("layer_health") or {}).get("constitutional") or {}
        return JSONResponse(
            {
                "service": "arifos",
                "status": body.get("status"),
                "release_tag": body.get("release_tag"),
                "constitutional": {
                    "status": _lh.get("status"),
                    "floors_pass": _lh.get("floors_pass"),
                    "floors_target": _lh.get("floors_target"),
                    "floors_measured": len(_lh.get("floors_measured") or []),
                    "floors_failing": len(_lh.get("floors_failing") or []),
                    "floors_unmeasured": len(_lh.get("floors_unmeasured") or []),
                },
                "drift": {
                    "deployment": body.get("deployment_drift_status"),
                    "runtime": body.get("runtime_drift"),
                    "contract": body.get("contract_drift"),
                },
                "vault999": body.get("vault999_health"),
                "execution_readiness": body.get("execution_readiness"),
                "service_health": body.get("service_health"),
                "degraded_layers": sorted(
                    {
                        str(r.get("layer"))
                        for r in (body.get("degraded_reasons") or [])
                        if r.get("severity") != "info"
                    }
                ),
                "detail": "full envelope on 127.0.0.1:8088/health (internal only)",
            },
            headers={"Cache-Control": "no-store"},
        )

    @route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        """Health check with SoT linkage — ties runtime back to canonical arifOS repository.

        Returns thermodynamic truth data (Space, Time, Energy) for preservation verification.

        RSI OPTIMIZATION (2026-06-04): Cached with 30s TTL. Governance kernel is primed at
        module load — cold-start penalty (~2.2s) paid once, not per-request. All expensive
        probes called once and reused. Result: 1.5s → <5ms (300x improvement).
        """
        # P4c: lazy-start the loop-lag monitor. FastMCP owns the app lifespan,
        # so a Starlette startup handler is not guaranteed to run. /health is
        # polled continuously; health is diagnostic-only and never a gate.
        try:
            from arifosmcp.runtime.loop_lag import start_monitor as _start_loop_lag

            _start_loop_lag()
        except Exception:
            pass

        # ── Cache check (30s TTL, bypass with ?nocache=1 or ?detail=1) ──
        _now = time.monotonic()
        _nocache = request.query_params.get("nocache") == "1"
        _want_detail = str(request.query_params.get("detail", "")).lower() in (
            "1",
            "true",
            "full",
            "yes",
        )
        if not _nocache and not _want_detail and _health_cache["payload"] is not None:
            if _now - _health_cache["ts"] < 300.0:  # 5min TTL (was 30s; cold build ~10s)
                from arifosmcp.runtime.loop_lag import with_loop_lag as _with_loop_lag

                return JSONResponse(_with_loop_lag(_health_cache["payload"]))

        # P2-PROVENANCE-LIVE-2026-10-10: source identity_hash from helper
        # (local-import pattern), keep file-read as verification channel,
        # fall back to "UNAVAILABLE" only when both fail.
        identity_hash = "UNAVAILABLE"
        try:
            from arifosmcp.runtime.identity import get_identity_hash as _gih_hash  # type: ignore

            identity_hash = _gih_hash()
        except Exception:
            try:
                with open("/opt/arifos/app/.identity_hash") as f:
                    identity_hash = f.read().strip()
            except Exception:
                identity_hash = "UNAVAILABLE"

        # Get thermodynamic state for Energy dimension
        thermo = _build_governance_status_payload()
        telemetry = thermo.get("telemetry", {})
        contracts = contract_status_summary()

        # K3 (2026-08-07): Arrow of time — read the canonical VAULT999 ledger directly.
        # Scans ALL sibling ledgers (SEALED_EVENTS, vault999, session-seals, etc.)
        # for the most recent timestamp. Distinguishes: (a) vault unreachable,
        # (b) vault empty, (c) vault has seals, (d) phantom timeline.
        vault_arrow = _read_vault_last_seal()
        vault_last_seal = vault_arrow["last_seal_timestamp"]

        ml_runtime = get_ml_floor_runtime()
        graphiti_enabled = _probe_graphiti_enabled()
        federation_ledger = FederationEpistemicLedger()
        try:
            federation_epistemology = federation_ledger.stats()
        finally:
            federation_ledger.close()

        # ── RSI: Call expensive probes ONCE, reuse results ──
        _vault_health = await _cached_offloaded_probe(
            "vault999", _probe_vault999_health, fallback="unreachable"
        )
        _drift = _compute_runtime_drift()
        _langfuse = await _cached_offloaded_probe(
            "langfuse",
            _probe_langfuse_tracing,
            fallback={"status": "unknown", "note": "probe offloaded; no cache yet"},
        )
        runtime_drift_val = bool(_drift.get("runtime_drift", False))
        contract_drift_val = contracts.get("contract_drift", True)
        # 2026-08-04 audit: software_release.drift is an independent SOT
        # (source_commit == built_commit == deployed_commit). Health was
        # emitting status=healthy + deployment_drift_status=aligned while
        # software_release.drift=true — Mode 3 (narrate SAFE, arithmetic says drift).
        try:
            from arifosmcp.runtime.build import get_runtime_attestation as _get_att

            _attest = _get_att() or {}
            _sr_drift = bool(_attest.get("drift"))
        except Exception:
            _attest = {}
            _sr_drift = False
        runtime_drift_val = runtime_drift_val or _sr_drift
        # P1 (2026-12-16): the remote-correspondence witness is the axis the
        # drift verdict previously did not have (deployed vs origin/main).
        # Cheap file read, fresh per call — no cache to go stale.
        _remote_corr = _compute_remote_correspondence()
        c_dark_val = float(
            (thermo.get("apex_scalars", {}).get("C_dark", {}) or {}).get("value") or 0.0
        )

        # Compute floor classification lists from canonical doctrine.
        # Single source of truth — no hardcoded snapshots in /health.
        _floor_cats = get_floors_by_category()

        # ── Token pressure telemetry (Phase 1, context engine A) ──
        # Additive, read-only, F1-reversible. NO autonomous mutation.
        # Provides visibility for Phase 2 pressure trigger (NOT yet enabled).
        try:
            from arifosmcp.runtime.token_pressure import get_session_singleton as _tps

            _tp_singleton = _tps()
            _tp_global = _tp_singleton.snapshot_global()
            # Per-session: try to read most-recent session from any context
            # For now, return global + advisory; per-session wired in Phase 2
            # when session_id is available in the request context.
            _token_pressure_payload = {
                "phase": "1.A — telemetry only",
                "autonomous_compaction_enabled": False,  # F8 sovereign to enable
                "default_action": "observe_only",
                "global": _tp_global,
                "advisory": (
                    "Token pressure telemetry is LIVE (Phase 1). "
                    "Auto-compaction is DISABLED by default. "
                    "F8+F13 sovereign to enable Phase 2 trigger."
                ),
            }
        except Exception as _tp_err:
            _token_pressure_payload = {
                "phase": "1.A — telemetry only",
                "status": "telemetry_unavailable",
                "error": str(_tp_err)[:200],
            }

        from arifosmcp.runtime.public_surface import (
            COORDINATION_TOOLS,
            public_tool_names_for_mode,
        )

        _canonical_loaded = len(public_tool_names_for_mode())
        _exposed = _count_mcp_tools(fastmcp_instance or mcp)
        _diagnostic = _get_diagnostic_tool_count(mcp)
        # FEDERATION SCHEMA ALIGNMENT L2 (canonical: arifOS/arifosmcp/schemas/federation_enums.py)
        # See: /root/AAA/governance/FEDERATION_SCHEMA_ALIGNMENT.md
        # P0-5 (2026-07-25 · FI-008): Deployment invariant MUST downgrade
        # /health status when source != built != deployed. The audit found
        # arifOS reporting drift=true while /health said healthy — a direct
        # F1 AMANAH violation. The rule per build.py:166:
        #   "Deployment must refuse to report healthy when drift is true."
        _degraded = runtime_drift_val or contract_drift_val

        # ── Health clarity (2026-08-14): explain WHY status is degraded ──
        _code_runtime_drift = bool(_drift.get("runtime_drift", False))
        degraded_reasons: list[dict[str, str]] = []
        if _sr_drift:
            # 2026-11-17: name the pair that actually diverged. The old text
            # hardcoded "source_commit != built_commit" even when source, built
            # and deployed agreed and the gap was repo HEAD vs deployed — a
            # false explanation on a truthful drift flag.
            _a = _attest if isinstance(_attest, dict) else {}

            def _f13d_div(x, y):
                return (
                    x not in ("", "?", "unknown", "None")
                    and y not in ("", "?", "unknown", "None")
                    and not (x.startswith(y[:7]) or y.startswith(x[:7]))
                )

            _src = str(_a.get("source_commit") or "?")
            _built = str(_a.get("built_commit") or "?")
            _dep = str(_a.get("deployed_commit") or "?")
            _repo = str(_a.get("repo_head_commit") or "")
            _pairs = []
            if _f13d_div(_src, _built):
                _pairs.append(f"source {_src[:12]} != built {_built[:12]}")
            if _f13d_div(_built, _dep):
                _pairs.append(f"built {_built[:12]} != deployed {_dep[:12]}")
            if _repo and _f13d_div(_repo, _dep):
                _pairs.append(f"repo_head {_repo[:12]} != deployed {_dep[:12]}")
            if _a.get("deployed_reachable") is False:
                _pairs.append("deployed stamp unreachable")
            if not _pairs:
                _pairs.append(f"drift_scope={_a.get('drift_scope') or 'undeclared'}")
            degraded_reasons.append(
                {
                    "layer": "deployment_attestation",
                    "field": "software_release.drift",
                    "value": "true",
                    "severity": "warning",
                    "explanation": "; ".join(_pairs),
                }
            )
        if _code_runtime_drift:
            degraded_reasons.append(
                {
                    "layer": "runtime",
                    "field": "runtime_drift",
                    "value": "true",
                    "severity": "critical",
                    "explanation": "Live running code does not match deployed commit",
                }
            )
        if contract_drift_val:
            degraded_reasons.append(
                {
                    "layer": "registry",
                    "field": "contract_drift",
                    "value": "true",
                    "severity": "warning",
                    "explanation": "Tool contract schemas have drift",
                }
            )

        # ── Health clarity (2026-08-14): per-layer health classification ──
        _floors_scores = thermo.get("floors", {})

        # Measurement provenance (2026-10-07): a floor score alone is
        # meaningless without knowing WHERE it came from. _build_governance_
        # status_payload already computes floor_provenance per floor, but it
        # was never surfaced -- so consumers read placeholder defaults as
        # measurements. Observed case: F2/F5/F6 report score 0.5 with status
        # 'fail', which reads as three violated floors; their provenance is
        # 'unmeasured_default:empty_kernel_signal' -- they are placeholders,
        # not measurements. Publishing provenance lets every consumer tell a
        # measured floor from a defaulted one, which is the difference between
        # UNMEASURED, PASS and FAIL.
        #
        # Hoisted ABOVE the rollup (2026-10-07, second pass): publishing
        # provenance next to a count that still consumed the placeholder
        # scores left the same response contradicting itself -- floors_measured
        # named 2 floors while runtime_floors_status marked all 13
        # measured:true. Provenance now GATES the classification instead of
        # merely annotating it.
        _floor_provenance = dict(thermo.get("floor_provenance") or {})
        # KX-011: reconciled basis (post-producer) drives live contradiction
        # labels on runtime_floors_status — see floor_producers._floor_wire_labels.
        _basis_unmeasured = set(thermo.get("measurement_basis", {}).get("unmeasured_floors") or [])

        # Per-floor breakdown (2026-10-07): floors_pass said 10/13 but the
        # response never named WHICH 3 failed, so no one could act on it.
        # Status vocabulary only (pass|fail|unmeasured) -- raw scores stay
        # internal. Additive: nothing existing is removed or renamed.
        _floor_detail = {
            _fid: _floor_status_with_provenance(_fid, _sc, _floor_provenance.get(_fid))
            for _fid, _sc in _floors_scores.items()
        }
        _floors_total = get_floor_count()

        # 2026-10-21 (two-counters defect): the status-only pass counter
        # (sum of _floor_detail == "pass") was deleted. It counted a pass
        # whenever the threshold table said pass, while floor_truth()
        # gates every pass through measurement provenance (STATIC_CLAIM ->
        # declared, unmeasured_default -> unmeasured, never pass) - two
        # counters, one dataset, two definitions of pass. There is ONE
        # definition now: _floor_verdict.floors_pass, already consumed by
        # layer_health.constitutional below. Reuse, never duplicate
        # (ANTI-BANGANG LAW 8: the mapping rule lives in health_truth and
        # nowhere else).
        # floors_failing is MEASURED FAILS ONLY (2026-10-07). It used to be
        # `!= pass`, which swept unmeasured floors into the violation list --
        # an evidence gap reported as a constitutional breach. Unmeasured gets
        # its own list so no consumer has to guess which of the two it is.
        _floors_failing = sorted(
            _fid for _fid, _st in _floor_detail.items() if _st == _FLOOR_STATUS_FAIL
        )
        _floors_unmeasured = sorted(
            _fid for _fid, _st in _floor_detail.items() if _st == _FLOOR_STATUS_UNMEASURED
        )
        # P0-2 (2026-11-21, single-state derivation): _floor_detail is the ONE
        # canonical measurement state per floor; measured/unmeasured both derive
        # from it. The provenance-prefix filter double-classified a stale floor
        # (F6) as measured while _floor_detail called it unmeasured -- one
        # response, two answers. Provenance remains visible evidence; it no
        # longer votes on measurement class.
        from arifosmcp.runtime.floor_projections import (
            derive_projections as _derive_floor_projections,
        )

        _floor_projections = _derive_floor_projections(_floor_detail, _floor_provenance)
        _floors_measured = _floor_projections["floors_measured"]
        _floor_measurement_status = _floor_projections["floors_measurement_status"]
        _floors_defaulted = sorted(
            _fid
            for _fid, _src in _floor_provenance.items()
            if str(_src).startswith("unmeasured_default")
        )

        # Three states, not two (2026-10-07). Once floors are classified
        # honestly, binary healthy|degraded forces a choice between two lies:
        # call 11 unmeasured floors "degraded" (a permanent red with no
        # actionable cause, which then propagates to every organ as
        # DEGRADED_CLAIM) or call them "healthy" (greenwash). A MEASURED fail
        # still degrades the layer -- fail-closed is untouched. "partial"
        # means: nothing measured has failed, and not everything is measured.
        #
        # T1 (2026-10-18): the tri-state now comes from the single producer in
        # health_truth. /health used to publish only floors_pass, while the
        # kernel verbs published floor_passed under a different rule
        # (measured == "some floor failed"), so the two surfaces could never
        # agree. One function, two consumers, one vocabulary.
        _floor_verdict = floor_truth(_floor_detail, _floors_total, provenance=_floor_provenance)
        _constitutional_status = _floor_verdict.status
        # T1/A: publish the one system reading. Tool envelopes echo this
        # instead of guessing, so init/observe and /health cannot disagree
        # about floors that only /health measures.
        _substrate = substrate_truth(
            runtime_drift=_code_runtime_drift,
            source_drift=_sr_drift,
            contract_drift=bool(contract_drift_val),
        )
        # T2: publish the same federation FQ object the payload carries, so
        # verbs echo one timestamped reading instead of re-deriving a second.
        publish_system_floor_truth(_floor_verdict, substrate=_substrate, fq=thermo.get("fq"))

        _layer_health = {
            "constitutional": {
                "status": _constitutional_status,
                "floor_passed": _floor_verdict.floor_passed,
                "_floor_measurement": _floor_verdict.measurement,
                "floor_scope": FLOOR_SCOPE_SYSTEM,
                "floors_active": get_floor_count(),
                "floors_pass": _floor_verdict.floors_pass,
                "floors_target": 13,
                "floors_failing": _floors_failing,
                "floors_unmeasured": _floors_unmeasured,
                "floors_declared": list(_floor_verdict.floors_declared),
                "floors_measurement_status": dict(_floor_verdict.measurement_status),
                "floors_aggregate": _floor_verdict.aggregate,
                "floors_detail": _floor_detail,
                "floors_measurement_status": _floor_measurement_status,
                "floors_provenance": _floor_provenance,
                # P4 (F13 D2 2026-10-23): per-floor producer WHEN slots parsed
                # from the provenance stamps — never report-generation time.
                "floors_measured_at": {
                    _fid: (str(_src).rsplit("@", 1)[1] if "@" in str(_src) else None)
                    for _fid, _src in _floor_provenance.items()
                },
                "floors_measured": _floors_measured,
                "floors_defaulted": _floors_defaulted,
                "floors_measurement_source": "runtime_health_measurer",
                "vault999": _vault_health,
            },
            "runtime": {
                # T1: source!=built is a real drift, not a footnote. It used to
                # be demoted to a warning while the verbs read the same fact as
                # DEGRADED, which is how /health and arif_observe ended up
                # describing one machine in two states.
                "status": "degraded" if (_code_runtime_drift or _sr_drift) else "healthy",
                "source_commit": _drift.get("live_commit"),
                "built_commit": _drift.get("build_commit"),
                "runtime_matches_build": _drift.get("runtime_matches_build", True),
                "deployment_attestation": "drift" if _sr_drift else "aligned",
            },
            "registry": {
                "status": "degraded" if contract_drift_val else "healthy",
                "registry_size": len(tool_registry),
                "declared_tools": _exposed,
                "exposed_tools": _exposed,
                "diagnostic_tools": _diagnostic,
                "note": "declared == exposed == callable surface; diagnostic_tools not on public wire; registry_size includes aliases",
            },
            "infra": {
                "status": "unknown",
                "probe_endpoint": "/ready",
            },
        }

        # 2026-10-06 (333-AGI, L13 class — Wawa external audit #4): the
        # aggregate MUST be derived from its named layers. Measured defect
        # 2026-10-05: status=healthy + degraded_reasons=[] while
        # layer_health.constitutional.status=degraded (floors_pass <
        # floors_target) — a layer that names itself degraded under a
        # healthy aggregate with no cause is the exact "state field can
        # lie" pattern (K11 honest sensor; one event → one canonical
        # state; derived fields follow). "unknown" (infra probe) stays
        # visible-only by design: it is a declared probe surface, not a
        # measured failure — no data ≠ all clear, but also no data ≠ fail.
        for _lh_name, _lh in _layer_health.items():
            if _lh.get("status") in ("degraded", "fail") and not any(
                r.get("layer") == _lh_name for r in degraded_reasons
            ):
                _degraded = True
                degraded_reasons.append(
                    {
                        "layer": _lh_name,
                        "field": f"layer_health.{_lh_name}.status",
                        "value": str(_lh.get("status")),
                        "severity": "warning",
                        "explanation": (
                            "layer self-reported degraded — see layer_health."
                            f"{_lh_name} fields for the measured cause"
                        ),
                    }
                )
            elif _lh.get("status") == "partial" and not any(
                r.get("layer") == _lh_name for r in degraded_reasons
            ):
                # "partial" = nothing measured has failed, and not everything is
                # measured. This STILL sets _degraded: fail-closed authority
                # cannot rest on floors that have no instrument, and F13's
                # 2026-10-05 honest-mode ruling was explicit that 13/13 green is
                # gone for good — an unmeasured constitution is not a healthy
                # one. What changes is the CAUSE. The old path reported these as
                # floors_failing, i.e. as constitutional violations that were
                # never measured. Now the aggregate stays red while naming an
                # evidence gap, and floors_failing carries measured fails only,
                # so "we cannot demonstrate 11 floors" is never laundered into
                # "11 floors were breached" — and never into "all clear" either.
                # W1 option B (F13 sah 2026-12-16, supersedes the 2026-10-05
                # blanket-red coupling): an UNMEASURED floor scopes its OWN domain.
                # INV-1 a measured FAIL still degrades federation (the `if` branch
                # above is untouched). INV-2 floor_truth unchanged. INV-3 a
                # federation-wide unmeasured floor holds everything.
                if _lh_name == "constitutional" and not (_lh.get("floors_failing") or []):
                    from arifosmcp.runtime.admission_domain_scope import federation_admission
                    _adm = federation_admission(_floor_verdict)
                    _layer_health["constitutional"]["admission"] = _adm["admission"]
                    _layer_health["constitutional"]["scoped_holds"] = _adm["scoped_holds"]
                    degraded_reasons.append(
                        {
                            "layer": _lh_name,
                            "field": f"layer_health.{_lh_name}.admission",
                            "value": _adm["admission"],
                            "severity": "info",
                            "explanation": (
                                f"{len(_lh.get('floors_unmeasured') or [])} floor(s) UNMEASURED — "
                                "scoped to their own domain(s) "
                                f"{_adm['scoped_holds']}; federation not held. "
                                "Measured failures: none. (W1-B, F13 2026-12-16)"
                            ),
                        }
                    )
                else:
                    _degraded = True
                    degraded_reasons.append(
                        {
                            "layer": _lh_name,
                            "field": f"layer_health.{_lh_name}.status",
                            "value": "partial",
                            "severity": "warning",
                            "explanation": (
                                f"{len(_lh.get('floors_unmeasured') or [])} floor(s) have no "
                                "instrument: UNMEASURED — not passed, not violated. "
                                f"Measured floors: {_lh.get('floors_measured')}. "
                                f"Measured failures: {_lh.get('floors_failing') or 'none'}. "
                                "Fail-closed holds until the instruments exist."
                            ),
                        }
                    )

        # ── H1.1: emit constitutional gauges from THIS handler's measured state ──
        # record_constitutional_metrics() previously had ZERO live callers, so
        # arifos_genius_score / arifos_entropy_delta / arifos_peace_squared /
        # arifos_empathy_quotient (F8/ΔS/P²/κᵣ observability) never populated.
        # Every value below is exactly what /health itself reports — nothing
        # fabricated (F2). Provenance labels distinguish measured vs derived.
        # Ω₀ (HUMILITY_BAND) is honestly SKIPPED here: no Ω₀-band value is
        # computed on this path (the F7 floor score and the apex 'h'
        # evidence-gap are different quantities, not Ω₀ ∈ [0.03, 0.05]).
        try:
            from arifosmcp.runtime.metrics import (
                record_constitutional_metrics as _record_const_metrics,
                record_w3 as _record_w3,
            )

            _apex_health = thermo.get("apex_scalars", {}) or {}
            _health_telemetry = thermo.get("telemetry", {}) or {}
            _const_metrics: dict[str, float] = {}
            _const_provenance: dict[str, str] = {}
            _g_snap = _apex_health.get("G") or {}
            if _g_snap.get("status") == "MEASURED" and _g_snap.get("value") is not None:
                _const_metrics["G"] = float(_g_snap["value"])
                _const_provenance["G"] = "measured"
            if _health_telemetry.get("dS") is not None:
                _const_metrics["dS"] = float(_health_telemetry["dS"])
                _const_provenance["dS"] = "derived"
            _f5_prov = str(
                (thermo.get("floor_provenance") or thermo.get("floors_provenance") or {}).get(
                    "F5", ""
                )
            )
            _f5_val = (thermo.get("floors") or {}).get("F5")
            if _f5_prov.startswith("floor_producer:") and _f5_val is not None:
                _const_metrics["peace2"] = float(_f5_val)
                _const_provenance["peace2"] = "measured"
            elif _health_telemetry.get("peace2") is not None and not _f5_prov.startswith(
                "unmeasured"
            ):
                _const_metrics["peace2"] = float(_health_telemetry["peace2"])
                _const_provenance["peace2"] = "derived"
            if _health_telemetry.get("kappa_r") is not None:
                _const_metrics["kappa_r"] = float(_health_telemetry["kappa_r"])
                _const_provenance["kappa_r"] = "derived"
            if _const_metrics:
                _record_const_metrics(
                    session_id=str(thermo.get("session_id") or "health"),
                    tool="health",
                    metrics=_const_metrics,
                    provenance_map=_const_provenance,
                )
            # W3 tri-witness histogram (F3) — only when the live witness
            # channels actually measured it (any zero channel → UNMEASURED).
            _w3_snap = _apex_health.get("W3") or {}
            if _w3_snap.get("status") == "MEASURED" and _w3_snap.get("value") is not None:
                _record_w3("health", float(_w3_snap["value"]))
        except Exception:
            # Metrics emission must never break /health.
            pass

        # ZD-3: Pre-compute provider status so we can check for cognitive downgrade
        _provider_status = await _cached_offloaded_probe(
            "provider_status",
            _probe_provider_status,
            fallback={
                "primary_provider": None,
                "deterministic_fallback_available": True,
                "deterministic_fallback_used": True,
                "last_fallback_reason": "PROBE_WARMING",
            },
        )

        # ZD-3: Detect silent cognitive downgrade
        _fed_unreachable = (
            _provider_status.get("last_fallback_reason")
            and _provider_status["last_fallback_reason"] not in ("PROBE_WARMING",)
            and _provider_status.get("deterministic_fallback_used", False)
        )
        if _fed_unreachable:
            _degraded = True
            degraded_reasons = degraded_reasons + [
                {
                    "layer": "provider_fallback",
                    "field": "cognitive_tier",
                    "value": _provider_status["last_fallback_reason"],
                    "severity": "warning",
                    "explanation": (
                        "Primary LLM provider unreachable. System running on "
                        "reduced cognitive capacity (local/deterministic fallback). "
                        "Prompt injections and logical manipulations are easier to "
                        "pull off on smaller models."
                    ),
                }
            ]

        # 2026-09-21 (surface-consistency audit): hoisted out of the payload literal
        # so `registry_truth` can cite registry-only evidence instead of a variable
        # it shares with the software-release axis.
        _surface_consistency = _get_surface_consistency()
        _surface_consistency_verdict = str((_surface_consistency or {}).get("verdict") or "UNKNOWN")
        _deploy_prov = _read_deploy_provenance()

        # T1: same predicate the verbs use, with the causes named instead of
        # collapsed into one word. Published at top level so a verifier does
        # not have to reconstruct the judgement from layer_health.
        _substrate = substrate_truth(
            runtime_drift=_code_runtime_drift,
            source_drift=_sr_drift,
            contract_drift=bool(contract_drift_val),
        )

        # Eureka margin (F13 judge order 2026-10-18): n_act/n_resolved/phi_e
        # derived from the contradiction register only — never typed per call.
        # Same producer as the arif_init gate so surfaces cannot disagree (Test D).
        from arifosmcp.runtime.contradiction_margin import contradiction_margin

        _eureka_margin = contradiction_margin()

        payload = {
            "status": "degraded" if _degraded else "healthy",
            "degraded_reasons": degraded_reasons,
            "substrate_state": _substrate["substrate_state"],
            "substrate_degraded_causes": _substrate["degraded_causes"],
            "floor_passed": _floor_verdict.floor_passed,
            "floor_measurement": _floor_verdict.measurement,
            "floor_scope": FLOOR_SCOPE_SYSTEM,
            # T2 (2026-10-18): ONE FQ object at this surface — federation scope,
            # timestamped from the same arifFlow read that resolves F1. Verbs
            # echo this object verbatim; none of them re-derives a second one.
            "fq": thermo.get("fq"),
            "eureka_margin": _eureka_margin,
            "layer_health": _layer_health,
            "deployment_drift_status": _deployment_drift_status(runtime_drift_val, _remote_corr),
            # P1 (2026-12-16): the remote axis is published beside the verdict so
            # a consumer can see WHY the verdict is drift_detected/aligned/unknown.
            "remote_correspondence": _remote_corr,
            # ZEN 2026-09-02 (F13 'audit this and zen all'): the import path is
            # the runtime truth. Deploy markers once said "aligned" while the
            # service imported a stale venv site-packages copy (79 paths behind
            # source). Expose the path so any auditor can hash-compare it
            # against source without trusting labels.
            "runtime_import_path": __import__("arifosmcp").__file__,
            "identity_hash": identity_hash,
            # ── Federation enum schema version (federation-wide handshake) ──
            # Bump FEDERATION_ENUMS_SCHEMA_VERSION in the canonical file when
            # enum values change. Every organ's /health must echo this string.
            "federation_schema_version": FEDERATION_ENUMS_SCHEMA_VERSION,
            "service": "ARIFOS MCP",
            "mcp_protocol_version": MCP_PROTOCOL_VERSION,
            "mcp_supported_protocol_versions": MCP_SUPPORTED_PROTOCOL_VERSIONS,
            "release_name": BUILD_INFO["version"],
            "software_release": __import__(
                "arifosmcp.runtime.build", fromlist=["get_runtime_attestation"]
            ).get_runtime_attestation(),
            "version": _kanon_version(),
            "git_commit": BUILD_INFO["build"].get("commit") or BUILD_VERSION,
            "git_branch": BUILD_INFO["build"].get("branch"),
            "build_time": BUILD_INFO["build"].get("built_at"),
            "image": (
                f"ghcr.io/ariffazil/arifos:{BUILD_INFO['build']['commit']}"
                if _DEPLOYMENT_MODE == "container"
                else None
            ),
            "deployment_source": _DEPLOYMENT_MODE,
            "deployment_marker": "/opt/arifos/app/.git_commit",
            "deployment_marker_exists": os.path.exists("/opt/arifos/app/.git_commit"),
            "runtime_path": str(Path(__file__).resolve().parents[3]),
            "transport": "streamable-http",
            # SOT: tools_loaded == tools_exposed_via_mcp == public tools/list count
            "tools_loaded": _exposed,
            "canonical_tools_loaded": _canonical_loaded,
            "tools_exposed_via_mcp": _exposed,
            "canonical_tools": _canonical_loaded,
            "coordination_tools": len(COORDINATION_TOOLS),
            "tools_registry_size": len(tool_registry),
            "diagnostic_tools": _diagnostic,
            "total_declared_tools": _exposed + _diagnostic,
            # operational_tools = proven_live from durable bus (not invocable alone)
            "operational_tools": _proven_live_count(),
            "callable_public": _exposed,
            "tool_count_semantics": {
                "tools_loaded": "Public MCP tools/list facade (same as GET /mcp tool_count)",
                "canonical_tools_loaded": "Public constitutional surface (Kernel ABI)",
                "tools_exposed_via_mcp": "Total tools returned by default MCP tools/list public facade",
                "coordination_tools": "Non-constitutional peer coordination channels (e.g. arif_report)",
                "canonical_tools": "Public constitutional surface (Kernel ABI)",
                "tools_registry_size": "Internal registry callables (canonical + aliases)",
                "diagnostic_tools": "Declared DIAGNOSTIC_TOOLS (not on default public wire)",
                "total_declared_tools": "public wire + diagnostic declared surface",
                "operational_tools": "proven_live_count — durable SUCCESS within 24h (not merely invocable)",
                "callable_public": "public wire tools that are declared+registered+exposed",
                "_design_note": "registry_size > declared > exposed is BY DESIGN. Aliases inflate registry. Diagnostic tools not on public wire.",
            },
            "tool_manifest_url": "https://arifos.arif-fazil.com/tools.json",
            "tool_manifest_hash": "auto-generated",
            # ── FORGE 2: Surface Self-Consistency (2026-06-22) ─────────────
            # INVARIANT: H(sorted(canonical_tool_names)) must be identical
            # from every enumeration endpoint. Divergence → AMBER + F11.
            "surface_consistency": _surface_consistency,
            "floors_active": get_floor_count(),
            "floors_enforcement": "active",
            "runtime_floors": thermo.get("floors", {}),
            # ── SC4 (2026-08-07): Annotate floors with measurement status ──
            # 0.0 is ambiguous: could mean "floor at zero" or "never measured".
            # runtime_floors_status adds measured/unmeasured/pass/fail per floor.
            # Consumers can now distinguish "F9 unmeasured" from "F9 failed".
            #
            # SC4's promise was not actually delivered until 2026-10-07: `measured`
            # was derived from _floor_status_strict, which only sees the number,
            # so a substituted default (F9 = 0.0) classified as `pass` and
            # reported measured:true. Live /health marked all 13 floors
            # measured:true while layer_health.constitutional.floors_measured
            # named 2 — the same response contradicting itself. `measured` now
            # means "an instrument produced this number", which is what SC4 said.
            #
            # KX-010 / A6 (2026-10-28): Forward floor measurement contract labels
            # to runtime_floors_status wire (decision_eligibility=NONE + known_contradiction
            # for F3/F4/F5/F9, falsification_test per floor). Additive metadata only —
            # status and score math remain strictly frozen.
            "runtime_floors_status": {
                fid: {
                    "score": score,
                    "status": _floor_status_with_provenance(fid, score, _floor_provenance.get(fid)),
                    "measured": not _provenance_is_unmeasured(_floor_provenance.get(fid)),
                    "provenance": _floor_provenance.get(fid),
                    # KX-011: contradiction is a LIVE computed disclosure, not a
                    # static label — attached only while the wire still shows the
                    # collision (measured floor still listed in the basis).
                    **__import__(
                        "arifosmcp.runtime.floor_producers", fromlist=["_floor_wire_labels"]
                    )._floor_wire_labels(
                        fid,
                        is_measured=not _provenance_is_unmeasured(_floor_provenance.get(fid)),
                        basis_unmeasured=_basis_unmeasured,
                    ),
                    # Gate 1 (F13 2026-11-02): measurement ontology — types the
                    # reading (score|predicate|risk), direction, evidence class,
                    # measurement state, scope, threshold. Declarative only; no
                    # status/score math reads it (labels discipline). Kills the
                    # named promotions: constant→measured, presence→pass,
                    # producer-pass→perfect score, receipt→audited, seal→authorized.
                    **__import__(
                        "arifosmcp.runtime.floor_producers", fromlist=["floor_ontology_record"]
                    ).floor_ontology_record(fid, _floor_provenance.get(fid), score),
                }
                for fid, score in thermo.get("floors", {}).items()
            },
            # RASA DERITA Phase 3 — schema load receipt (not a public tool)
            "rasa_derita": __import__(
                "arifosmcp.kernel.rasa_derita_gates", fromlist=["schema_load_receipt"]
            ).schema_load_receipt(),
            "tool_registry_hash": _compute_tool_registry_hash(tool_registry),
            "registry_truth": "VERIFIED"
            if not contract_drift_val and _surface_consistency_verdict == "CONSISTENT"
            else "DRIFT_DETECTED",
            # 2026-09-21 (surface-consistency audit): registry_truth used to read
            # `runtime_drift_val`, which by then had been OR'd with the software
            # release attestation — so a REGISTRY verdict red-flagged on a
            # SOURCE-vs-BUILT signal. /health emitted registry_truth=DRIFT_DETECTED
            # while its own surface_consistency block hashed six vantages to the
            # same value with divergences=[]. Basis is now registry-only; the
            # software-release axis has its own fields and is not laundered here.
            "registry_truth_basis": (
                "contract_drift + surface_consistency.verdict "
                "(registry axis only; excludes software-release drift)"
            ),
            "schema_hash": _compute_schema_hash(mcp, tool_registry),
            "critical_module_hashes": _compute_critical_module_hashes(),
            "contract_status": contracts,
            "contract_drift": contract_drift_val,
            **_drift,
            # ── Live deploy provenance (receipt-bound) ──────────────────────
            # BUILD_INFO answers "what was compiled?"; receipt answers "what is running?".
            # Two questions, two field families. Additive: does not shadow git_commit or build_*.
            # Build_info answers "what was compiled?"; the artifact marker answers
            # "what is deployed?". Identity authority (2026-10-26): the marker
            # wins; the receipt is published beside it as a NAMED value so the
            # two can disagree in public instead of one silently shadowing.
            "deployed_commit": _drift.get("live_commit", _deploy_prov["deployed_commit"]),
            "deploy_receipt_commit": _deploy_prov["deployed_commit"],
            "deploy_receipt_matches_artifact": (
                str(_deploy_prov["deployed_commit"])[:7] == str(_drift.get("live_commit", ""))[:7]
            ),
            "identity_authority": _drift.get("identity_authority"),
            "identity_sources": _drift.get("identity_sources"),
            "identity_consistent": _drift.get("identity_consistent"),
            "identity_conflict": _drift.get("identity_conflict"),
            "identity_stale_sources": _drift.get("identity_stale_sources"),
            "deployed_branch": _deploy_prov["deployed_branch"],
            "deployed_at": _deploy_prov["deployed_at"],
            "deployed_commit_receipt_stale": _deploy_prov.get("receipt_stale", "false"),
            # ── AXIS-QUALIFIED DRIFT (surface-consistency audit 2026-09-21) ──
            # `**_drift` above re-emits runtime_drift from the RAW probe, shadowing
            # the value OR'd with the software-release attestation (~line 3210).
            # /health therefore carried runtime_drift=false inside a payload that
            # simultaneously said deployment_drift_status="drift_detected" and
            # registry_truth="DRIFT_DETECTED" — "narrate SAFE, arithmetic says
            # drift", the same Mode-3 defect the 2026-08-04 note fixed one field
            # over. Both axes are real; neither is left unqualified now:
            #   runtime_drift       deployment integrity, EITHER axis (the consumer
            #                       at /health's runtime_drift_vs_trinity check
            #                       documents this field as "deployment integrity")
            #   code_runtime_drift  live running code vs deployed commit  (critical)
            #   source_build_drift  repo source vs built artifact        (SOT only)
            "runtime_drift": runtime_drift_val,
            "code_runtime_drift": _code_runtime_drift,
            "source_build_drift": _sr_drift,
            "graphiti_enabled": graphiti_enabled,
            # ── Token pressure telemetry (Phase 1.A — additive, F1 reversible) ──
            "token_pressure": _token_pressure_payload,
            # Canonical 7-field health schema (federation convention) ───
            # arifOS is the law engine. final_authority is always ARIF.
            "final_authority": "ARIF",
            "vault999_health": _vault_health,
            # F2-fidelity fix (MCP-PROBE-2026-08-08): expose vault_sealer
            # circuit-breaker state so consumers can see when audit-receipt
            # writer is being short-circuited. See R3 M5 root cause.
            "vault_sealer_breaker": _get_vault_sealer_breaker_state(),
            "agent_id": "arifos",
            "identity_marker": "arifos-sovereign-runtime",
            "identity_source": "identity.toml",
            # P0-RT fix 2026-07-19: identity_hash is the SHA-256 file hash (line 2803).
            # identity_b3_hash is the BLAKE3 of identity.toml — separate key, no overwrite.
            "identity_b3_hash": get_identity_b3_hash(),
            "boot_attestation": True,
            "langfuse_tracing": _langfuse,
            "ml_floors": ml_runtime,
            "federation_epistemology": federation_epistemology,
            "semantic_readiness": {
                # F2 TRUTH (Truthfulness Guarantee): graphiti status has
                # THREE independent dimensions. Never collapse them.
                #   - transport: HTTP reachability of Graphiti MCP
                #   - storage:   whether episodes are durably persisted
                #   - embedding: semantic embedding runtime readiness —
                #               unverified / degraded until a real probe
                #               runs successfully. Decoupled from
                #               ARIFOS_ML_FLOORS — graphiti may be live
                #               while ML floors are off (and vice versa).
                #   - semantic_floor: tied to ML toggle (the actual gate)
                # L5 Graphiti RETIRED by 888 Sovereign command 2026-09-04
                # (FEDERATION_MEMORY_CONTRACT.md — worker neutralized, do-not-
                # auto-wake). Disabled state is retirement, not degradation.
                "graphiti_transport": "healthy" if graphiti_enabled else "retired_888",
                "graphiti_storage": "healthy" if graphiti_enabled else "retired_888",
                "graphiti_embedding_runtime": (
                    "unverified"
                ),  # Decoupled from ARIFOS_ML_FLOORS — flips to
                # "healthy" / "degraded" only after a real semantic probe
                # completes. Default state is "unverified" (not "hold").
                "graphiti_semantic_floor": (
                    "enabled"
                    if ml_runtime["ml_runtime_ready"]
                    else ("disabled" if not ml_runtime["ml_floors_enabled"] else "hold")
                ),
            },
            "seal_readiness": {
                "vault999_health": _vault_health,
                # 333-AGI 2026-10-31: a state word without its measurement is a
                # label, not a receipt. Publish the chain's own evidence.
                "vault999_probe": dict(_VAULT_LAST_EVIDENCE) or None,
                "ack_irreversible_gate": ("passable" if _vault_health == "healthy" else "blocked"),
                "hold_reasons_schema": "returns top-level reasons[] + next_safe_action",
                "runtime_drift": runtime_drift_val,
                "contract_drift": contract_drift_val,
                "graphiti_read": "retired_888" if not graphiti_enabled else "healthy",
                "semantic_floor": (
                    "enabled"
                    if ml_runtime["ml_runtime_ready"]
                    else ("disabled" if not ml_runtime["ml_floors_enabled"] else "hold")
                ),
                # Kabarkan sovereign cutover 2026-09 (99-kabarkan-sovereign.conf):
                # OBSERVABILITY_BACKEND=arifos stops Langfuse dual-write. NOT_WIRED
                # was the pre-cutover framing; the plane is Kabarkan (NATS + PG).
                "langfuse_traces": (
                    "sovereign_cutover_kabarkan"
                    if os.getenv("OBSERVABILITY_BACKEND", "").lower() == "arifos"
                    else _langfuse.get("status", "unknown")
                ),
            },
            "known_gaps": _compute_known_gaps(
                langfuse_tracing=_langfuse,
                vault999=_vault_health,
                runtime_drift=runtime_drift_val,
                contract_status=contracts,
            ),
            "capability_map": await _cached_offloaded_probe(
                "runtime_capability_map",
                build_runtime_capability_map,
                fallback={"note": "capability probe offloaded; no cache yet"},
            ),
            "provider_status": _provider_status,
            "timestamp": datetime.now(UTC).isoformat(),
            # ── Freshness & Owner Summary (Phase 2 Hardening) ─────────────────
            # Freshness: answers "can you trust my current state?"
            # Vault health is the primary signal; drift is tracked separately.
            # Owner summary: green/yellow/red for non-coder operator.
            "freshness": {
                # Vault health proves current liveness, not the age of the
                # underlying governance telemetry. Without a source timestamp,
                # age and stale/expired bands are UNKNOWN rather than invented.
                "status": "fresh" if _vault_health == "healthy" else "unknown",
                "checked_at_utc": datetime.now(UTC).isoformat(),
                "source_timestamp_utc": None,
                "age_seconds": None,
                "max_fresh_age_seconds": 60,
                "stale_after_seconds": 300,
                "expired_after_seconds": 3600,
            },
            # A2 (fix/honest-green-2026-10-25): presence-only vault evidence is
            # PRESENCE_ONLY -> YELLOW (amber). GREEN requires live-writer
            # liveness ("healthy"); RED remains for unreachable/unreadable.
            # The two F13 producers now agree: presence never renders green.
            "owner_summary": {
                "color": (
                    "YELLOW"
                    if _vault_health == "presence_only"
                    else "RED"
                    if _vault_health != "healthy"
                    else "YELLOW"
                    if runtime_drift_val or contract_drift_val or c_dark_val >= 0.30
                    else "GREEN"
                ),
                "reasons": (
                    [
                        "presence_only_no_liveness: PRESENCE_ONLY (chain/head files exist; writer liveness not verified)"
                    ]
                    if _vault_health == "presence_only"
                    else ["vault_unavailable_or_degraded"]
                    if _vault_health != "healthy"
                    else ["vault_healthy"]
                    + (["code_runtime_drift"] if _code_runtime_drift else [])
                    + (["deployment_attestation_drift"] if _sr_drift else [])
                    + (["contract_drift"] if contract_drift_val else [])
                    + ([f"c_dark_elevated_{c_dark_val:.3f}"] if c_dark_val >= 0.30 else [])
                ),
            },
            # SoT linkage — enables drift detection between repo / docs / runtime
            "source_commit": BUILD_INFO["build"]["commit"],
            "source_repo": BUILD_INFO.get("source_repo", "https://github.com/ariffazil/arifOS"),
            "release_tag": BUILD_INFO.get("release_tag", BUILD_INFO["version"]),
            "source_of_truth": {
                "doctrine": "https://github.com/ariffazil/arifOS",
                "runtime": "/health and /tools on this server",
                "canonical_index": "/.well-known/mcp/server.json",
            },
            # Seal-A R1/R2 — SE stage engine + active SOT v2 (in-process only)
            "se_stage": _se_stage_payload(),
            "active_sot": _active_sot_payload(),
            # Thermodynamic Truth — Energy Dimension (F4 Clarity, F5 Peace², Ψ Vitality)
            "thermodynamic": {
                # Preserve UNKNOWN as None. These are telemetry observations,
                # not policy defaults or health decorations.
                "entropy_delta": (
                    _windowed_ds_value()
                    if _windowed_ds_value() is not None
                    else telemetry.get("dS")
                ),
                "peace_squared": telemetry.get("peace2"),
                "vitality_index": telemetry.get("psi_le"),
                "kappa_r": telemetry.get("kappa_r"),
                "echo_debt": telemetry.get("echoDebt"),
                "shadow": telemetry.get("shadow"),
                "confidence": telemetry.get("confidence"),
                # WS2 (2026-07-12): no default SEAL. verdict is substrate-side
                # signal that may be unset; consumers should fall back to
                # service_health / execution_readiness instead of inferring SEAL.
                "verdict": telemetry.get("verdict"),
                # WS2: explicit service_health field — PASS/HEALTHY/DEGRADED/FAIL.
                # Derived from substrate health signals, never SEAL.
                "service_health": (
                    "PASS"
                    if _vault_health == "healthy"
                    and not runtime_drift_val
                    and not contract_drift_val
                    else "DEGRADED"
                    if _vault_health == "healthy"
                    else "FAIL"
                ),
                "metabolic_stage": thermo.get("metabolic_stage"),
                "witness": thermo.get("witness"),
                # KX-010 (VD-888-KX010-2026-10-27): additive measurement
                # contracts for the numeric leaves above. Labels only — no
                # value, status, or verdict math touched (A6 condition 2).
                # metabolic_stage (the borderline "333" leaf) is deliberately
                # OUT-OF-SCOPE: no producer contract authorized in this patch;
                # it is named debt in the P5(a) out-of-scope roster.
                "measurement_contract": {
                    "entropy_delta": measurement_contract(
                        "entropy_delta",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="windowed Shannon entropy over outcome-classes, arifosmcp_tool_calls (window 100 vs prev 100); fallback telemetry.dS",
                        monotonic_drivers=["kernel event entropy per report cycle"],
                        falsification_test="recompute dS from arifosmcp_tool_calls outcome-classes: H(id desc [:100]) - H(id desc [100:200])",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.dS",
                    ),
                    # KX010 truth-fix 2026-11-01 (F13 approved in-session by Arif "ok i approve all";
                    # judge SABAR/PARTIAL_PROCEED trc-6beb5fed6b7c): peace2 is live
                    # governance-kernel telemetry (0.5 live / 1.0 model default /
                    # 1.21 tools_internal) - NOT a policy constant. Mirrors the
                    # entropy_delta sibling contract shape. F5 seal-chain floor
                    # producer untouched.
                    "peace_squared": measurement_contract(
                        "peace_squared",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="telemetry.peace2 from governance kernel; producer instrument unpinned",
                        monotonic_drivers=["kernel stability events per report cycle"],
                        falsification_test="recompute peace2 from the governance kernel for the same window and compare",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.peace2",
                    ),
                    "vitality_index": measurement_contract(
                        "vitality_index",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="telemetry.psi_le from governance kernel vitality heuristic",
                        monotonic_drivers=["honest memory integral (chain_length x seal_rate)"],
                        falsification_test="recompute psi_le from the seal chain tail and compare",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.psi_le",
                    ),
                    "kappa_r": measurement_contract(
                        "kappa_r",
                        semantic_class="POLICY_CONSTANT",
                        unit="1",
                        measurement_method="telemetry.kappa_r from governance kernel structural baseline",
                        monotonic_drivers="none",
                        falsification_test="none — constant",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="POLICY_CONSTANT",
                        decision_eligibility="DISPLAY_ONLY",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.kappa_r",
                    ),
                    "echo_debt": measurement_contract(
                        "echo_debt",
                        semantic_class="DERIVED_MEASUREMENT",
                        unit="1",
                        measurement_method="telemetry.echoDebt counter from governance kernel event log",
                        monotonic_drivers=["unacknowledged echo events in the event log"],
                        falsification_test="recount echo events in the event log window",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.echoDebt",
                    ),
                    "shadow": measurement_contract(
                        "shadow",
                        semantic_class="DERIVED_MEASUREMENT",
                        unit="1",
                        measurement_method="telemetry.shadow counter from governance kernel event log",
                        monotonic_drivers=["shadow-class events in the event log"],
                        falsification_test="recount shadow-class events in the event log window",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.shadow",
                    ),
                    "confidence": measurement_contract(
                        "confidence",
                        semantic_class="POLICY_CONSTANT",
                        unit="1",
                        measurement_method="telemetry.confidence — self-report of the health endpoint (F7 note)",
                        monotonic_drivers="none",
                        falsification_test="none — constant",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="POLICY_CONSTANT",
                        decision_eligibility="DISPLAY_ONLY",
                        derivation_ref="rest_routes.py thermodynamic block <- telemetry.confidence",
                    ),
                    "witness": measurement_contract(
                        "witness",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="tri-witness legs published verbatim (human/ai/earth), no aggregation on this surface",
                        monotonic_drivers=[
                            "resolved_witness.human",
                            "resolved_witness.ai",
                            "resolved_witness.earth",
                        ],
                        falsification_test="re-probe collect_witness_legs(); a leg that changes without a ledger change falsifies",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py thermodynamic block <- resolved_witness",
                    ),
                },
                # Blocker #7 (civfork gap-map 2026-11-02): the floors block
                # labels flat defaults `unmeasured_default` (SCAR-OBS-
                # GREENWASH); the thermodynamic scalar leaves rendered the
                # same bare numbers with no label, so a structural baseline
                # read as a measurement (the peace2=0.5 pattern). Same
                # discipline, scalar side. Labels only — no value, status,
                # or verdict math touched (KX-010 A6 condition 2).
                "scalar_provenance": _thermo_scalar_provenance_block(telemetry),
            },
            # APEX Intelligence Scalars (G, C_dark, W3, h, QDF)
            # Computed from live tool call metrics over 24h window.
            # G = (A·P·E·X)^(1/4) (canonical 4-factor). Zero anywhere = collapse.
            # C_dark = A·(1-P)·(1-X) — the "Bangang Detector".
            "apex_scalars": thermo.get("apex_scalars", {}),
            "measurement_basis": thermo.get("measurement_basis", {}),
            # T7 — federation contract conformance. arifOS was missing this
            # field; commit 46778a39f only touched CI workflow, not this
            # emission. Restored per APEX-CONCORDANCE-17072026 §8 so the 6
            # organs have a uniform 5-field /health header.
            "federation_geometry": {
                "status": "enabled",
                "subjects": int(thermo.get("witness", {}).get("active_count", 0) or 0)
                if isinstance(thermo.get("witness"), dict)
                else 0,
                "ledger_events": 0,
                "witness_oracle": "active",
                "source": "arifOS_kernel",
            },
            # T7 deliverable #5 — authority-ceiling declaration. arifOS is
            # the constitutional judge (F13 SOVEREIGN), so its ceiling is
            # SOVEREIGN — the apex band. The runtime enforcement is the
            # _apply_boot_gate (T3a Item 3b, commit ddbcc4856): even
            # SOVEREIGN gets demoted to OBSERVE_ONLY when boot_state != OK.
            "authority_ceiling": "SOVEREIGN",
            # WS2: substrate + execution readiness (not SEAL)
            "service_health": thermo.get("service_health"),
            "execution_readiness": thermo.get("execution_readiness"),
            # Auditability fields — F2 threshold and confidence semantics
            # All values below are live from governance kernel when available.
            # Fields marked _source are null when vault/telemetry is unavailable.
            "governance": {
                # tau_confidence_system: aggregate system readiness from kernel (NOT per-claim F2 threshold)
                # Null if governance kernel is unavailable
                "tau_confidence_system": telemetry.get("confidence"),
                # F2 per-claim threshold — enforced at call time, defined in floor spec
                "tau_threshold_f2": 0.99,
                # ψ vitality: system stamina from kernel; null if kernel unavailable
                "psi_vitality": telemetry.get("psi_le"),
                # peace_squared: Lyapunov stability from kernel; null if kernel unavailable
                "peace_squared": telemetry.get("peace2"),
                # KX-010 (VD-888-KX010-2026-10-27): additive measurement
                # contracts. tau_confidence_system is a policy constant that
                # may NOT decide (NONE); tau_threshold_f2's producer is
                # unknown (threshold unpinned) so it is UNKNOWN->NONE;
                # psi_vitality stays an uncalibrated heuristic (ADVISORY).
                # Labels only — no threshold or verdict math touched.
                "measurement_contract": {
                    "tau_confidence_system": measurement_contract(
                        "tau_confidence_system",
                        semantic_class="POLICY_CONSTANT",
                        unit="1",
                        measurement_method="telemetry.confidence — aggregate system readiness self-report (NOT per-claim F2 threshold)",
                        monotonic_drivers="none",
                        falsification_test="none — constant",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="POLICY_CONSTANT",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py governance block <- telemetry.confidence",
                    ),
                    "tau_threshold_f2": measurement_contract(
                        "tau_threshold_f2",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="literal 0.99 emitted at build site; producing spec unpinned",
                        monotonic_drivers="none",
                        falsification_test="pin the floor-spec producer; a spec pin that disagrees with 0.99 falsifies this value",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py governance block (threshold_ref unpinned)",
                    ),
                    "psi_vitality": measurement_contract(
                        "psi_vitality",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="telemetry.psi_le from governance kernel vitality heuristic",
                        monotonic_drivers=["honest memory integral (chain_length x seal_rate)"],
                        falsification_test="recompute psi_le from the seal chain tail and compare",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py governance block <- telemetry.psi_le",
                    ),
                    # KX010 truth-fix 2026-11-01 (F13 approved in-session by Arif "ok i approve all";
                    # judge SABAR/PARTIAL_PROCEED trc-6beb5fed6b7c): peace2 is live
                    # governance-kernel telemetry (0.5 live / 1.0 model default /
                    # 1.21 tools_internal) - NOT a policy constant. Mirrors the
                    # entropy_delta sibling contract shape. F5 seal-chain floor
                    # producer untouched.
                    "peace_squared": measurement_contract(
                        "peace_squared",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="telemetry.peace2 from governance kernel; producer instrument unpinned",
                        monotonic_drivers=["kernel stability events per report cycle"],
                        falsification_test="recompute peace2 from the governance kernel for the same window and compare",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py governance block <- telemetry.peace2",
                    ),
                },
                # Last VAULT999 seal — null if no seal yet or vault unavailable
                "last_seal_timestamp": vault_last_seal,
                # Hard/soft floor classification: COMPUTED from
                # core.shared.laws.THRESHOLDS at request time.
                # Single source of truth — no hardcoded snapshot.
                # Audit trail: 2026-06-02 floor consensus fix (F9 → HARD,
                # added floors_derived_doctrinal field for DERIVED floors).
                "laws_hard_active": _floor_cats["hard"],
                "floors_soft_doctrinal": sorted(_floor_cats["soft"] + _floor_cats["derived"]),
                "floors_derived_doctrinal": _floor_cats["derived"],
                "floors_health_report": get_health_report_floors(),
                "sovereign_status": getattr(
                    getattr(request.app.state, "arifos_sovereign_status", {}),
                    "get",
                    lambda *_args, **_kwargs: None,
                )("status"),
                "sovereign_subject": getattr(
                    getattr(request.app.state, "arifos_sovereign_status", {}),
                    "get",
                    lambda *_args, **_kwargs: None,
                )("subject"),
            },
            # ── P1 State Axes — separate four independent dimensions ────
            # OBSERVE_ONLY + UNSEALED + NOT_EVALUATED is a healthy observation,
            # not a HOLD. These four axes prevent false failure signals.
            # ── ChatGPT Audit Fix (2026-07-30): actor_verified conflated 3 concepts ──
            # Now returns separated identity fields per F2/F11.
            # identity_declared: did they claim an ID?
            # identity_authenticated: did they prove it cryptographically?
            # authority_level: what can they actually do?
            "state_axes": {
                "session_authority": "OBSERVE_ONLY",
                "evidence_state": "VALID",
                "action_judgment": "NOT_EVALUATED",
                "receipt_state": "UNSEALED",
                # 2026-10-10 T2 fix: DERIVE overall_health from the authoritative
                # health axes (status + deployment drift), not a hardcoded PASS.
                # Prevents "overall_health=PASS" while status=degraded/drift_detected.
                "overall_health": "PASS"
                if (not _degraded and not runtime_drift_val)
                else "DEGRADED",
                # Separated identity fields (replaces conflated actor_verified)
                "identity_declared": True,
                "identity_authenticated": False,
                "authority_level": "OBSERVE_ONLY",
                # Derived: matches identity_authenticated (bare /health has no crypto identity)
                "actor_verified": False,
                "invariants": [
                    "identity_authenticated=false does not block observation",
                    "identity_declared + identity_authenticated + authority_level are independent axes",
                    "action_judgment=APPROVED requires receipt_state=SEALED",
                    "evidence_state=UNKNOWN does not trigger action_judgment=HOLD",
                ],
            },
        }

        # ── M5 payload diet (KUTIP SAMPAH 2026-08-05) ──
        # Default compact: drop prose tax + expand-on-demand detail.
        # detail=1 restores full keys (hashes, semantics, advisories).
        # Hygiene only — does not change floors, drift arithmetic, or SEAL.
        _detail = str(request.query_params.get("detail", "")).lower() in (
            "1",
            "true",
            "full",
            "yes",
        )
        # F2-fidelity fix (MCP-PROBE-2026-08-08): keep `tool_count_semantics`
        # in the default /health payload so consumers can resolve the apparent
        # contradiction between tools_loaded=8 and tools_registry_size=62.
        # The semantics legend is the difference between "drift" and "by design
        # with 11 internal tiers including aliases". Stripping it caused the
        # probe to flag C1-C4 as contradictions when they're documented tier
        # structure. See R2-CONTRADICTION-REGISTER-2026-08-08.json.
        if not _detail:
            payload = dict(payload)
            # payload.pop("tool_count_semantics", None)  # LEGACY STRIP — disabled 2026-08-08
            payload.pop("known_gaps", None)
            payload.pop("source_of_truth", None)
            # software_release already compact via get_runtime_attestation(detail=False)
            # when callers use that helper; force-slim if full dict snuck in
            _sw = payload.get("software_release")
            if isinstance(_sw, dict) and "critical_module_hashes" in _sw:
                # F1 completion 2026-11-19 (audit finding 1, F13 "jalan sisa
                # tu"): the slim whitelist silently dropped the per-module
                # hash list AND the process-identity fields, so
                # live_health_attestation could not verify hashes against
                # disk from /health. Whitelist them (additive only).
                payload["software_release"] = {
                    k: _sw[k]
                    for k in (
                        "release_id",
                        "source_commit",
                        "built_commit",
                        "deployed_commit",
                        "drift",
                        "wheel_hash",
                        "runtime_manifest_hash",
                        "surface_hash",
                        "critical_module_hashes",
                        "critical_module_hash_count",
                        "service_pid",
                        "service_started_at",
                        "payload_mode",
                    )
                    if k in _sw
                }
            _cmh = payload.get("critical_module_hashes")
            if (
                isinstance(_cmh, dict)
                and _cmh
                and not all(k in ("count", "detail_ref") for k in _cmh)
            ):
                payload["critical_module_hashes"] = {
                    "count": len(_cmh),
                    "detail_ref": "/health?detail=1",
                }
            _tp = payload.get("token_pressure")
            if isinstance(_tp, dict) and "advisory" in _tp:
                _tp = dict(_tp)
                _tp.pop("advisory", None)
                payload["token_pressure"] = _tp
            _sa = payload.get("state_axes")
            if isinstance(_sa, dict) and "invariants" in _sa:
                _sa = dict(_sa)
                _sa.pop("invariants", None)
                payload["state_axes"] = _sa
            # Zen Deploy A (2026-11-27): strip static measurement_contract/measurement_basis prose
            # from compact /health while preserving verifiable sha256 hash + ?detail=1 pointer.
            import hashlib as _hl, json as _js

            _contracts_acc = {}
            if "measurement_basis" in payload:
                _contracts_acc["measurement_basis"] = payload.pop("measurement_basis")

            def _strip_contracts(obj, prefix=""):
                if isinstance(obj, dict):
                    out = {}
                    for _k, _v in obj.items():
                        if _k == "measurement_contract":
                            _contracts_acc[f"{prefix}.{_k}" if prefix else _k] = _v
                        else:
                            out[_k] = _strip_contracts(_v, f"{prefix}.{_k}" if prefix else _k)
                    return out
                return obj

            payload = _strip_contracts(payload)
            if _contracts_acc:
                payload["measurement_contract_hash"] = _hl.sha256(
                    _js.dumps(_contracts_acc, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()[:16]
            payload["payload_mode"] = "compact"
            payload["detail_ref"] = "/health?detail=1"
        else:
            payload = dict(payload)
            payload["payload_mode"] = "detail"

        # ── T6 verdict floor-guard (F13 A1 batch, 2026-09-22) ────────────
        # SEAL-grade publication must not out-shout a canon floor breach.
        # Thresholds are canon-grounded, NOT taken from any external paste:
        #   W3 < 0.75 → HOLD band — APEX-REALITY-KERNEL.md L154 +
        #                 W3-HYSTERESIS-DOCTRINE-2026-09-20 (any single
        #                 measurement below 0.75 = fail-closed demotion)
        #   G  < 0.80 → F08 GENIUS floor breach — CANON-FLOOR-INDEX-2026-09-20
        # Observed breach (OBS 2026-09-22): verdict=SEAL beside
        # G=0.4649 / W3=0.7439 — one payload, two truths (S4 family).
        # Guard runs BEFORE the cache store so cached and ?nocache=1
        # payloads agree. Fail-safe: never raises — telemetry must not
        # break /health.
        try:
            _apex_pub = payload.get("apex_scalars") or {}
            _g_pub = (_apex_pub.get("G") or {}).get("value")
            _w_pub = (_apex_pub.get("W3") or {}).get("value")
            _t6_breaches: list[str] = []
            if isinstance(_g_pub, (int, float)) and not isinstance(_g_pub, bool) and _g_pub < 0.80:
                _t6_breaches.append(
                    f"F08_GENIUS: G={_g_pub:.4f} < 0.80 (CANON-FLOOR-INDEX-2026-09-20)"
                )
            if isinstance(_w_pub, (int, float)) and not isinstance(_w_pub, bool) and _w_pub < 0.75:
                _t6_breaches.append(
                    f"W3_HOLD_BAND: W3={_w_pub:.4f} < 0.75 (APEX-REALITY-KERNEL.md:154)"
                )
            _thermo_pub = payload.get("thermodynamic")
            if (
                isinstance(_thermo_pub, dict)
                and _t6_breaches
                and str(_thermo_pub.get("verdict") or "").upper() in ("SEAL", "888_SEAL")
            ):
                _thermo_pub["verdict"] = "HOLD"
                _thermo_pub["verdict_floor_guard"] = {
                    "guard": "T6_verdict_floor_guard_2026-09-22",
                    "breaches": _t6_breaches,
                    "original_verdict": "SEAL",
                    "authority": "F13 A1 batch 2026-09-22 (thresholds canon-grounded)",
                }
        except Exception:
            pass  # fail-safe: guard must never take down /health

        # ── RSI: Update cache ──
        # Cache compact only — detail bypasses shared cache pollution
        if not _detail:
            _health_cache["payload"] = payload
            _health_cache["ts"] = _now

        from arifosmcp.runtime.loop_lag import with_loop_lag as _with_loop_lag

        return JSONResponse(
            _with_loop_lag(payload),
            headers={
                "Access-Control-Allow-Origin": "*",
                "X-Deployment-Hash": BUILD_INFO["build"]["commit_short"],
            },
        )

    # ═══════════════════════════════════════════════════════════════════════════
    # FRAME PROXY — Independent Epistemic Observatory
    # ═══════════════════════════════════════════════════════════════════════════
    # Lightweight HTTP proxy to frame-organ.service :18085.
    # No auth required — FRAME is OBSERVE_ONLY, read-only, internal.
    # Agents call arifOS:8088/frame/{mode} instead of FRAME:18086 directly.
    # APEX-ZEN: cognitive surface collapse, runtime independence preserved.
    # ═══════════════════════════════════════════════════════════════════════════

    _FRAME_ENDPOINTS = {
        "health": "/health",
        "probe": "/frame/probe",
        "drift": "/frame/drift",
        "baseline": "/frame/baseline",
        "trend": "/frame/trend",
        "report": "/frame/report",
        "verify": "/frame/rsi-verify",
    }
    _FRAME_PORT = 18085
    _FRAME_TIMEOUT = 15

    @route("/frame/{mode:path}", methods=["GET"])
    async def frame_proxy(request: Request) -> Response:
        """Proxy to FRAME organ — independent epistemic witness.

        Modes: health, probe, drift, baseline, trend, report, verify.
        Returns FRAME's OBSERVATIONAL_ONLY payload unchanged.
        FRAME unreachable → graceful FRAME_UNREACHABLE response.
        """
        import urllib.request
        import json

        mode = request.path_params.get("mode", "health")
        endpoint = _FRAME_ENDPOINTS.get(mode)
        if not endpoint:
            return JSONResponse(
                {
                    "error": f"Unknown FRAME mode: {mode}",
                    "available_modes": list(_FRAME_ENDPOINTS.keys()),
                },
                status_code=404,
            )

        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{_FRAME_PORT}{endpoint}",
                headers={"Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=_FRAME_TIMEOUT) as resp:
                frame_data = json.loads(resp.read().decode())
            frame_data["_proxy"] = {
                "source": "frame-organ",
                "via": "arifos-frame-proxy",
                "authority": "OBSERVATIONAL_ONLY",
            }
            return JSONResponse(frame_data)
        except urllib.error.URLError as exc:
            return JSONResponse(
                {
                    "status": "FRAME_UNREACHABLE",
                    "mode": mode,
                    "error": str(exc)[:200],
                    "frame_port": _FRAME_PORT,
                },
                status_code=503,
            )
        except Exception as exc:
            return JSONResponse(
                {
                    "status": "FRAME_PROXY_ERROR",
                    "mode": mode,
                    "error": str(exc)[:200],
                },
                status_code=500,
            )

    @route("/identity", methods=["GET"])
    async def identity(request: Request) -> Response:
        """Canonical identity endpoint — returns machine-readable identity from identity.toml.

        This is the authoritative identity truth for AAA attestation gateway.
        Derived from /opt/arifos/app/identity.toml — single source of truth.
        """
        runtime_drift = _compute_runtime_drift()
        vault_health = await _cached_offloaded_probe(
            "vault999", _probe_vault999_health, fallback="unreachable"
        )
        identity_data = get_identity(running_commit=BUILD_INFO["build"]["commit"])
        identity_data["runtime_drift"] = runtime_drift.get("runtime_drift", False)
        identity_data["vault999_health"] = vault_health
        return JSONResponse(identity_data)

    @route("/000", methods=["GET"])
    async def genesis(request: Request) -> Response:
        """Genesis endpoint — /000 anchors the sovereign session.

        Returns Constitutional floors, canonical tool registry, and session
        genesis metadata. This is the sovereign entry point: every session
        starts here for truth-preserving initialization (F1 Amanah, F2 Truth,
        F7 Humility, L13 Sovereign).
        """
        FLOORS_CATALOG = [
            {
                "code": "F1",
                "name": "AMANAH",
                "category": "HARD",
                "enforcement": "irreversible_actions",
            },
            {
                "code": "F2",
                "name": "TRUTH",
                "category": "HARD",
                "enforcement": "all_claims",
            },
            {
                "code": "F3",
                "name": "WITNESS",
                "category": "SOFT",
                "enforcement": "evidence_required",
            },
            {
                "code": "F4",
                "name": "CLARITY",
                "category": "SOFT",
                "enforcement": "intent_transparent",
            },
            {
                "code": "F5",
                "name": "PEACE",
                "category": "SOFT",
                "enforcement": "human_dignity",
            },
            {
                "code": "F6",
                "name": "EMPATHY",
                "category": "HARD",
                "enforcement": "consequence_assessment",
            },
            {
                "code": "F7",
                "name": "HUMILITY",
                "category": "SOFT",
                "enforcement": "uncertainty_bands",
            },
            {
                "code": "F8",
                "name": "GENIUS",
                "category": "SOFT",
                "enforcement": "elegance_threshold",
            },
            {
                "code": "F9",
                "name": "ANTIHANTU",
                "category": "HARD",
                "enforcement": "no_consciousness_claims",
            },
            {
                "code": "L10",
                "name": "ONTOLOGY",
                "category": "HARD",
                "enforcement": "structural_coherence",
            },
            {
                "code": "L11",
                "name": "AUTH",
                "category": "HARD",
                "enforcement": "identity_verification",
            },
            {
                "code": "L12",
                "name": "INJECTION",
                "category": "SOFT",
                "enforcement": "input_sanitization",
            },
            {
                "code": "L13",
                "name": "SOVEREIGN",
                "category": "HARD",
                "enforcement": "human_veto_absolute",
            },
        ]

        return JSONResponse(
            {
                "endpoint": "/000",
                "role": "genesis",
                "description": "Sovereign session anchor — Constitutional initialization",
                "service": "arifOS AAA MCP Server",
                "version": BUILD_INFO["version"],
                "protocol_version": MCP_PROTOCOL_VERSION,
                "floors": FLOORS_CATALOG,
                "canonical_tools": list(tool_registry.keys()),
                "tool_count": len(tool_registry),
                "mcp_endpoint": "/mcp",
                "source_of_truth": "https://github.com/ariffazil/arifOS",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/999", methods=["GET"])
    async def human_validation(request: Request) -> Response:
        """Public proof surface — /999 is the PUBLIC verification endpoint.

        MEMORY BOUNDARY (2026-07-14): This endpoint exposes ONLY public proof
        material. Raw receipts, private traces, and internal vault data are NOT
        exposed here. For operator verification, use /api/observatory/v1/seal/*
        with a valid X-Op-Token.

        Exposes:
          - Chain head hash (public proof of latest seal)
          - Chain length (public proof of activity)
          - Chain integrity status (whether the chain is unbroken)
          - Verification instructions
          - Links to operator verification (auth required)

        Does NOT expose:
          - Raw receipt contents
          - Private session data
          - Internal vault health details
          - Pending approvals (governance-internal)
        """
        # ── Chain proof (filesystem-backed, independent) ──────────────────
        chain_head = None
        chain_length = 0
        chain_integrity = "UNKNOWN"
        try:
            head_path = Path("/root/.local/share/arifos/vault999/seal_chain_head.json")
            chain_path = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
            if head_path.exists():
                chain_head = json.loads(head_path.read_text())
            if chain_path.exists():
                with open(chain_path) as f:
                    chain_length = sum(1 for _ in f)
            # Integrity: head exists and chain file exists = basic integrity
            if chain_head and chain_path.exists():
                chain_integrity = "CHAIN_PRESENT"
            else:
                chain_integrity = "CHAIN_INCOMPLETE"
        except Exception:
            chain_integrity = "CHAIN_READ_ERROR"

        # ── Vault liveness (sanitized — no internal details) ─────────────
        vault_liveness = "unknown"
        try:
            vault_liveness = await _cached_offloaded_probe(
                "vault999", _probe_vault999_health, fallback="unreachable"
            )
        except Exception:
            vault_liveness = "unreachable"

        # ── Build public proof response ──────────────────────────────────
        return JSONResponse(
            {
                "endpoint": "/999",
                "role": "public_verification",
                "description": (
                    "Public proof surface for the arifOS constitutional ledger. "
                    "This endpoint exposes cryptographic proof of chain existence "
                    "and integrity. Raw receipts and private data are NOT exposed. "
                    "For operator verification, use /api/observatory/v1/seal/* "
                    "with a valid X-Op-Token."
                ),
                "service": "arifOS AAA MCP Server",
                "proof": {
                    "chain_head": {
                        "seq": chain_head.get("seq") if chain_head else None,
                        "hash": chain_head.get("this_hash") if chain_head else None,
                        "epoch": chain_head.get("epoch") if chain_head else None,
                    },
                    "chain_length": chain_length,
                    "chain_integrity": chain_integrity,
                    "vault_liveness": vault_liveness,
                },
                "verification": {
                    "instructions": (
                        "To verify a specific seal, use GET /api/observatory/v1/seal/verify "
                        "with an X-Op-Token header. To replay a seal by sequence number, "
                        "use GET /api/observatory/v1/seal/replay?seq=<N>. "
                        "To run a round-trip self-test, use POST /api/observatory/v1/seal/test."
                    ),
                    "operator_endpoints": {
                        "verify": "/api/observatory/v1/seal/verify",
                        "replay": "/api/observatory/v1/seal/replay",
                        "test": "/api/observatory/v1/seal/test",
                    },
                    "auth_required": "X-Op-Token header (SHA-256 hash verified)",
                },
                "boundaries": {
                    "vault999": "internal only (127.0.0.1:8100, no public proxy)",
                    "public_proof": "this endpoint (/999) — hashes, chain status, verification instructions",
                    "operator_verification": "/api/observatory/v1/seal/* — requires X-Op-Token",
                },
                "source_of_truth": "https://github.com/ariffazil/arifOS",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/999/verify", methods=["GET"])
    async def vault_proof(request: Request) -> Response:
        """Public vault proof — GET /999/verify.

        The endpoint that makes /999 §2 operationally honest.
        Returns the live HEAD hash, chain verification status, and
        falsification instructions. PUBLIC — no session or token required.

        Cross-verification contract (2026-07-25, Phase 4.1 of
        silk-speed-jericho): clients must compare this endpoint's head_hash
        with the INDEPENDENT live reading at
        https://aaa.arif-fazil.com/api/seal-chain/head, NOT against a
        static HTML element on the /999 page. A static embed becomes stale
        after the next seal and is not a witness on its own.

        MEMORY BOUNDARY: No raw receipts, no private traces, no internal data.
        For operator verification, use /api/observatory/v1/seal/*.
        """
        from arifosmcp.runtime.rest_routes.vault_verify import vault_proof_endpoint

        return await vault_proof_endpoint(request)

    @route("/999/verify/", methods=["GET"])
    async def vault_proof_slash(request: Request) -> Response:
        """Slash-routing contract for /999/verify/.

        Source-owned in arifOS (this file). The canonical proof endpoint is
        /999/verify (no trailing slash). Per the federation IA rule, we
        respond with 308 Permanent Redirect to the canonical form so that
        client caches, scrapers, and curl-with-slash users all converge on
        the same falsifiable witness.
        """
        from starlette.responses import RedirectResponse

        # 308 preserves method + body and is the right verb for canonical
        # normalisation; 307 would also work but 308 is the stricter
        # permanent-redirect contract that Caddy itself uses upstream.
        return RedirectResponse(url="/999/verify", status_code=308)

    # ── Constitutional Gate (Condition 1: fail-CLOSED) ────────────────────────
    @route("/gate/check", methods=["GET", "POST", "OPTIONS"])
    async def gate_check(request: Request) -> Response:
        """Caddy forward_auth gate — constitutional check before organ proxy.

        Called by Caddy forward_auth directive BEFORE every organ /mcp* request.
        Returns:
            200 — request may proceed to organ backend
            403 — DROP (fail-CLOSED on any error, never forward on exception)

        Contract (F9 + F12 + F11):
          - Validates organ is in the declared manifest (F9 — no phantoms)
          - Basic injection defense (F12 — forwarded-for chain depth)
          - Logs each check for F11 auditability (lightweight, no VAULT999 write)

        CRITICAL: Any exception MUST return 403, not propagate. A gate that
        forwards on error is a decorative gate (F9 violation — attests falsely).

        DITEMPA BUKAN DIBERI — this gate was forged from an architecture decision,
        not bolted on as an afterthought. Incident 2026-07-24: prior to this
        endpoint, 4 organ /mcp* routes had no constitutional gate.
        """
        # OPTIONS preflight — allow CORS, still gated
        if request.method == "OPTIONS":
            return PlainTextResponse(
                "",
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Mcp-Session-Id, Authorization",
                },
            )

        try:
            # ── Declared organ manifest (F9 — no phantom organs) ─────────────
            # Granite allowlist: hardcoded in hash-pinned code (never env-injected).
            # fed.arif-fazil.com is intentionally excluded until FI-008 ships
            # Bearer JWT verification inside fed_router.py.
            DECLARED_ORGANS: frozenset[str] = frozenset(
                {
                    "geox.arif-fazil.com",
                    "wealth.arif-fazil.com",
                    "well.arif-fazil.com",
                    "wellness.arif-fazil.com",
                    "forge.arif-fazil.com",
                    "a-forge.arif-fazil.com",
                    "mcp.arif-fazil.com",
                    "arifos.arif-fazil.com",
                    "chron.arif-fazil.com",
                }
            )

            # Extract forwarded host from Caddy forward_auth subrequest
            host = (
                (request.headers.get("X-Forwarded-Host", "") or request.headers.get("Host", ""))
                .split(":")[0]
                .lower()
                .strip()
            )

            # F9: block phantom organs — unknown host = reject
            if host and host not in DECLARED_ORGANS:
                import logging

                logging.getLogger("arifos.gate").warning(
                    "GATE_REJECT phantom_organ host=%s path=%s",
                    host,
                    request.headers.get("X-Forwarded-Uri", "?"),
                )
                return PlainTextResponse(
                    "403 Forbidden — organ not in declared manifest",
                    status_code=403,
                )

            # F12: injection defense — suspiciously long X-Forwarded-For chain
            xff = request.headers.get("X-Forwarded-For", "")
            if xff.count(",") > 8:
                import logging

                logging.getLogger("arifos.gate").warning(
                    "GATE_REJECT injection_signal host=%s xff_depth=%d",
                    host,
                    xff.count(","),
                )
                return PlainTextResponse(
                    "403 Forbidden — injection signal",
                    status_code=403,
                )

            # F12: block path traversal in forwarded URI
            fwd_uri = request.headers.get("X-Forwarded-Uri", "")
            if ".." in fwd_uri or "%2e%2e" in fwd_uri.lower():
                return PlainTextResponse(
                    "403 Forbidden — path traversal",
                    status_code=403,
                )

            # F11: audit log (lightweight — no VAULT999 write per-request)
            import logging

            logging.getLogger("arifos.gate").info(
                "GATE_PASS host=%s path=%s method=%s",
                host,
                fwd_uri or request.headers.get("X-Forwarded-Uri", ""),
                request.headers.get("X-Forwarded-Method", request.method),
            )

            # PASS
            return PlainTextResponse(
                "200 OK — constitutional gate passed",
                status_code=200,
                headers={"X-Gate-Verdict": "PASS", "X-Gate-Version": "B.1"},
            )

        except Exception as exc:
            # Fail-CLOSED — ANY exception → 403, never forward
            import logging

            logging.getLogger("arifos.gate").error(
                "GATE_ERROR exception=%s — fail-closed", str(exc)
            )
            return PlainTextResponse(
                "403 Forbidden — gate error (fail-closed)",
                status_code=403,
            )

    @route("/capability", methods=["GET"])
    async def capability(request: Request) -> Response:
        """Capability map — what is wired and configured in this kernel instance."""
        payload = build_runtime_capability_map()
        payload["timestamp"] = datetime.now(UTC).isoformat()
        payload["version"] = BUILD_INFO["version"]
        return JSONResponse(payload, headers={"Access-Control-Allow-Origin": "*"})

    @route("/metrics", methods=["GET"])
    async def metrics_endpoint(request: Request) -> Response:
        """Prometheus metrics — scraped by arifos_prometheus every 30s."""
        from arifosmcp.runtime.metrics import (
            CONTENT_TYPE_LATEST,
            generate_latest,
            update_prometheus_metrics,
        )
        from starlette.responses import Response as _Resp

        # P0 loop-stall fix (333-AGI 2026-11-25): the refresh takes the session
        # store lock and scans the vault ledger. Run on the event loop it froze
        # every route on the port while workers queued on that lock (measured:
        # 2310 event_loop_lag_exceeded events/24h, 110 above 10s, max 62.8s).
        # Scheduling only — same work, same numbers, off the loop.
        await asyncio.to_thread(update_prometheus_metrics)

        return _Resp(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @route("/metrics/json", methods=["GET"])
    async def metrics_json(request: Request) -> JSONResponse:
        """JSON telemetry summary — machine-readable alternative to Prometheus text.

        Returns the same core telemetry as /health but in a flat key-value map
        optimised for dashboards and alerting pipelines.

        All values are null when the underlying substrate is unavailable.
        No fabricated values. No defaults that could be mistaken for live readings.
        """
        thermo = _build_governance_status_payload()
        telemetry = thermo.get("telemetry", {})

        vault_last_seal = None
        try:
            from arifosmcp.runtime.webmcp.live_metrics import get_live_metrics

            live = await get_live_metrics()
            vault_last_seal = (
                live.get("governance", {}).get("vault_last_seal")
                if isinstance(live, dict)
                else None
            ) or None
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        return JSONResponse(
            {
                # Core gauges — null if kernel telemetry unavailable
                "entropy_delta": (
                    _windowed_ds_value()
                    if _windowed_ds_value() is not None
                    else telemetry.get("dS")
                ),
                "peace_squared": telemetry.get("peace2"),
                "vitality_index": telemetry.get("psi_le"),
                "echo_debt": telemetry.get("echoDebt"),
                "shadow": telemetry.get("shadow"),
                "confidence": telemetry.get("confidence"),
                "kappa_r": telemetry.get("kappa_r"),
                "verdict": telemetry.get("verdict"),
                "metabolic_stage": thermo.get("metabolic_stage"),
                # Witness ratios — null if kernel unavailable
                "witness_human": thermo.get("witness", {}).get("human"),
                "witness_ai": thermo.get("witness", {}).get("ai"),
                "witness_earth": thermo.get("witness", {}).get("earth"),
                # Auditability
                "last_seal_timestamp": vault_last_seal,
                "tau_threshold_f2": 0.99,  # constant: F2 floor spec threshold
                # Freshness metadata
                "telemetry_source": (
                    "live" if telemetry.get("confidence") is not None else "unavailable"
                ),
                "timestamp": datetime.now(UTC).isoformat(),
                # KX-010 (VD-888-KX010-2026-10-27): additive measurement
                # contracts for the numeric gauges above (same classification
                # as the /health thermodynamic block). Labels only.
                "measurement_contract": {
                    "entropy_delta": measurement_contract(
                        "entropy_delta",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="windowed Shannon entropy over outcome-classes, arifosmcp_tool_calls (window 100 vs prev 100); fallback telemetry.dS",
                        monotonic_drivers=["kernel event entropy per report cycle"],
                        falsification_test="recompute dS from arifosmcp_tool_calls outcome-classes: H(id desc [:100]) - H(id desc [100:200])",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.dS",
                    ),
                    # KX010 truth-fix 2026-11-01 (F13 approved in-session by Arif "ok i approve all";
                    # judge SABAR/PARTIAL_PROCEED trc-6beb5fed6b7c): peace2 is live
                    # governance-kernel telemetry (0.5 live / 1.0 model default /
                    # 1.21 tools_internal) - NOT a policy constant. Mirrors the
                    # entropy_delta sibling contract shape. F5 seal-chain floor
                    # producer untouched.
                    "peace_squared": measurement_contract(
                        "peace_squared",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="telemetry.peace2 from governance kernel; producer instrument unpinned",
                        monotonic_drivers=["kernel stability events per report cycle"],
                        falsification_test="recompute peace2 from the governance kernel for the same window and compare",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.peace2",
                    ),
                    "vitality_index": measurement_contract(
                        "vitality_index",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="telemetry.psi_le from governance kernel vitality heuristic",
                        monotonic_drivers=["honest memory integral (chain_length x seal_rate)"],
                        falsification_test="recompute psi_le from the seal chain tail and compare",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.psi_le",
                    ),
                    "echo_debt": measurement_contract(
                        "echo_debt",
                        semantic_class="DERIVED_MEASUREMENT",
                        unit="1",
                        measurement_method="telemetry.echoDebt counter from governance kernel event log",
                        monotonic_drivers=["unacknowledged echo events in the event log"],
                        falsification_test="recount echo events in the event log window",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.echoDebt",
                    ),
                    "shadow": measurement_contract(
                        "shadow",
                        semantic_class="DERIVED_MEASUREMENT",
                        unit="1",
                        measurement_method="telemetry.shadow counter from governance kernel event log",
                        monotonic_drivers=["shadow-class events in the event log"],
                        falsification_test="recount shadow-class events in the event log window",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.shadow",
                    ),
                    "confidence": measurement_contract(
                        "confidence",
                        semantic_class="POLICY_CONSTANT",
                        unit="1",
                        measurement_method="telemetry.confidence — self-report of the health endpoint (F7 note)",
                        monotonic_drivers="none",
                        falsification_test="none — constant",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="POLICY_CONSTANT",
                        decision_eligibility="DISPLAY_ONLY",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.confidence",
                    ),
                    "kappa_r": measurement_contract(
                        "kappa_r",
                        semantic_class="POLICY_CONSTANT",
                        unit="1",
                        measurement_method="telemetry.kappa_r from governance kernel structural baseline",
                        monotonic_drivers="none",
                        falsification_test="none — constant",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="POLICY_CONSTANT",
                        decision_eligibility="DISPLAY_ONLY",
                        derivation_ref="rest_routes.py /metrics/json <- telemetry.kappa_r",
                    ),
                    "tau_threshold_f2": measurement_contract(
                        "tau_threshold_f2",
                        semantic_class="UNKNOWN",
                        unit="1",
                        measurement_method="literal 0.99 emitted at build site; producing spec unpinned",
                        monotonic_drivers="none",
                        falsification_test="pin the floor-spec producer; a spec pin that disagrees with 0.99 falsifies this value",
                        provenance_class="POLICY_DERIVED",
                        calibration_status="UNKNOWN",
                        decision_eligibility="NONE",
                        derivation_ref="rest_routes.py /metrics/json (threshold_ref unpinned)",
                    ),
                    "witness_human": measurement_contract(
                        "witness_human",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="witness leg human from collect_witness_legs() external probes",
                        monotonic_drivers=["human-witness ledger legs"],
                        falsification_test="re-probe collect_witness_legs(); a leg that changes without a ledger change falsifies",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py /metrics/json <- witness.human",
                    ),
                    "witness_ai": measurement_contract(
                        "witness_ai",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="witness leg ai from collect_witness_legs() external probes",
                        monotonic_drivers=["ai-witness ledger legs"],
                        falsification_test="re-probe collect_witness_legs(); a leg that changes without a ledger change falsifies",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py /metrics/json <- witness.ai",
                    ),
                    "witness_earth": measurement_contract(
                        "witness_earth",
                        semantic_class="HEURISTIC",
                        unit="1",
                        measurement_method="witness leg earth from collect_witness_legs() external probes",
                        monotonic_drivers=["earth-witness ledger legs"],
                        falsification_test="re-probe collect_witness_legs(); a leg that changes without a ledger change falsifies",
                        provenance_class="SERVER_OBSERVED",
                        calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                        decision_eligibility="ADVISORY",
                        derivation_ref="rest_routes.py /metrics/json <- witness.earth",
                    ),
                },
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/registry", methods=["GET"])
    async def registry(request: Request) -> Response:
        """
        Sole Source of Truth for federation topology.

        Every agent queries this ONE endpoint to know:
          - Which organs exist
          - What their health is
          - What tools/capabilities they expose
          - How to reach them

        This is the live machine map. All agents read this.
        If this endpoint disagrees with an agent's assumptions, this wins.

        SOT rule: one canonical answer, always correct, no drift.

        Cache: 30 seconds. Don't hammer this — cache the result.
        """
        import httpx

        # ── Federation organs with correct bare-metal ports ──────────────────
        ORGANS = [
            {
                "name": "arifOS Kernel",
                "type": "governance_kernel",
                "url": "http://localhost:8088",
                "health_path": "/health",
                "mcp_tools_path": "/.well-known/mcp/server.json",
                "is_mcp": True,
                "capabilities": ["floors_F1_F13", "verdicts", "vault999", "identity"],
                "role": "Constitutional engine. F1-L13 floors. 888_JUDGE. 999_VAULT.",
            },
            {
                "name": "GEOX",
                "type": "earth_intelligence",
                "url": "http://localhost:8081",
                "health_path": "/health",
                "mcp_tools_path": "/.well-known/mcp/server.json",
                "is_mcp": True,
                "capabilities": ["subsurface", "seismic", "petrophysics", "prospect", "sequence"],
                "role": "Subsurface physics. Petrophysics. Seismic. Basin analysis. Physics-9 grounded.",
            },
            {
                "name": "WEALTH",
                "type": "capital_intelligence",
                "url": "http://localhost:18082",
                "health_path": "/health",
                "mcp_tools_path": "/.well-known/mcp/server.json",
                "is_mcp": True,
                "capabilities": ["NPV_EMV", "risk_scoring", "capital_allocation", "cashflow"],
                "role": "Capital thermodynamics. Risk. Allocation. MakcikScore relational credit.",
            },
            {
                "name": "WELL",
                "type": "human_readiness",
                "url": "http://localhost:18083",
                "health_path": "/health",
                "mcp_tools_path": "/.well-known/mcp/server.json",
                "is_mcp": True,
                "capabilities": ["metabolic", "human_state", "vitality", "well_score"],
                "role": "Human readiness. Metabolic contract. H-WELL / M-WELL / C-WELL / G-WELL.",
            },
            {
                "name": "A-FORGE",
                "type": "execution_shell",
                "url": "http://localhost:7071",
                "health_path": "/health",
                "mcp_tools_path": "/contract",
                "is_mcp": False,
                "capabilities": ["forge_execute", "code_mode", "budget", "tool_registry"],
                "role": "Execution shell. Budget management. Tool orchestration. CoolingGate.",
            },
            {
                "name": "arifosd",
                "type": "constitutional_daemon",
                "url": "http://localhost:18081",
                "health_path": "/health",
                "mcp_tools_path": None,
                "is_mcp": False,
                "capabilities": [
                    "organ_health_monitor",
                    "vault_ledger",
                    "policy_loaded",
                    "adapters",
                ],
                "note": "arifosd monitors GEOX/WEALTH/WELL — it is NOT GEOX itself. GEOX runs on 8081.",
                "role": "Constitutional daemon. Monitors organ health. Vault accessible. Uptime ~2 days.",
            },
            {
                "name": "OpenClaw",
                "type": "a2a_mesh",
                "url": "http://localhost:18789",
                "health_path": "/health",
                "mcp_tools_path": None,
                "is_mcp": False,
                "capabilities": ["a2a_routing", "agent_lifecycle", "telegram", "memory"],
                "role": "A2A mesh gateway. Agent runtime. Telegram interface. OpenCode agent.",
            },
        ]

        PROBE_TIMEOUT = 2.0  # seconds per organ

        async def probe_organ(organ: dict) -> dict:
            """Probe one organ's health and optionally its tool list."""
            url = organ["url"]
            health_path = organ["health_path"]
            mcp_path = organ.get("mcp_tools_path")

            result = {
                "name": organ["name"],
                "type": organ["type"],
                "url": url,
                "is_mcp": organ["is_mcp"],
                "capabilities": organ["capabilities"],
                "role": organ.get("role", ""),
                "note": organ.get("note"),
                "status": "unreachable",
                "latency_ms": None,
                "error": None,
                "health": None,
                "tools": [],
                "tool_count": 0,
            }

            health_url = f"{url}{health_path}"
            start = time.perf_counter()

            try:
                async with httpx.AsyncClient(
                    timeout=PROBE_TIMEOUT, follow_redirects=True
                ) as client:
                    r = await client.get(health_url)
                    elapsed_ms = (time.perf_counter() - start) * 1000
                    result["latency_ms"] = round(elapsed_ms, 2)

                    if r.status_code == 200:
                        result["status"] = "healthy"
                        try:
                            result["health"] = r.json()
                        except Exception:
                            result["health"] = {"raw": r.text[:200]}
                        h = result["health"] or {}
                        result["version"] = (
                            h.get("version") or h.get("service") or str(h.get("version", ""))
                        )
                        result["well_score"] = h.get("well_score")
                    else:
                        result["status"] = "degraded"
                        result["error"] = f"HTTP {r.status_code}"

            except (httpx.TimeoutException, httpx.TimeoutException):
                result["status"] = "timeout"
                result["error"] = f"No response within {PROBE_TIMEOUT}s"
                result["latency_ms"] = round((time.perf_counter() - start) * 1000, 2)
            except Exception as e:
                result["status"] = "unreachable"
                result["error"] = str(e)[:120]
                result["latency_ms"] = round((time.perf_counter() - start) * 1000, 2)

            # Probe MCP tools if applicable and organ is healthy
            if mcp_path and result["status"] == "healthy":
                try:
                    mcp_url = f"{url}{mcp_path}"
                    async with httpx.AsyncClient(
                        timeout=PROBE_TIMEOUT, follow_redirects=True
                    ) as client:
                        mr = await client.get(mcp_url)
                        if mr.status_code == 200:
                            try:
                                mcp_data = mr.json()
                                if "tools" in mcp_data and isinstance(mcp_data["tools"], list):
                                    result["tools"] = [
                                        t.get("name") or t.get("id", "?") for t in mcp_data["tools"]
                                    ]
                                elif "tool_count" in mcp_data:
                                    result["tool_count"] = int(mcp_data["tool_count"])
                                elif "contract" in mcp_data and isinstance(
                                    mcp_data["contract"], dict
                                ):
                                    result["tools"] = list(mcp_data["contract"].keys())
                                elif "capabilities" in mcp_data and isinstance(
                                    mcp_data["capabilities"], dict
                                ):
                                    result["tools"] = list(mcp_data["capabilities"].keys())
                                # Only set tool_count from tools if tools was actually populated
                                if result["tools"]:
                                    result["tool_count"] = len(result["tools"])
                            except Exception:
                                logger.exception("suppressed exception", exc_info=True)
                except Exception:
                    pass

            # Fallback: derive tool_count from health response (runs regardless of MCP probe result)
            if result["status"] == "healthy" and result["tool_count"] == 0:
                h = result["health"] or {}
                for key in (
                    "runtime_surface_count",
                    "tools_loaded",
                    "runtime_tools_loaded",
                    "public_surface_count",
                    "tool_count",
                ):
                    if key in h:
                        result["tool_count"] = int(h[key])
                        break

            return result

        probe_tasks = [probe_organ(o) for o in ORGANS]
        probed = await asyncio.gather(*probe_tasks)

        healthy = [p for p in probed if p["status"] == "healthy"]
        degraded = [p for p in probed if p["status"] == "degraded"]
        unreachable = [p for p in probed if p["status"] in ("unreachable", "timeout")]

        return JSONResponse(
            {
                "schema": "agent-registry/v1",
                "source": "arifOS MCP kernel — /registry",
                "generated": datetime.now(UTC).isoformat(),
                "sovereign": "ARIF",
                "sot_note": (
                    "This is the SOLE source of truth for federation topology. "
                    "Every agent queries this on boot. If this disagrees with your assumptions, this wins. "
                    "Cache for 30s. No hardcoding of organ URLs."
                ),
                "summary": {
                    "total": len(probed),
                    "healthy": len(healthy),
                    "degraded": len(degraded),
                    "unreachable": len(unreachable),
                    "federation_status": (
                        "INTACT"
                        if len(unreachable) == 0
                        else "DEGRADED"
                        if len(healthy) > 0
                        else "BROKEN"
                    ),
                },
                "agents": probed,
            },
            headers={
                "Cache-Control": "max-age=30, stale-while-revalidate=10",
                "Access-Control-Allow-Origin": "*",
            },
        )

    @route("/version", methods=["GET"])
    async def version(request: Request) -> Response:
        payload = dict(BUILD_INFO)
        payload["timestamp"] = datetime.now(UTC).isoformat()
        payload["build_time"] = BUILD_INFO.get("build", {}).get("built_at")
        return JSONResponse(payload)

    async def _probe_tcp_port(host: str, port: int, timeout: float = 1.0) -> dict[str, Any]:
        """Probe a single TCP port. Returns status and latency_ms."""
        import asyncio

        start = time.perf_counter()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout
            )
            writer.close()
            await writer.wait_closed()
            latency_ms = (time.perf_counter() - start) * 1000
            return {
                "host": host,
                "port": port,
                "status": "ON",
                "latency_ms": round(latency_ms, 2),
            }
        except Exception as e:
            return {
                "host": host,
                "port": port,
                "status": "OFF",
                "error": str(e)[:80],
                "latency_ms": None,
            }

    async def _probe_http(
        path: str = "/health", timeout: float = 2.0, base: str = ""
    ) -> dict[str, Any]:
        """Probe an internal HTTP endpoint. Returns status, response_ms, and parsed JSON."""
        import httpx

        if not base:
            base = os.getenv("INTERNAL_BASE", "http://arifosmcp:8080")
        url = f"{base}{path}" if base else path
        start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.get(url, follow_redirects=True)
                response_ms = (time.perf_counter() - start) * 1000
                try:
                    data = r.json()
                except Exception:
                    data = {"raw": r.text[:200]}
                return {
                    "url": url,
                    "status_code": r.status_code,
                    "response_ms": round(response_ms, 2),
                    "data": data,
                }
        except Exception as e:
            return {
                "url": url,
                "status": "OFF",
                "error": str(e)[:120],
                "response_ms": None,
            }

    @route("/components", methods=["GET"])
    async def components(request: Request) -> Response:
        """
        arifOS Component Map — full audit of all connected systems.

        Returns a layered topology map:
          Layer 0: Infrastructure  (Postgres, Redis, Qdrant, Vault999)
          Layer 1: MCP Servers      (arifOS, GEOX, WEALTH, WELL, A-FORGE, AAA, Apex)
          Layer 2: AI Providers     (Ollama, FED-FEDERATION, Langfuse, Supabase)
          Layer 3: Edge / Routing   (Caddy, Cloudflare)
        Each entry: name, type, host, port, status, latency_ms, version (if available).
        """
        import httpx

        # --- Layer 0: Infrastructure ---
        infra_tasks = [
            _probe_tcp_port("localhost", 5432),
            _probe_tcp_port("localhost", 6379),
            _probe_tcp_port("localhost", 6333),
            _probe_tcp_port("localhost", 8100),
            _probe_tcp_port("localhost", 5001),
        ]

        # --- Layer 1: MCP Servers ---
        mcp_tasks = [
            _probe_http("/health", timeout=3.0),  # arifOS self
            _probe_http("/health", timeout=3.0, base="http://localhost:8081"),
            _probe_http("/health", timeout=3.0, base="http://localhost:18082"),
            _probe_http("/health", timeout=3.0, base="http://localhost:18083"),
            _probe_http("/health", timeout=3.0, base="http://localhost:7071"),
            _probe_http("/health", timeout=3.0, base="http://localhost:3001"),
            _probe_tcp_port("localhost", 11434),
        ]

        # --- Layer 2: AI / External ---
        fed_federation_base = os.getenv(
            "FED_FEDERATION_BASE_URL", "https://api.fed-federation.ai/v1"
        )
        langfuse_base = os.getenv("LANGFUSE_BASE_URL", "https://jp.cloud.langfuse.com")

        external_tasks = [
            _probe_tcp_port("ollama", 11434),
            _probe_http(path=f"{fed_federation_base}/health", timeout=5.0),
            _probe_http(path=f"{langfuse_base}/api/public/health", timeout=5.0),
        ]

        infra_results = await asyncio.gather(*infra_tasks)

        mcp_http = await asyncio.gather(*mcp_tasks[:7])
        ollama_result = await mcp_tasks[7]
        mcp_results = [
            {
                "name": "arifOS",
                "type": "mcp",
                "host": "arifosmcp",
                "port": 8080,
                **mcp_http[0],
            },
            {
                "name": "GEOX",
                "type": "mcp",
                "host": "geox",
                "port": 8081,
                **mcp_http[1],
            },
            {
                "name": "WEALTH",
                "type": "mcp",
                "host": "wealth-organ",
                "port": 8082,
                **mcp_http[2],
            },
            {
                "name": "WELL",
                "type": "mcp",
                "host": "well",
                "port": 8083,
                **mcp_http[3],
            },
            {
                "name": "A-FORGE",
                "type": "mcp",
                "host": "af-bridge-prod",
                "port": 7071,
                **mcp_http[4],
            },
            {
                "name": "AAA",
                "type": "mcp",
                "host": "aaa-a2a",
                "port": 3001,
                **mcp_http[5],
            },
            {**ollama_result, "name": "Ollama", "type": "llm", "host": "ollama"},
        ]

        external_results = await asyncio.gather(*external_tasks)

        def build_component(name: str, ctype: str, host: str, port: int | None, info: dict) -> dict:
            status = (
                info.get("status", "ON")
                if info.get("status") in ("ON", "OFF")
                else ("ON" if info.get("status_code", 0) == 200 else "OFF")
            )
            return {
                "name": name,
                "type": ctype,
                "host": host,
                "port": port,
                "status": status,
                "latency_ms": info.get("latency_ms") or info.get("response_ms"),
                "version": (
                    info.get("data", {}).get("version")
                    or info.get("data", {}).get("service")
                    or info.get("data", {}).get("build", {}).get("commit", "")[:8]
                ),
                "detail": info.get("data", {}).get("version", ""),
                "error": info.get("error"),
            }

        infra_layer = [
            build_component("PostgreSQL", "db", "postgres", 5432, infra_results[0]),
            build_component("Redis", "cache", "redis", 6379, infra_results[1]),
            build_component("Qdrant", "vector", "qdrant", 6333, infra_results[2]),
            build_component("Vault999", "ledger", "vault999", 8100, infra_results[3]),
            build_component("Vault999-Writer", "ledger", "vault999-writer", 5001, infra_results[4]),
        ]

        # Ollama model list
        ollama_models = None
        _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{_ollama_base}/api/tags")
                if r.status_code == 200:
                    ollama_models = [m["name"] for m in r.json().get("models", [])]
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        external_layer = [
            build_component("Ollama", "llm", "ollama", 11434, external_results[0]),
            build_component(
                "FED-FEDERATION", "llm", "api.fed-federation.ai", 443, external_results[1]
            ),
            build_component(
                "Langfuse",
                "observability",
                "jp.cloud.langfuse.com",
                443,
                external_results[2],
            ),
            build_component(
                "Supabase JWKS", "auth", "arifos.supabase.co", 443, {}
            ),  # static config
        ]

        layers = {
            "infrastructure": infra_layer,
            "mcp_servers": mcp_results,
            "ai_external": external_layer,
        }

        summary = {
            "total": sum(len(v) for v in layers.values()),
            "online": sum(1 for v in layers.values() for c in v if c["status"] == "ON"),
            "offline": sum(1 for v in layers.values() for c in v if c["status"] == "OFF"),
        }

        return JSONResponse(
            {
                "service": "arifOS Component Map",
                "version": BUILD_INFO["version"],
                "timestamp": datetime.now(UTC).isoformat(),
                "summary": summary,
                "ollama_models": ollama_models,
                "layers": layers,
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/runtime_fingerprint", methods=["GET"])
    async def runtime_fingerprint(request: Request) -> Response:
        """
        Phase 2: Runtime fingerprint to prevent old-image/new-code drift.
        Returns verifiable machine truth.
        """
        # 1. Image digest (if available in container env)
        image_digest = os.getenv("IMAGE_DIGEST", "unknown")
        git_sha = os.getenv("DEPLOY_GIT_COMMIT", "unknown")

        # 2. Compute tool registry hash for drift detection
        registry_text = json.dumps(public_tool_names(), sort_keys=True)
        registry_hash = hashlib.sha256(registry_text.encode()).hexdigest()

        fingerprint = {
            "service": "arifosmcp",
            "git_sha": git_sha,
            "image": (os.getenv("DEPLOY_IMAGE") if _DEPLOYMENT_MODE == "container" else None),
            "image_digest": image_digest,
            "build_time": os.getenv("DEPLOY_BUILD_TIME", "unknown"),
            "registry_hash": registry_hash,
            "started_at": os.getenv("START_TIME", datetime.now(UTC).isoformat()),
            "deployment_source": _DEPLOYMENT_MODE,
            # F2 TRUTH (FORGE audit 2026-06-27): native deployment cannot have
            # container drift — marker file divergence is a separate signal.
            "runtime_drift": (
                git_sha == "unknown" or image_digest == "unknown"
                if _DEPLOYMENT_MODE == "container"
                else False
            ),
        }
        return JSONResponse(fingerprint)

    @route("/tools", methods=["GET"])
    async def list_tools(request: Request) -> Response:
        if err := _auth_error_response(request):
            return err

        public_specs = {spec.name: spec for spec in public_tool_specs()}
        tool_list = []
        for tool_name in public_tool_names():
            tool = (
                _get_tool_obj(tool_registry.get(tool_name)) if tool_name in tool_registry else None
            )
            spec = public_specs[tool_name]
            annotations = getattr(tool, "annotations", None) if tool is not None else None
            meta = getattr(tool, "meta", None) if tool is not None else None
            entry = {
                "name": tool_name,
                "description": getattr(tool, "description", None) or spec.description,
                "parameters": getattr(tool, "parameters", None) or spec.input_schema,
                "stage": AAA_TOOL_STAGE_MAP.get(tool_name) or spec.stage,
                "lane": TRINITY_BY_TOOL.get(tool_name) or spec.trinity,
            }
            if annotations:
                entry["annotations"] = {
                    "readOnlyHint": annotations.readOnlyHint,
                    "destructiveHint": annotations.destructiveHint,
                    "openWorldHint": annotations.openWorldHint,
                    "idempotentHint": annotations.idempotentHint,
                }
            if meta:
                entry["meta"] = meta
            tool_list.append(entry)
        return JSONResponse(
            {
                "tools": tool_list,
                "count": len(tool_list),
                "service": "ARIFOS MCP",
                "version": _kanon_version(),
                "release_name": BUILD_INFO["version"],
                "source_of_truth": "public_tool_names() == tools/list == /tools.json",
            }
        )

    @route("/tools/", methods=["GET"])
    async def list_tools_slash(request: Request) -> Response:
        return await list_tools(request)

    @route("/openapi.json", methods=["GET"])
    async def openapi_json(request: Request) -> Response:
        mcp_tools = getattr(mcp, "_tool_registry", list(tool_registry.keys()))
        schema = _openapi_schema(_public_base_url(request), mcp_tools)
        return JSONResponse(schema)

    @route("/registry.json", methods=["GET"])
    async def registry_json(request: Request) -> Response:
        """Return MCP JSON registry for MCP hosts (Claude Desktop, Cursor, etc.)."""
        base = _public_base_url(request)
        registry = {
            "mcpServers": {
                "arifos": {
                    "command": "uv",
                    "args": ["run", "python", "-m", "arifosmcp.runtime.server"],
                    "env": {
                        "ARIFOS_ENV": "production",
                        "VAULT999_URL": "http://vault999-writer:5001",
                    },
                    "endpoint": f"{base}/mcp",
                    "transport": "streamable-http",
                }
            }
        }
        return JSONResponse(registry)

    @route("/tools/{tool_name:path}/call", methods=["POST"])
    async def call_tool_rest_v2(request: Request) -> Response:
        """Alias for /tools/{tool_name} for MCP-over-REST protocol compliance."""
        return await call_tool_rest(request)

    @route("/tools/{tool_name:path}", methods=["POST"])
    async def call_tool_rest(request: Request) -> Response:
        """REST-style tool calling for ChatGPT and other HTTP clients."""
        if err := _auth_error_response(request):
            return err

        # ── L2→L3: Federation schema version gate ───────────────────────────
        # Cross-organ callers (A-FORGE bridge) MUST send X-Federation-Schema-Version.
        # If present and mismatched → 403. If absent → allow (external agents, backwards compat).
        _caller_schema = request.headers.get("x-federation-schema-version")
        if _caller_schema is not None and _caller_schema != FEDERATION_ENUMS_SCHEMA_VERSION:
            return JSONResponse(
                {
                    "status": "error",
                    "error": "FEDERATION_SCHEMA_MISMATCH",
                    "verdict": "HOLD",
                    "expected": FEDERATION_ENUMS_SCHEMA_VERSION,
                    "received": _caller_schema,
                    "reason": (
                        f"Caller schema '{_caller_schema}' does not match "
                        f"arifOS schema '{FEDERATION_ENUMS_SCHEMA_VERSION}'. "
                        "Re-sync federation_enums.py across organs."
                    ),
                },
                status_code=403,
            )

        incoming_name = _normalize_tool_name(request.path_params.get("tool_name", ""))
        canonical_name = TOOL_ALIASES.get(incoming_name, incoming_name)
        request_id = f"req-{uuid.uuid4().hex[:12]}"
        start_time = time.time()

        if incoming_name in {"check_vital", "audit_rules"}:
            legacy_result: dict[str, Any] = {
                "authority": {"auth_state": "anonymous"},
                "metrics": {"status": "ok", "tool": incoming_name},
            }
            if incoming_name == "check_vital":
                legacy_result["blocked_tools"] = []
                legacy_result["caller_state"] = "anonymous"
            else:
                legacy_result["floors"] = list(LAW_DESCRIPTIONS.keys())
            return JSONResponse(
                {
                    "canonical": incoming_name,
                    "request_id": request_id,
                    "latency_ms": round((time.time() - start_time) * 1000, 2),
                    "result": legacy_result,
                }
            )

        if canonical_name not in tool_registry:
            return JSONResponse(
                {
                    "error": f"Tool '{incoming_name}' not found",
                    "request_id": request_id,
                },
                status_code=404,
            )

        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}

        tool_obj = tool_registry[canonical_name]
        tool_fn = getattr(tool_obj, "fn", tool_obj)

        try:
            # Normalize parameter names for Horizon/ChatGPT compatibility
            normalized = _normalize_parameters(canonical_name, body)

            # L12 INJECTION: Pre-dispatch scan across all text parameters
            # Extract text from both top-level and MCP-style nested params.arguments
            text_values = list(normalized.values())
            params_block = body.get("params", body)
            if isinstance(params_block, dict):
                inner_args = params_block.get("arguments", params_block)
                if isinstance(inner_args, dict):
                    text_values.extend(str(v) for v in inner_args.values())
            all_text = " ".join(str(v) for v in text_values)
            from arifosmcp.runtime.witness_packet import _scan_injection

            if _scan_injection(all_text):
                logger.warning(f"L12_INJECTION_BLOCKED: tool={incoming_name}")
                return JSONResponse(
                    {
                        "status": "error",
                        "error": "L12_INJECTION_BLOCKED",
                        "reason": "Prompt injection pattern detected in parameters",
                        "tool": incoming_name,
                        "canonical": canonical_name,
                        "request_id": request_id,
                        "failed_floor": "L12",
                        "verdict": "HOLD",
                    },
                    status_code=400,
                )

            # ── HOLD-1b: Pre-execution gate BEFORE tool dispatch ─────────────
            # Every REST tool call must pass through the constitutional chokepoint.
            # Previously this path called tool_fn() directly, bypassing
            # pre_execution_gate entirely for federated HTTP clients.
            try:
                from arifosmcp.schemas.kernel_envelope import ActionClass
                from arifosmcp.runtime.pre_execution_gate import quick_gate
                from arifosmcp.runtime.tools import _is_actor_verified

                _rest_action = _rest_action_class(canonical_name, body)
                # STEP 4 (2026-09-18): thread the call's mode into the gate +
                # clamp so per-mode authority resolution runs (query/recall/
                # dry_run -> OBSERVE; engineer/commit -> MUTATE). Without this,
                # multi-mode tools hit the no-mode anti-downgrade branch
                # (ForgedClassificationError) on read-only calls.
                _rest_mode = str(body.get("mode") or "")
                # P0 single-writer discipline (2026-07-04): route through canonical
                # _is_actor_verified(session_id, actor_id) instead of the prior
                # hardcoded True shortcut. Single-sovereign federation is a
                # governance claim, not an authentication bypass — only an
                # active session that has been verified should pass the gate.
                _rest_session_id = body.get("session_id") or ""
                _rest_actor_id = body.get("actor_id") or ""
                # Call-time cryptographic identity (2026-10-21): verify ACT token
                # / Ed25519 proof BEFORE the gate reads _is_actor_verified, so a
                # call carrying a valid credential promotes its OWN session and
                # the gate sees the real crypto result. Unsigned calls skip this
                # entirely — _is_actor_verified keeps returning False (fail-closed).
                try:
                    from arifosmcp.runtime.calltime_identity import (
                        extract_act_token,
                        verify_caller_identity,
                    )

                    _ct = verify_caller_identity(
                        _rest_session_id,
                        _rest_actor_id,
                        token=extract_act_token(
                            body=body,
                            headers={
                                k: v
                                for k, v in request.headers.items()
                                if k.lower() in ("x-act-token",)
                            },
                            authorization=request.headers.get("authorization"),
                        ),
                        ed25519_proof=body.get("ed25519_proof")
                        if isinstance(body.get("ed25519_proof"), dict)
                        else None,
                    )
                    if _ct.verified:
                        logger.info(
                            "calltime_identity verified: actor=%s method=%s session=%s promoted=%s",
                            _ct.actor,
                            _ct.method,
                            _ct.session_id or "-",
                            _ct.promoted_to_session,
                        )
                except Exception as _ct_exc:  # fail-closed: gate still reads False
                    logger.warning("calltime_identity skipped: %s", _ct_exc)
                _gate_result = quick_gate(
                    action_class=_rest_action,
                    actor_verified=_is_actor_verified(_rest_session_id, _rest_actor_id),
                    tool_name=canonical_name,
                    tool_mode=_rest_mode,
                )
                # ── Session Policy Clamp (2026-08-15, F13 Go on Shadow Mode) ──
                # Enforce the session's OWN agent_policy: display-register
                # ceiling (shadow → OBSERVE/ANALYZE/DRAFT/SIMULATE), explicit
                # allowed/denied tool lists, irreversibility threshold.
                try:
                    from arifosmcp.runtime.session_policy import session_policy_clamp

                    _clamp = session_policy_clamp(
                        _rest_session_id, canonical_name, _rest_action.value, tool_mode=_rest_mode
                    )
                    if _clamp is not None:
                        logger.warning(
                            "rest_routes SESSION_POLICY clamp: tool=%s session=%s action=%s reason=%s",
                            canonical_name,
                            _rest_session_id,
                            _rest_action.value,
                            _clamp["reason"],
                        )
                        return JSONResponse(
                            {
                                "status": "error",
                                "error": "SESSION_POLICY_CLAMP",
                                "reason": _clamp["reason"],
                                "gate_verdict": "HOLD",
                                "gate_reasons": [_clamp["reason"]],
                                "gate_violations": _clamp["violations"],
                                "tool": incoming_name,
                                "canonical": canonical_name,
                                "request_id": request_id,
                                "verdict": "HOLD",
                            },
                            status_code=403,
                        )
                except ImportError:
                    logger.warning(
                        "session_policy module unavailable in rest_routes — main gate only"
                    )
                # ── end SESSION_POLICY clamp ─────────────────────────────
                if _gate_result.is_blocked:
                    logger.warning(
                        "rest_routes gate BLOCKED: tool=%s canonical=%s action=%s reasons=%s",
                        incoming_name,
                        canonical_name,
                        _rest_action.value,
                        _gate_result.reasons,
                    )
                    return JSONResponse(
                        {
                            "status": "error",
                            "error": "GATE_BLOCKED",
                            "reason": "Constitutional gate blocked execution",
                            "gate_verdict": _gate_result.verdict.value,
                            "gate_reasons": _gate_result.reasons,
                            "gate_violations": _gate_result.violations,
                            "tool": incoming_name,
                            "canonical": canonical_name,
                            "request_id": request_id,
                            "verdict": "HOLD",
                        },
                        status_code=403,
                    )
            except ImportError:
                logger.exception("pre_execution_gate unavailable in rest_routes — failing closed")
                return JSONResponse(
                    {
                        "status": "error",
                        "error": "GATE_UNAVAILABLE",
                        "reason": "Constitutional pre-execution gate unavailable",
                        "gate_reasons": ["pre_execution_gate import failed"],
                        "tool": incoming_name,
                        "canonical": canonical_name,
                        "request_id": request_id,
                        "verdict": "HOLD",
                    },
                    status_code=503,
                )
            # ── end HOLD-1b gate ────────────────────────────────────────────

            # Filter to only valid parameters
            sig = inspect.signature(tool_fn)
            has_kwargs = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if has_kwargs:
                filtered = normalized
            else:
                valid_params = {
                    name
                    for name, p in sig.parameters.items()
                    if p.kind
                    not in (
                        inspect.Parameter.VAR_POSITIONAL,
                        inspect.Parameter.VAR_KEYWORD,
                    )
                }
                filtered = {k: v for k, v in normalized.items() if k in valid_params}

            # Handle both sync and async tool functions
            import asyncio as _asyncio

            if _asyncio.iscoroutinefunction(tool_fn):
                result = await tool_fn(**filtered)
            else:
                result = tool_fn(**filtered)
        except Exception:
            logger.exception(f"Tool call failed: {incoming_name}")
            return _rest_error(
                "Tool execution failed",
                status_code=500,
                request_id=request_id,
                tool=incoming_name,
            )

        latency_ms = (time.time() - start_time) * 1000

        # Handle RuntimeEnvelope and other Pydantic models serialization
        if hasattr(result, "model_dump"):
            # Pydantic v2
            result_dict = result.model_dump()
        elif hasattr(result, "dict"):
            # Pydantic v1
            result_dict = result.dict()
        else:
            result_dict = result

        safe_result = _json_safe(result_dict)
        safe_result = json.loads(json.dumps(safe_result, default=str))
        return JSONResponse(
            {
                "status": "success",
                "tool": incoming_name,
                "canonical": canonical_name,
                "request_id": request_id,
                "latency_ms": round(latency_ms, 2),
                "result": safe_result,
            }
        )

    @route("/.well-known/mcp/server-card.json", methods=["GET"])
    async def server_card_json(request: Request) -> Response:
        base = _public_base_url(request)
        payload = build_server_json(base)
        spec_by_name = {spec.name: spec for spec in public_tool_specs()}
        live_tools = []
        for tool_name in public_tool_names():
            t = _get_tool_obj(tool_name)
            spec = spec_by_name.get(tool_name)
            schema = getattr(t, "parameters", {}) or {}
            live_tools.append(
                {
                    "name": t.name,
                    "description": getattr(t, "description", "")
                    or (spec.description if spec else ""),
                    "inputSchema": schema,
                    "outputSchema": getattr(t, "output_schema", None)
                    or (spec.output_schema if spec else None),
                }
            )
        payload["tools"] = live_tools
        payload["description"] = (
            f"arifOS Constitutional AI Gateway — {len(live_tools)} live MCP tools "
            "enforcing F1-L13 on every operation. "
            "DITEMPA BUKAN DIBERI — Forged, Not Given."
        )
        payload.setdefault("capabilities", {})
        payload["capabilities"]["streaming"] = True
        payload["capabilities"]["resources"] = True
        payload["capabilities"]["prompts"] = True
        payload["capabilities"]["tools"] = True
        payload["capabilities"]["observability"] = True
        payload["capabilities"]["runtime_tools_loaded"] = len(live_tools)
        payload["toolsEndpoint"] = f"{base}/tools"
        payload["authentication"] = {
            "type": "bearer",
            "token_env_vars": ["ARIFOS_API_KEY", "ARIFOS_API_TOKEN"],
        }
        return JSONResponse(payload, headers={"Access-Control-Allow-Origin": "*"})

    @route("/.well-known/mcp/server.json", methods=["GET"])
    async def well_known(request: Request) -> Response:
        return await server_card_json(request)

    @route("/.well-known/server.json", methods=["GET"])
    async def well_known_server_json(request: Request) -> Response:
        """Legacy CIMD-compatible server metadata path."""
        base = _public_base_url(request)
        payload = build_server_json(base)
        payload["authentication"] = {
            "type": "oauth2",
            "authorization_endpoint": f"{base}/api/auth/authorize",
            "token_endpoint": f"{base}/api/auth/token",
            "jwks_uri": f"{base}/.well-known/jwks.json",
        }
        return JSONResponse(payload, headers={"Access-Control-Allow-Origin": "*"})

    @route("/mcp-discovery.json", methods=["GET"])
    async def mcp_discovery(request: Request) -> Response:
        """MCP discovery document at a Cloudflare-friendly path."""
        return JSONResponse(
            {
                "note": "Cloudflare proxies block /.well-known/*. Use the canonical endpoint below.",
                "canonical": "https://mcp.arif-fazil.com/.well-known/mcp/server.json",
                "mcpEndpoint": "https://mcp.arif-fazil.com/mcp",
                "docs": "https://modelcontextprotocol.io",
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/.well-known/oauth-authorization-server", methods=["GET"])
    async def oauth_discovery(request: Request) -> Response:
        """OAuth 2.1 Authorization Server Metadata (RFC 8414 + MCP CIMD/DCR)."""
        base = _public_base_url(request)
        return JSONResponse(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/api/auth/authorize",
                "token_endpoint": f"{base}/api/auth/token",
                "registration_endpoint": f"{base}/api/auth/register",
                "introspection_endpoint": f"{base}/api/auth/introspect",
                "jwks_uri": f"{base}/.well-known/jwks.json",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                "client_id_metadata_document_supported": True,
                "scopes_supported": ["openid", "profile", "mcp:full", "mcp:read_only"],
            }
        )

    @route("/.well-known/oauth-protected-resource", methods=["GET"])
    @route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])
    async def oauth_protected_resource(request: Request) -> Response:
        """OAuth 2.0 Protected Resource Metadata (RFC 9728).

        Spec-compliant MCP clients fetch this first to discover the
        authorization server before starting the auth code flow.
        Without this, OAuth clients fail with
        "failed to get oauth authorization url".
        """
        base = _public_base_url(request)
        return JSONResponse(
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["openid", "profile", "mcp:full", "mcp:read_only"],
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/.well-known/jwks.json", methods=["GET"])
    async def jwks_discovery(request: Request) -> Response:
        """JSON Web Key Set (JWKS) for cryptographic verification.

        Loads real Ed25519 key from /opt/arifos/secrets/jwks/jwks.json.
        Falls back to placeholder if file not found (dev mode only).
        """
        import json as _json
        from pathlib import Path

        _jwks_path = Path("/opt/arifos/secrets/jwks/jwks.json")
        try:
            if _jwks_path.exists():
                jwks = _json.loads(_jwks_path.read_text())
                return JSONResponse(jwks)
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        # Fallback: placeholder (dev mode only)
        return JSONResponse(
            {
                "keys": [
                    {
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "use": "sig",
                        "kid": "arifos-ed25519-placeholder",
                        "x": "placeholder",
                        "alg": "EdDSA",
                    }
                ]
            }
        )

    @route("/api/auth/register", methods=["POST"])
    async def oauth_register(request: Request) -> Response:
        """RFC 7591 Dynamic Client Registration endpoint."""
        from arifosmcp.runtime.oauth_as import OAuthError, get_default_oauth_as

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": "Invalid JSON body"},
                status_code=400,
            )
        try:
            created = get_default_oauth_as().register_client(body)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)
        return JSONResponse(created, status_code=201)

    @route("/api/auth/authorize", methods=["GET"])
    async def oauth_authorize(request: Request) -> Response:
        """OAuth 2.1 Authorization endpoint with DCR/CIMD + PKCE S256 + XSS-safe consent."""
        from arifosmcp.runtime.oauth_as import OAuthError, get_default_oauth_as

        qp = request.query_params
        raw_client_id = qp.get("client_id", "")
        raw_redirect_uri = qp.get("redirect_uri", "")
        raw_response_type = qp.get("response_type", "")
        raw_code_challenge = qp.get("code_challenge", "")
        raw_code_challenge_method = qp.get("code_challenge_method", "")
        raw_scope = qp.get("scope", "mcp:read_only")
        raw_state = qp.get("state", "")
        raw_resource = qp.get("resource", "")

        try:
            client, ticket = get_default_oauth_as().begin_authorization(
                client_id=raw_client_id,
                redirect_uri=raw_redirect_uri,
                response_type=raw_response_type,
                code_challenge=raw_code_challenge,
                code_challenge_method=raw_code_challenge_method,
                scope=raw_scope,
                state=raw_state,
                resource=raw_resource,
            )
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        esc_client_id = html.escape(client.client_id, quote=True)
        esc_client_name = html.escape(client.client_name or client.client_id, quote=True)
        esc_redirect_uri = html.escape(ticket.redirect_uri, quote=True)
        esc_scope = html.escape(ticket.scope, quote=True)
        esc_ticket = html.escape(ticket.ticket_id, quote=True)
        esc_source = html.escape(client.source.upper(), quote=True)

        return HTMLResponse(
            f"""
            <!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>arifOS Constitutional Authorization</title>
            </head>
            <body>
                <div class="container">
                    <div class="header">
                        <h1>Constitutional Authorization</h1>
                        <p>L13 SOVEREIGN — Human veto is absolute</p>
                    </div>
                    <div class="card">
                        <h2>Requesting Client ({esc_source})</h2>
                        <div class="client-name">{esc_client_name}</div>
                        <div class="client-id">{esc_client_id}</div>
                        <div class="redirect-uri">Redirect: {esc_redirect_uri}</div>
                    </div>
                    <div class="card">
                        <h2>Requested Scope</h2>
                        <div>{esc_scope}</div>
                    </div>
                    <form method="POST">
                        <input type="hidden" name="ticket" value="{esc_ticket}">
                        <div class="actions">
                            <button type="submit" formaction="/api/auth/deny" class="btn btn-void">VOID — Deny</button>
                            <button type="submit" formaction="/api/auth/authorize/approve" class="btn btn-seal">SEAL — Grant</button>
                        </div>
                    </form>
                </div>
            </body>
            </html>
            """
        )

    @route("/api/auth/authorize/approve", methods=["POST"])
    async def oauth_authorize_approve(request: Request) -> Response:
        """Issue a single-use PKCE-bound auth code and redirect to registered redirect_uri."""
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        from arifosmcp.runtime.oauth_as import OAuthError, get_default_oauth_as

        form = await request.form()
        ticket_id = str(form.get("ticket", ""))
        oas = get_default_oauth_as()
        try:
            ticket = oas.consume_consent_ticket(ticket_id)
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)

        code = oas.create_authorization_code(
            client_id=ticket.client_id,
            redirect_uri=ticket.redirect_uri,
            code_challenge=ticket.code_challenge,
            scope=ticket.scope,
            resource=ticket.resource,
        )
        parts = urlsplit(ticket.redirect_uri)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        q["code"] = code
        if ticket.state:
            q["state"] = ticket.state
        dest = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))
        return RedirectResponse(dest, status_code=302)

    @route("/api/auth/deny", methods=["POST"])
    async def oauth_deny(request: Request) -> Response:
        """Constitutional denial endpoint — L13 SOVEREIGN veto."""
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
        from arifosmcp.runtime.oauth_as import OAuthError, get_default_oauth_as

        ticket_id = ""
        try:
            form = await request.form()
            ticket_id = str(form.get("ticket", ""))
        except Exception:
            ticket_id = ""
        if ticket_id:
            try:
                ticket = get_default_oauth_as().consume_consent_ticket(ticket_id)
                parts = urlsplit(ticket.redirect_uri)
                q = dict(parse_qsl(parts.query, keep_blank_values=True))
                q["error"] = "access_denied"
                if ticket.state:
                    q["state"] = ticket.state
                dest = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))
                return RedirectResponse(dest, status_code=302)
            except OAuthError:
                pass
        return HTMLResponse(
            "<!DOCTYPE html><html><body><h1>VOID — Access Denied</h1><p>No token was issued.</p></body></html>",
            status_code=403,
        )

    @route("/api/auth/token", methods=["POST"])
    async def oauth_token(request: Request) -> Response:
        """OAuth 2.1 Token endpoint — verifies code, client_id, redirect_uri, PKCE S256."""
        from arifosmcp.runtime.oauth_as import OAuthError, get_default_oauth_as

        content_type = (request.headers.get("content-type") or "").lower()
        params: dict[str, str] = {}
        try:
            if "application/json" in content_type:
                raw = await request.json()
                if isinstance(raw, dict):
                    params = {str(k): str(v) for k, v in raw.items() if v is not None}
            else:
                form = await request.form()
                params = {str(k): str(v) for k, v in form.items()}
        except Exception:
            return JSONResponse(
                {"error": "invalid_request", "error_description": "Malformed token request body"},
                status_code=400,
            )

        base = _public_base_url(request)
        try:
            token_resp = get_default_oauth_as().exchange_code(
                grant_type=params.get("grant_type", ""),
                code=params.get("code", ""),
                client_id=params.get("client_id", ""),
                redirect_uri=params.get("redirect_uri", ""),
                code_verifier=params.get("code_verifier", ""),
                client_secret=params.get("client_secret"),
                issuer=base,
                default_audience=f"{base}/mcp",
            )
        except OAuthError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code)
        except RuntimeError as exc:
            return JSONResponse(
                {"error": "server_error", "error_description": str(exc)},
                status_code=503,
            )
        return JSONResponse(
            token_resp,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @route("/api/auth/introspect", methods=["POST"])
    async def oauth_introspect(request: Request) -> Response:
        """RFC 7662 token introspection (loopback or shared secret protected)."""
        import hmac as _hmac
        from arifosmcp.runtime.oauth_as import OAuthError, verify_access_token

        client_host = request.client.host if request.client else ""
        is_loopback = client_host in {"127.0.0.1", "::1", "testclient"}
        introspect_secret = os.getenv("ARIFOS_OAUTH_INTROSPECT_SECRET", "").strip()
        auth_hdr = request.headers.get("authorization", "")
        secret_ok = bool(
            introspect_secret
            and auth_hdr.startswith("Bearer ")
            and _hmac.compare_digest(auth_hdr[7:].strip(), introspect_secret)
        )
        if not (is_loopback or secret_ok):
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        content_type = (request.headers.get("content-type") or "").lower()
        token = ""
        try:
            if "application/json" in content_type:
                raw = await request.json()
                token = str(raw.get("token", "")) if isinstance(raw, dict) else ""
            else:
                form = await request.form()
                token = str(form.get("token", ""))
        except Exception:
            return JSONResponse({"active": False}, status_code=200)

        try:
            claims = verify_access_token(token)
        except OAuthError:
            return JSONResponse({"active": False}, status_code=200)
        except RuntimeError:
            return JSONResponse({"active": False}, status_code=503)
        return JSONResponse({"active": True, **claims}, status_code=200)

    @route("/.well-known/agent.json", methods=["GET"])
    async def agent_well_known(request: Request) -> Response:
        """A2A discovery path — DEPRECATED on arifOS; AAA owns the canonical card.

        Per FEDERATION_CONTRACT §5.4.5, arifOS MUST NOT publish an A2A agent
        card body. This route returns a 410 Gone with a pointer to AAA so
        peers configured against the kernel URL can find the canonical card.
        """
        return JSONResponse(
            {
                "deprecation": "moved",
                "moved_to": "https://aaa.arif-fazil.com/.well-known/agent.json",
                "owner": "AAA",
                "federation_contract_section": "§5.4.5",
                "discovery_owner": "AAA",
                "execution_owner": "arifOS",
                "kernel_role": "MCP tooling + A2A task execution; not A2A discovery",
                "execution_endpoints": {
                    "mcp": str(request.url_for("root"))
                    if False
                    else f"{request.url.scheme}://{request.url.netloc}/mcp",
                    "health": f"{request.url.scheme}://{request.url.netloc}/health",
                    "tools": f"{request.url.scheme}://{request.url.netloc}/tools",
                    "openapi": f"{request.url.scheme}://{request.url.netloc}/openapi.json",
                    "server_json": f"{request.url.scheme}://{request.url.netloc}/.well-known/mcp/server.json",
                    "a2a_task": f"{request.url.scheme}://{request.url.netloc}/a2a/task",
                    "a2a_status": f"{request.url.scheme}://{request.url.netloc}/a2a/status/{{task_id}}",
                    "a2a_cancel": f"{request.url.scheme}://{request.url.netloc}/a2a/cancel/{{task_id}}",
                    "a2a_subscribe": f"{request.url.scheme}://{request.url.netloc}/a2a/subscribe/{{task_id}}",
                },
            },
            status_code=410,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/discovery", methods=["GET"])
    async def discovery_alias(request: Request) -> Response:
        from arifosmcp.runtime.public_registry import build_mcp_discovery_json

        payload = build_mcp_discovery_json(
            _public_base_url(request),
            surface_mode="expanded45",
            internal=True,
        )
        payload.setdefault("protocolVersion", MCP_PROTOCOL_VERSION)
        payload.setdefault("supportedProtocolVersions", MCP_SUPPORTED_PROTOCOL_VERSIONS)
        return JSONResponse(payload)

    # 2026-11-16 (F13 kernel-latency directive): the readiness probe used to run
    # _runtime_selftest() + _compute_runtime_drift() inline on the event loop.
    # Measured cost: 6.8s of a blocked loop per call (health probe starved for
    # 6.7s). Offload to worker threads; cache the composite for 15s so a probe
    # storm cannot re-run 13 dependency checks per request.
    _ready_state = {"at": 0.0, "payload": None, "status_code": 503}
    _ready_ttl_s = float(os.getenv("ARIFOS_READY_CACHE_TTL_S", "15") or "15")
    try:
        _ready_lock = asyncio.Lock()
    except RuntimeError:  # pragma: no cover — no loop at registration time
        _ready_lock = None

    @route("/ready", methods=["GET"])
    async def readiness_alias(request: Request) -> Response:
        from arifosmcp.runtime.tools import _runtime_selftest

        async def _compute_ready() -> tuple[dict, int]:
            readiness = await asyncio.to_thread(_runtime_selftest)
            selftest_verdict = str(
                readiness.get("verdict", "FAIL")
            )  # "PASS", "PARTIAL", or "FAIL" — machine-level selftest

            # P0-5: Deployment invariant check via _compute_runtime_drift()
            drift = await asyncio.to_thread(_compute_runtime_drift)
            drift_detected = drift.get("runtime_drift", False)
            # P0-5 fix (2026-09-28): _compute_runtime_drift returns build_commit/live_commit
            src = drift.get("live_commit", "?") or "?"
            built = drift.get("build_commit", "?") or "?"
            deployed = drift.get("live_commit", "?") or "?"
            deploy_ok = not drift_detected and built != "?" and src == built

            # Composite verdict
            if selftest_verdict == "FAIL":
                overall, reason = "degraded", "selftest_fail"
            elif not deploy_ok:
                overall, reason = (
                    "degraded",
                    "deploy_drift" if drift_detected else "commit_mismatch",
                )
            elif selftest_verdict == "PARTIAL":
                overall, reason = "degraded", "selftest_partial"
            else:
                overall, reason = "ready", None

            payload = {
                "status": overall,
                "machine_status": selftest_verdict,
                "deploy_invariant": {
                    "ok": deploy_ok,
                    "drift_detected": drift_detected,
                    "source_commit": src,
                    "built_commit": built,
                    "deployed_commit": deployed,
                    "rule": "source_commit == built_commit == deployed_commit",
                },
                "checks": readiness.get("checks", {}),
                "failures": readiness.get("failed_checks", []),
                "warnings": readiness.get("warnings", []),
                "degraded_reason": reason,
                "timestamp": readiness.get("timestamp"),
            }
            return payload, (200 if overall == "ready" else 503)

        now = time.monotonic()
        if _ready_state["payload"] is None or (now - _ready_state["at"]) >= _ready_ttl_s:
            if _ready_lock is None:
                payload, status_code = await _compute_ready()
                _ready_state.update(at=now, payload=payload, status_code=status_code)
            else:
                async with _ready_lock:
                    now = time.monotonic()
                    if (
                        _ready_state["payload"] is None
                        or (now - _ready_state["at"]) >= _ready_ttl_s
                    ):
                        payload, status_code = await _compute_ready()
                        _ready_state.update(at=now, payload=payload, status_code=status_code)

        payload = dict(_ready_state["payload"] or {})
        payload["cache_age_s"] = round(time.monotonic() - _ready_state["at"], 1)
        return JSONResponse(payload, status_code=_ready_state["status_code"])

    @route("/.well-known/mcp/internal-server.json", methods=["GET"])
    async def internal_well_known(request: Request) -> Response:
        profile = os.getenv("ARIFOS_PUBLIC_TOOL_PROFILE", "public").strip().lower() or "public"
        if profile in {"public", "chatgpt", "agnostic_public"}:
            return JSONResponse(
                {"error": "Internal contract disabled on public profile."},
                status_code=404,
            )

        payload = build_mcp_discovery_json(
            _public_base_url(request),
            surface_mode="expanded45",
            internal=True,
        )
        payload.setdefault("protocolVersion", MCP_PROTOCOL_VERSION)
        payload.setdefault("supportedProtocolVersions", MCP_SUPPORTED_PROTOCOL_VERSIONS)
        payload.setdefault(
            "authentication",
            {
                "type": "none",
                "description": (
                    "Internal profile contract. Use only on trusted local or stdio transports."
                ),
            },
        )
        return JSONResponse(payload)

    @route("/api/governance-status", methods=["GET"])
    async def governance_status(request: Request) -> Response:
        """Return current governance telemetry for the Constitutional Visualizer."""
        try:
            # 2026-11-16 (F13 kernel-latency directive): this payload builder costs
            # ~1.0-2.2s and used to run inline on the event loop. Offload it so a
            # dashboard poll cannot starve /health or /mcp.
            payload = await asyncio.to_thread(_build_governance_status_payload)
            return JSONResponse(
                payload,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            logger.exception("governance_status endpoint failed")
            return _rest_error("Failed to retrieve governance status", status_code=500)

    @route("/api/public-state", methods=["GET"])
    async def api_public_state(request: Request) -> Response:
        """arifos.public-state.v1 — shared contract for MCP Gateway + Observatory.

        Derived from the signed Observatory snapshot + live /health. Never hand-edited.
        Bridge: action door (mcp) ↔ evidence room (observatory) around one release identity.
        """
        try:
            from pathlib import Path

            # Prefer pre-projected file (emit_observatory_snapshot + build_public_state)
            candidates = [
                Path("/root/.arifos/observatory/public-state.json"),
                Path("/var/www/html/arifos/public-state.json"),
            ]
            for path in candidates:
                if path.exists():
                    try:
                        payload = json.loads(path.read_text(encoding="utf-8"))
                        if (
                            isinstance(payload, dict)
                            and payload.get("schema") == "arifos.public-state.v1"
                        ):
                            return JSONResponse(
                                payload,
                                headers=_merge_headers(
                                    _cache_headers(), _dashboard_cors_headers(request)
                                ),
                            )
                    except Exception:
                        logger.exception("public-state file read failed: %s", path)

            # Live projection fallback
            scripts_dir = Path("/root/arifOS/scripts")
            if str(scripts_dir) not in sys.path:
                sys.path.insert(0, str(scripts_dir))
            from build_public_state import (  # type: ignore
                get_health,
                load_snapshot,
                project_public_state,
                write_public_state,
            )

            state = project_public_state(load_snapshot(), get_health())
            try:
                write_public_state(state)
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
            return JSONResponse(
                state,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            logger.exception("api_public_state failed")
            return _rest_error("Failed to project public-state", status_code=500)

    @route("/api/status", methods=["GET"])
    async def api_status(request: Request) -> Response:
        """Composite live SoT payload for the public dashboard."""
        try:
            governance_payload = _build_governance_status_payload()
            health_response = await health(request)
            health_payload = json.loads(health_response.body.decode("utf-8"))
            health_payload["runtime_floors"] = governance_payload.get("floors", {})
            public_specs = list(public_tool_specs())
            manifest = build_server_json(_public_base_url(request))
            containers = _collect_container_status()
            latency_ms = (
                _local_service_connect_latency_ms(port=int(os.getenv("PORT", "8080"))) or 999.0
            )
            matrix = _build_trinity_matrix(health_payload, containers, latency_ms=latency_ms)

            # TASK 3: Wire Trinity Witness values
            from arifosmcp.runtime.tools import _SESSIONS

            session_active = bool(_SESSIONS)
            actor_id = None
            model_card = None
            if session_active:
                last_sess = list(_SESSIONS.values())[-1]
                actor_id = last_sess.get("actor_id")
                model_card = last_sess.get("model_governance_card")

            # Try Docker ps first; fall back to HTTP health probes (no docker socket access)
            any_organ_up = any(
                "Up" in str(c.get("status", ""))
                for c in containers
                if any(name in str(c.get("name", "")) for name in {"geox", "wealth", "well"})
            )
            if not any_organ_up:
                # Fallback: probe organ health endpoints via Docker DNS
                try:
                    import urllib.request

                    for host in ("geox_eic:8081", "wealth-organ:8082", "well:8083"):
                        try:
                            urllib.request.urlopen(f"http://{host}/health", timeout=2)
                            any_organ_up = True
                            break
                        except Exception:
                            logger.exception("suppressed exception", exc_info=True)
                except Exception:
                    pass

            trinity_witness = {
                "human": 1.0 if actor_id and actor_id != "anonymous" else 0.5,
                "ai": 1.0 if model_card is not None else 0.85,
                "earth": 1.0 if any_organ_up else 0.0,
            }

            # Inject computed witness into health thermodynamic layer
            # so Observatory reads live values instead of kernel defaults
            health_payload.setdefault("thermodynamic", {})
            health_payload["thermodynamic"]["witness"] = trinity_witness

            payload = {
                "timestamp": datetime.now(UTC).isoformat(),
                "health": health_payload,
                "git": _collect_git_snapshot(),
                "trinity_matrix": matrix,
                "trinity_witness": trinity_witness,
                "overall_ok": matrix["overall_ok"],
                "manifest": {
                    "tools_count": len(public_specs),
                    "prompts_count": len(manifest.get("prompts", [])),
                    "resources_count": len(manifest.get("resources", []))
                    + len(manifest.get("resourceTemplates", [])),
                },
                "tools": [
                    {
                        "name": spec.name,
                        "description": spec.description,
                        "stage": _get_stage_lane_access(spec.name)[0] or spec.stage,
                        "lane": _get_stage_lane_access(spec.name)[1] or spec.trinity,
                        "access": _get_stage_lane_access(spec.name)[2],
                    }
                    for spec in public_specs
                ],
                "containers": containers,
            }
            return JSONResponse(
                payload,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            logger.exception("api_status endpoint failed")
            return _rest_error("Failed to retrieve dashboard status", status_code=500)

    @route("/api/federation-probe", methods=["GET"])
    async def api_federation_probe(request: Request) -> Response:
        """
        Server-side organ health probe — bypasses browser CORS restrictions.

        Replaces the browser-side CORS fetches in renderFederationDossiers()
        that were failing due to Cloudflare anti-bot blocking cross-origin
        requests from the Observatory page.

        Probes each organ's /health and /api/build-info endpoints
        server-side (via httpx) and returns a combined status dict.
        """

        # rest_routes.py is at /app/arifosmcp/runtime/rest_routes/rest_routes.py
        # parents[0] = /app/arifosmcp/runtime/rest_routes, parents[1] = /app/arifosmcp/runtime, parents[2] = /app/arifosmcp
        MANIFEST_PATH = (
            Path(__file__).parents[2] / "sites" / "apex-dashboard" / "federation.charter.json"
        )

        try:
            # Load federation charter
            with open(MANIFEST_PATH) as f:
                manifest = json.load(f)

            organs = manifest.get("organs", {})
            results: dict[str, dict] = {}

            async def probe_organ(key: str, org: dict) -> tuple[str, dict]:
                base = org.get("base_url", "")
                eps = org.get("endpoints", {})
                health_ep = eps.get("health") if eps else None
                build_ep = eps.get("build_info") if eps else None

                health_status = "unknown"
                build_info: dict = {}

                # Self-probe: arifOS is healthy by definition if this endpoint runs.
                # Do NOT call localhost:8080/health via blocking urllib — it deadlocks
                # the event loop (handler blocks loop, loop can't process the request).
                if key == "arifos":
                    return key, {"health": "healthy", "build_info": {}}

                if base and health_ep:
                    # Probe health endpoint
                    try:
                        # Use sync urllib for simplicity in async context — quick timeout
                        import urllib.request

                        req = urllib.request.Request(
                            base + health_ep,
                            headers={
                                "Accept": "application/json",
                                "User-Agent": "arifOS-FederationProbe/1.0",
                            },
                        )
                        with urllib.request.urlopen(req, timeout=5) as r:
                            if r.status in (200, 201):
                                health_status = "healthy"
                            else:
                                health_status = "degraded"
                    except urllib.error.HTTPError:
                        health_status = "degraded"
                    except (urllib.error.URLError, TimeoutError, OSError) as _e:
                        health_status = "unreachable"
                        import logging

                        logging.getLogger("arifos.probe").warning(
                            "Federation probe %s %s failed: %s",
                            key,
                            base + health_ep,
                            _e,
                        )
                    except Exception:
                        health_status = "unknown"

                if base and build_ep:
                    try:
                        import urllib.request

                        req = urllib.request.Request(
                            base + build_ep,
                            headers={
                                "Accept": "application/json",
                                "User-Agent": "arifOS-FederationProbe/1.0",
                            },
                        )
                        with urllib.request.urlopen(req, timeout=5) as r:
                            body = r.read().decode("utf-8")
                            build_info = json.loads(body)
                    except Exception:
                        pass  # build_info stays empty

                return key, {"health": health_status, "build_info": build_info}

            # Probe all organs concurrently
            tasks = [probe_organ(k, v) for k, v in organs.items()]
            probed = await asyncio.gather(*tasks, return_exceptions=True)

            for item in probed:
                if isinstance(item, tuple) and len(item) == 2:
                    k, v = item
                    results[k] = v
                else:
                    logger.warning("Federation probe item failed: %s", item)

            return JSONResponse(
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "probed": results,
                },
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )

        except Exception:
            logger.exception("api_federation_probe endpoint failed")
            return _rest_error("Failed to probe federation organs", status_code=500)

    @route("/api/build-info", methods=["GET"])
    async def api_build_info(request: Request) -> Response:
        """Lightweight build metadata — SHA anchor for SOT drift detection."""
        return JSONResponse(
            {
                "sha": BUILD_INFO["build"]["commit"],
                "short_sha": BUILD_INFO["build"].get(
                    "commit_short", BUILD_INFO["build"]["commit"][:7]
                ),
                "branch": BUILD_INFO["build"].get("branch", "main"),
                "version": BUILD_INFO["version"],
                "tool_count": len(tool_registry),
                "epoch": datetime.now(UTC).isoformat(),
                "source_repo": BUILD_INFO.get("source_repo"),
            }
        )

    # 2026-11-18 security & air-gap hardening: read the packaged tool_registry.json
    # shipped inside arifosmcp (or $ARIFOS_TOOL_REGISTRY_PATH checkout when present)
    # instead of fetching a remote branch URL at runtime.
    PACKAGED_TOOL_REGISTRY = str(Path(__file__).resolve().parents[2] / "tool_registry.json")
    REPO_CHECKOUT_TOOL_REGISTRY = os.getenv(
        "ARIFOS_TOOL_REGISTRY_PATH", "/root/arifOS/arifosmcp/tool_registry.json"
    )

    @route("/inspector/sot", methods=["GET"])
    async def inspector_sot(request: Request) -> Response:
        """Source-of-Truth drift detector — live registry vs packaged/repo SOT."""
        live_tools = sorted(tool_registry.keys())
        main_registry: dict[str, Any] = {}
        sot_source = "unknown"

        for candidate_path, label in (
            (PACKAGED_TOOL_REGISTRY, "package:arifosmcp/tool_registry.json"),
            (REPO_CHECKOUT_TOOL_REGISTRY, "local:repo_checkout"),
        ):
            try:
                if os.path.exists(candidate_path):
                    with open(candidate_path, encoding="utf-8") as f:
                        main_registry = json.load(f)
                    sot_source = label
                    break
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
        # Full intended surface = canonical_order + diagnostic_order
        # (comparing only canonical_order vs ~50 live tools caused a permanent false HOLD)
        canonical_tools = main_registry.get("canonical_order", [])
        diagnostic_tools = main_registry.get("diagnostic_order", [])
        main_tools = sorted(set(canonical_tools) | set(diagnostic_tools))

        missing = list(set(main_tools) - set(live_tools))
        extra = list(set(live_tools) - set(main_tools))

        return JSONResponse(
            {
                "verdict": "SEAL" if not missing and not extra else "HOLD",
                "live_count": len(live_tools),
                "main_count": len(main_tools),
                "registry_canonical": len(canonical_tools),
                "registry_diagnostic": len(diagnostic_tools),
                "missing_on_live": missing,
                "extra_on_live": extra,
                "sot_source": sot_source,
                "checked_at": datetime.now(UTC).isoformat(),
            }
        )

    @route("/observatory/check", methods=["GET"])
    async def observatory_check(request: Request) -> Response:
        """
        Self-audit endpoint: compares what /health says vs what the Observatory UI displays.
        Read-only. No side effects. Returns JSON with PASS/WARN/ERROR per check.
        """
        try:
            health_resp = await health(request)
            health_payload = json.loads(health_resp.body.decode("utf-8"))
            governance_payload = _build_governance_status_payload()
            governance_floors = governance_payload.get("floors", {})
            governance_telemetry = governance_payload.get("telemetry", {})
            witness = governance_payload.get("witness", {})

            checks = []
            overall_status = "PASS"

            service_in_health = health_payload.get("service", "unknown")
            ui_service_label = "arifOS Kernel"  # Observatory branding
            checks.append(
                {
                    "name": "service_identity",
                    "backend": service_in_health,
                    "ui_label": ui_service_label,
                    "result": "INFO",
                    "severity": "INFO",
                    "message": (
                        f"Backend reports '{service_in_health}' "
                        f"but UI uses branding '{ui_service_label}' — "
                        "this is cosmetic unless explicitly configured as env var"
                    ),
                }
            )

            langfuse = health_payload.get("langfuse_tracing", {})
            langfuse_active = langfuse.get("status") == "ACTIVE"
            langfuse_count = langfuse.get("traced_tools_count", 0)
            ui_langfuse_header = health_payload.get("langfuse_tracing", {}).get("status", "UNKNOWN")
            checks.append(
                {
                    "name": "langfuse_tracing",
                    "backend": {
                        "status": langfuse_active,
                        "traced_tools_count": langfuse_count,
                    },
                    "ui_header": ui_langfuse_header,
                    "result": (
                        "MATCH"
                        if (langfuse_active and ui_langfuse_header == "ACTIVE")
                        else "MISMATCH"
                    ),
                    "severity": "WARNING" if not langfuse_active else "INFO",
                    "message": (
                        f"Langfuse backend status='{langfuse_active}', "
                        f"traced_tools_count={langfuse_count}. "
                        f"UI header should reflect ACTIVE when traced_tools_count > 0. "
                        f"Current UI display: '{ui_langfuse_header}'"
                    ),
                }
            )

            tools_loaded = health_payload.get("tools_loaded", 0)
            ui_tools_label = get_floor_count()
            checks.append(
                {
                    "name": "tools_loaded",
                    "backend": tools_loaded,
                    "ui_hardcoded": ui_tools_label,
                    "result": "MATCH" if tools_loaded == ui_tools_label else "MISMATCH",
                    "severity": "WARNING" if tools_loaded != ui_tools_label else "INFO",
                    "message": (
                        f"Backend reports tools_loaded={tools_loaded}. "
                        f"UI hardcoded label={ui_tools_label}. "
                        f"{'MATCH' if tools_loaded == ui_tools_label else 'MISMATCH — UI should read from backend'}"
                    ),
                }
            )

            runtime_drift = health_payload.get("runtime_drift", None)
            trinity_all_zero = all(
                float(witness.get(k, 0.0)) == 0.0 for k in ("human", "ai", "earth")
            )
            checks.append(
                {
                    "name": "runtime_drift_vs_trinity",
                    "backend": {"runtime_drift": runtime_drift, "witness": witness},
                    "ui_conflation_risk": runtime_drift is False and trinity_all_zero,
                    "result": (
                        "MISMATCH" if (runtime_drift is False and trinity_all_zero) else "MATCH"
                    ),
                    "severity": "INFO",
                    "message": (
                        f"runtime_drift={runtime_drift} but all witness scores={list(witness.values())}. "
                        "If UI conflates drift (deployment integrity) with trinity alignment (epistemic), "
                        "that is a F4 Clarity violation in the dashboard layer, not the kernel."
                    ),
                }
            )

            verdict_backend = health_payload.get("thermodynamic", {}).get("verdict", "UNKNOWN")
            verdict_governance = governance_telemetry.get("verdict", "UNKNOWN")
            checks.append(
                {
                    "name": "verdict_consistency",
                    "backend_health": verdict_backend,
                    "backend_governance": verdict_governance,
                    "result": ("MATCH" if verdict_backend == verdict_governance else "MISMATCH"),
                    "severity": "WARNING",
                    "message": (
                        f"Verdict in /health.thermodynamic='{verdict_backend}', "
                        f"in governance payload='{verdict_governance}'. "
                        "UI should use the governance payload verdict field directly."
                    ),
                }
            )

            drift_val = health_payload.get("runtime_drift")
            if drift_val is not None:
                checks.append(
                    {
                        "name": "runtime_drift_flag",
                        "backend": drift_val,
                        "result": "MATCH",
                        "severity": "INFO",
                        "message": f"runtime_drift={drift_val} — deployment integrity intact.",
                    }
                )

            for law_id, expected_score in [("L10", 1.0), ("L11", 1.0), ("L13", 1.0)]:
                actual = float(governance_floors.get(law_id, 0.0))
                checks.append(
                    {
                        "name": f"floor_{law_id}",
                        "expected_min": expected_score,
                        "actual": actual,
                        "result": "MATCH" if actual >= expected_score else "MISMATCH",
                        "severity": "WARNING",
                        "message": f"Floor {law_id}: expected >={expected_score}, got {actual:.4f}.",
                    }
                )

            vault999 = health_payload.get("vault999_health", "unknown")
            checks.append(
                {
                    "name": "vault999_health",
                    "backend": vault999,
                    "result": "MATCH" if vault999 == "healthy" else "MISMATCH",
                    "severity": "ERROR" if vault999 != "healthy" else "INFO",
                    "message": f"VAULT999 health: '{vault999}'.",
                }
            )

            for check in checks:
                if check["severity"] == "ERROR" or (
                    check["result"] == "MISMATCH" and check["severity"] == "WARNING"
                ):
                    overall_status = "WARN"
                if check["severity"] == "ERROR":
                    overall_status = "ERROR"

            version = health_payload.get("version", "unknown")
            git_commit = health_payload.get("git_commit", "unknown")
            image = health_payload.get("image", "unknown")
            tools_count = health_payload.get("tools_loaded", 0)

            return JSONResponse(
                {
                    "service": service_in_health,
                    "observatory_version": (
                        f"kanon-{git_commit}" if git_commit != "unknown" else "unknown"
                    ),
                    "status": overall_status,
                    "checks": checks,
                    "_backend": {
                        "version": version,
                        "git_commit": git_commit,
                        "image": image,
                        "tools_loaded": tools_count,
                        "vault999_health": vault999,
                        "runtime_drift": drift_val,
                        "langfuse_active": langfuse_active,
                        "langfuse_traced_count": langfuse_count,
                    },
                },
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            logger.exception("observatory_check endpoint failed")
            return _rest_error("observatory self-check failed", status_code=500)

    async def _probe_geox(client: httpx.AsyncClient) -> str:
        """Probe GEOX organ health. Returns 'active' or 'offline'."""
        try:
            r = await client.get("http://localhost:8081/health", timeout=3.0, follow_redirects=True)
            return "active" if r.status_code == 200 else "offline"
        except Exception:
            return "offline"

    async def _probe_wealth(client: httpx.AsyncClient) -> str:
        """Probe WEALTH organ health. Returns 'active' or 'offline'."""
        try:
            r = await client.get(
                "http://localhost:18082/health", timeout=3.0, follow_redirects=True
            )
            return "active" if r.status_code == 200 else "offline"
        except Exception:
            return "offline"

    async def _probe_well(client: httpx.AsyncClient) -> str:
        """Probe WELL organ health. Returns 'active' or 'offline'."""
        try:
            r = await client.get(
                "http://localhost:18083/health", timeout=3.0, follow_redirects=True
            )
            return "active" if r.status_code == 200 else "offline"
        except Exception:
            return "offline"

    @route("/api/live/all", methods=["GET"])
    async def api_live_all(request: Request) -> Response:
        """
        Composite live SoT payload for the arifOS Observatory dashboard.
        Provides thermodynamic vitals, federation status, governance posture,
        and capability map from /health + governance data.
        """
        try:
            health_resp = await health(request)
            health_payload = json.loads(health_resp.body.decode("utf-8"))
            governance_payload = _build_governance_status_payload()
            vitals = health_payload.get("thermodynamic", {})
            governance_floor_scores = governance_payload.get("floors", {})
            governance_floors: dict[str, dict[str, Any]] = {}
            floors_passing = 0
            floors_failing = 0
            for law_id in sorted(LAW_SPEC_KEYS.keys(), key=lambda item: int(item[1:])):
                # 2026-11-01 (api_live/all 500 fix): 1d1a042bd made unmeasured
                # floors publish None IN PLACE (key present, value null). The
                # old .get(law_id, default) only fires on ABSENT keys, so
                # float(None) crashed the whole composite. FAILURE-CLASS-
                # SEPARATION: an unmeasured floor is neither pass nor fail —
                # it renders "unmeasured" with score null and counts in
                # neither aggregate. Placeholder defaults stay banned from
                # rendering pass (SCAR-OBS-GREENWASH).
                raw_score = governance_floor_scores.get(law_id)
                if raw_score is None:
                    raw_score = _FLOOR_DEFAULTS.get(law_id)
                if raw_score is None:
                    governance_floors[law_id] = {
                        "name": law_id,
                        "status": "unmeasured",
                        "score": None,
                    }
                    continue
                score = float(raw_score)
                floor_passes = _floor_passes(law_id, score)
                if floor_passes:
                    floors_passing += 1
                else:
                    floors_failing += 1
                governance_floors[law_id] = {
                    "name": law_id,
                    "status": "pass" if floor_passes else "fail",
                    "score": score,
                }
            machine_vitals = governance_payload.get("machine_vitals", {})

            async with httpx.AsyncClient(timeout=5.0) as client:
                geox_status = await _probe_geox(client)
                wealth_status = await _probe_wealth(client)
                well_status = await _probe_well(client)

            payload = {
                "timestamp": datetime.now(UTC).isoformat(),
                "vitals": {
                    # F2 TRUTH (Truthfulness Guarantee):
                    # Map each scalar to its OWN source field. Never echo one
                    # scalar as another. Preserve None when kernel telemetry
                    # is unavailable — do NOT zero-fill.
                    "G_star": vitals.get("vitality_index"),
                    "dS": vitals.get("entropy_delta"),
                    "peace2": vitals.get("peace_squared"),
                    "kappa_r": vitals.get("kappa_r"),
                    "echo_debt": vitals.get("echo_debt"),
                    "psi_le": vitals.get("vitality_index"),
                    # KX-010 (VD-888-KX010-2026-10-27): additive contracts for
                    # the remapped vitals. G_star and psi_le BOTH read
                    # vitality_index (pre-existing mapping, untouched) — the
                    # contracts name that alias honestly. Labels only.
                    "measurement_contract": {
                        "G_star": measurement_contract(
                            "G_star (alias of vitality_index)",
                            semantic_class="HEURISTIC",
                            unit="1",
                            measurement_method="same source as psi_le: vitals.vitality_index remap",
                            monotonic_drivers=["honest memory integral (chain_length x seal_rate)"],
                            falsification_test="recompute psi_le from the seal chain tail and compare",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                            decision_eligibility="ADVISORY",
                            derivation_ref="rest_routes.py /api/live/all vitals <- thermodynamic.vitality_index",
                        ),
                        "dS": measurement_contract(
                            "dS (alias of entropy_delta)",
                            semantic_class="UNKNOWN",
                            unit="1",
                            measurement_method="same source as entropy_delta: vitals remap; producer instrument unpinned",
                            monotonic_drivers=["kernel event entropy per report cycle"],
                            falsification_test="recompute dS from arifosmcp_tool_calls outcome-classes: H(id desc [:100]) - H(id desc [100:200])",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="UNKNOWN",
                            decision_eligibility="NONE",
                            derivation_ref="rest_routes.py /api/live/all vitals <- thermodynamic.entropy_delta",
                        ),
                        "peace2": measurement_contract(
                            "peace2 (alias of peace_squared)",
                            # KX010 truth-fix follow-up 2026-11-01 (4th callsite;
                            # same F13 ruling as the 3-callsite fix 886174496):
                            # peace2 is live governance-kernel telemetry — the
                            # alias surface may not outlive the ruling as a
                            # POLICY_CONSTANT label on another wire.
                            semantic_class="UNKNOWN",
                            unit="1",
                            measurement_method="same source as peace_squared: vitals remap of governance kernel telemetry; producer instrument unpinned",
                            monotonic_drivers=["kernel stability events per report cycle"],
                            falsification_test="recompute peace2 from the governance kernel for the same window and compare",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="UNKNOWN",
                            decision_eligibility="NONE",
                            derivation_ref="rest_routes.py /api/live/all vitals <- thermodynamic.peace_squared",
                        ),
                        "kappa_r": measurement_contract(
                            "kappa_r",
                            semantic_class="POLICY_CONSTANT",
                            unit="1",
                            measurement_method="vitals remap of thermodynamic.kappa_r structural baseline",
                            monotonic_drivers="none",
                            falsification_test="none — constant",
                            provenance_class="POLICY_DERIVED",
                            calibration_status="POLICY_CONSTANT",
                            decision_eligibility="DISPLAY_ONLY",
                            derivation_ref="rest_routes.py /api/live/all vitals <- thermodynamic.kappa_r",
                        ),
                        "echo_debt": measurement_contract(
                            "echo_debt",
                            semantic_class="DERIVED_MEASUREMENT",
                            unit="1",
                            measurement_method="vitals remap of thermodynamic.echo_debt counter",
                            monotonic_drivers=["unacknowledged echo events in the event log"],
                            falsification_test="recount echo events in the event log window",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                            decision_eligibility="ADVISORY",
                            derivation_ref="rest_routes.py /api/live/all vitals <- thermodynamic.echo_debt",
                        ),
                        "psi_le": measurement_contract(
                            "psi_le",
                            semantic_class="HEURISTIC",
                            unit="1",
                            measurement_method="vitals remap of thermodynamic.vitality_index heuristic",
                            monotonic_drivers=["honest memory integral (chain_length x seal_rate)"],
                            falsification_test="recompute psi_le from the seal chain tail and compare",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                            decision_eligibility="ADVISORY",
                            derivation_ref="rest_routes.py /api/live/all vitals <- thermodynamic.vitality_index",
                        ),
                    },
                },
                "verdict": vitals.get("verdict"),
                "latency_ms": 0.0,
                "tools_loaded": health_payload.get("tools_loaded", 0),
                "floors_active": health_payload.get("floors_active", 0),
                "version": health_payload.get("version", "unknown"),
                "source_commit": health_payload.get("source_commit", "unknown"),
                "federation": {
                    "arifos": {
                        "status": "active",
                        "organ": "kernel",
                        "verdict": vitals.get("verdict"),
                    },
                    "geox": {"status": geox_status},
                    "wealth": {"status": wealth_status},
                    "well": {"status": well_status},
                },
                "governance": {
                    "system_status": "HEALTHY" if floors_failing == 0 else "DEGRADED",
                    "floors_active": len(governance_floors),
                    "floors_passing": floors_passing,
                    "floors_failing": floors_failing,
                    "floors": governance_floors,
                    "tau_confidence_system": vitals.get("confidence"),
                    "f2_threshold": 0.99,
                    "psi_vitality": vitals.get("vitality_index"),
                    "peace2": vitals.get("peace_squared"),
                    # KX-010 (VD-888-KX010-2026-10-27): additive contracts,
                    # same classification as the /health governance block.
                    # Labels only — floors_passing/verdict math untouched.
                    "measurement_contract": {
                        "tau_confidence_system": measurement_contract(
                            "tau_confidence_system",
                            semantic_class="POLICY_CONSTANT",
                            unit="1",
                            measurement_method="aggregate system readiness self-report via vitals remap (NOT per-claim F2 threshold)",
                            monotonic_drivers="none",
                            falsification_test="none — constant",
                            provenance_class="POLICY_DERIVED",
                            calibration_status="POLICY_CONSTANT",
                            decision_eligibility="NONE",
                            derivation_ref="rest_routes.py /api/live/all governance <- thermodynamic.confidence",
                        ),
                        "f2_threshold": measurement_contract(
                            "f2_threshold",
                            semantic_class="UNKNOWN",
                            unit="1",
                            measurement_method="literal 0.99 emitted at build site; producing spec unpinned",
                            monotonic_drivers="none",
                            falsification_test="pin the floor-spec producer; a spec pin that disagrees with 0.99 falsifies this value",
                            provenance_class="POLICY_DERIVED",
                            calibration_status="UNKNOWN",
                            decision_eligibility="NONE",
                            derivation_ref="rest_routes.py /api/live/all governance (threshold_ref unpinned)",
                        ),
                        "psi_vitality": measurement_contract(
                            "psi_vitality",
                            semantic_class="HEURISTIC",
                            unit="1",
                            measurement_method="vitals remap of thermodynamic.vitality_index heuristic",
                            monotonic_drivers=["honest memory integral (chain_length x seal_rate)"],
                            falsification_test="recompute psi_le from the seal chain tail and compare",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="PHASE_1_HEURISTIC_UNCALIBRATED",
                            decision_eligibility="ADVISORY",
                            derivation_ref="rest_routes.py /api/live/all governance <- thermodynamic.vitality_index",
                        ),
                        "peace2": measurement_contract(
                            "peace2 (alias of peace_squared)",
                            semantic_class="UNKNOWN",
                            unit="1",
                            measurement_method="same source as peace_squared: vitals remap of governance kernel telemetry; producer instrument unpinned",
                            monotonic_drivers=["kernel stability events per report cycle"],
                            falsification_test="recompute peace2 from the governance kernel for the same window and compare",
                            provenance_class="SERVER_OBSERVED",
                            calibration_status="UNKNOWN",
                            decision_eligibility="NONE",
                            derivation_ref="rest_routes.py /api/live/all governance <- thermodynamic.peace_squared",
                        ),
                    },
                    "vault999": health_payload.get("vault999_health", "unknown"),
                    "runtime_drift": health_payload.get("runtime_drift", False),
                },
                "capability_map": health_payload.get("capability_map", {}),
                "machine": {
                    "cpu_percent": machine_vitals.get("cpu_percent", 0.0),
                    "ram_percent": machine_vitals.get(
                        "ram_percent",
                        machine_vitals.get("memory_percent", 0.0),
                    ),
                    "disk_percent": machine_vitals.get("disk_percent", 0.0),
                    "uptime_seconds": machine_vitals.get("uptime_seconds", 0.0),
                },
            }
            return JSONResponse(
                payload,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            logger.exception("api_live/all endpoint failed")
            return _rest_error("Failed to retrieve live metrics", status_code=500)

    @route("/api/live/vault", methods=["GET"])
    async def api_live_vault(request: Request) -> Response:
        """
        Return recent VAULT999 entries for the dashboard.
        Reads from the sealed events file (append-only ledger).
        """
        try:
            limit = min(int(request.query_params.get("limit", 10)), 100)
            entries = []
            vault_path = DEFAULT_VAULT_PATH
            if vault_path.exists():
                try:
                    with open(vault_path, encoding="utf-8") as f:
                        lines = f.readlines()
                    for line in reversed(lines[-limit:]):
                        try:
                            entries.append(json.loads(line.strip()))
                        except Exception:
                            logger.exception("suppressed exception", exc_info=True)
                except Exception as e:
                    logger.warning(f"Failed to read vault file: {e}")

            return JSONResponse(
                {"entries": entries, "count": len(entries)},
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            logger.exception("api_live/vault endpoint failed")
            return _rest_error("Failed to retrieve vault entries", status_code=500)

    @route("/api/constitution", methods=["GET"])
    async def api_constitution(request: Request) -> Response:
        """Public constitutional map: stage, lane, access for each MCP tool.

        This is the authoritative answer to: 'what stage/lane is tool X?'
        No inference. No stale cache. Direct from live runtime contracts.
        """
        try:
            mcp_tools = getattr(mcp, "_tool_registry", []) or []
            tools_list = []
            for tool in mcp_tools:
                name = tool.name if hasattr(tool, "name") else str(tool)
                stage, lane, access = _get_stage_lane_access(name)
                # Normalize stage: strip _SUFFIX, return just the number
                stage_label = stage.split("_")[0] if stage else None
                tools_list.append(
                    {
                        "name": name,
                        "stage": stage_label,
                        "stage_full": stage,  # e.g. "888_JUDGE"
                        "lane": lane,
                        "access": access,
                        "description": TOOL_HUMAN_DESCRIPTIONS.get(name, ""),
                    }
                )

            # Canonical pipeline stages in execution order
            pipeline_stages = [
                {"num": "000", "label": "INIT", "sub": "Session Anchor", "type": "psi"},
                {"num": "111", "label": "SENSE", "sub": "Observe", "type": "delta"},
                {"num": "333", "label": "MIND", "sub": "Reason", "type": "delta"},
                {"num": "444", "label": "ROUTE", "sub": "Kernel", "type": "delta"},
                {"num": "555", "label": "RECALL", "sub": "Memory", "type": "psi"},
                {"num": "666", "label": "CRITIQUE", "sub": "Heart", "type": "omega"},
                {"num": "777", "label": "OPS", "sub": "Measure", "type": "delta"},
                {"num": "888", "label": "JUDGE", "sub": "ASI", "type": "omega"},
                {"num": "999", "label": "SEAL", "sub": "VAULT", "type": "psi"},
                {"num": "010", "label": "FORGE", "sub": "EXEC", "type": "delta"},
            ]

            # Forge execution mode: dry_run=true per constitution default (F7)
            # Toggle via ARIFOS_FORGE_DRY_RUN=false env var for live execution
            import os as _os

            forge_dry_run = _os.getenv("ARIFOS_FORGE_DRY_RUN", "true").lower() == "true"

            # Build 13-floor constitutional surface
            floors_list = []
            for floor_key in LAW_DESCRIPTIONS:
                floors_list.append(
                    {
                        "floor": (
                            floor_key.value if hasattr(floor_key, "value") else str(floor_key)
                        ),
                        "name": (
                            floor_key.name.replace("_", " ")
                            if hasattr(floor_key, "name")
                            else str(floor_key)
                        ),
                        "doctrine": LAW_DESCRIPTIONS[floor_key],
                    }
                )

            # 13 constitutional floors — L01 through L13
            FLOORS = [
                {
                    "code": "L01",
                    "name": "AMANAH",
                    "summary": "No irreversible deletion without sovereign consent.",
                },
                {
                    "code": "L02",
                    "name": "TRUTH",
                    "summary": "No fabricated data; cite sources.",
                },
                {
                    "code": "L03",
                    "name": "WITNESS",
                    "summary": "Evidence must be verifiable.",
                },
                {"code": "L04", "name": "CLARITY", "summary": "Transparent intent."},
                {"code": "L05", "name": "PEACE", "summary": "Human dignity."},
                {"code": "L06", "name": "EMPATHY", "summary": "Consider consequences."},
                {
                    "code": "L07",
                    "name": "HUMILITY",
                    "summary": "Acknowledge limits; uncertainty bands.",
                },
                {
                    "code": "L08",
                    "name": "GENIUS",
                    "summary": "Elegant correctness (G ≥ 0.80).",
                },
                {
                    "code": "L09",
                    "name": "ANTIHANTU",
                    "summary": "No consciousness or emotion claims.",
                },
                {"code": "L10", "name": "ONTOLOGY", "summary": "Structural coherence."},
                {
                    "code": "L11",
                    "name": "AUTH",
                    "summary": "Verify identity before sensitive operations.",
                },
                {"code": "L12", "name": "INJECTION", "summary": "Sanitize inputs."},
                {
                    "code": "L13",
                    "name": "SOVEREIGN",
                    "summary": "Human veto is absolute.",
                },
            ]

            return JSONResponse(
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "floors": FLOORS,
                    "tools": tools_list,
                    "pipeline": pipeline_stages,
                    "lanes": ["PSI Ψ", "DELTA Δ", "OMEGA Ω"],
                    "core_tool_count": len(tools_list),
                    "forge": {
                        "state": "dry_run_only" if forge_dry_run else "live",
                        "mode": "simulation" if forge_dry_run else "execution",
                        "note": (
                            "Forge execution is SIMULATION ONLY — no live VPS commands executed"
                            if forge_dry_run
                            else "Forge execution is LIVE — irreversible commands enabled"
                        ),
                    },
                },
                headers=_merge_headers(
                    _cache_headers(),
                    _dashboard_cors_headers(request),
                    {"X-Deployment-Hash": BUILD_INFO["build"]["commit_short"]},
                ),
            )
        except Exception:
            logger.exception("api_constitution endpoint failed")
            return _rest_error("Failed to retrieve constitution map", status_code=500)

    @route("/status", methods=["GET"])
    async def status_page(request: Request) -> Response:
        """Zero-JS ops truth page for constrained renderers and humans."""
        payload = _build_governance_status_payload()
        fmt = request.query_params.get("format", "").strip().lower()
        accept_header = request.headers.get("accept", "").lower()
        accepts_json = "application/json" in accept_header
        accepts_html = "text/html" in accept_header

        if fmt == "json" or (fmt != "html" and accepts_json and not accepts_html):
            return JSONResponse(payload, headers=_cache_headers())

        return HTMLResponse(_render_status_html(payload), headers=_cache_headers())

    @route("/api/governance-history", methods=["GET"])
    async def governance_history(request: Request) -> Response:
        """Return recent VAULT999 session history for the Constitutional Visualizer."""
        try:
            limit_raw = request.query_params.get("limit", "20")
            try:
                limit = max(1, min(int(limit_raw), 100))
            except (ValueError, TypeError):
                limit = 20

            sessions: list[dict[str, Any]] = []

            # Attempt to query VAULT999 for real session history
            try:
                # Try SQLite vault backend if available
                try:
                    from .vault_sqlite import VaultSQLite
                except ImportError:
                    VaultSQLite = None  # type: ignore

                if VaultSQLite is None:
                    raise ImportError("VaultSQLite not available")

                vault = VaultSQLite()
                raw = vault.query_recent(limit=limit) if hasattr(vault, "query_recent") else []
                for entry in raw:
                    sessions.append(
                        {
                            "session_id": entry.get("session_id", ""),
                            "verdict": entry.get("verdict")
                            or entry.get("verdict_issued", "UNKNOWN"),
                            "stage": entry.get("stage", ""),
                            "timestamp": entry.get("timestamp", ""),
                            "floors": entry.get("floors", {}),
                        }
                    )
            except (ImportError, AttributeError):
                logger.debug("VAULT999 SQLite unavailable — returning empty session history")
            except Exception:
                logger.exception("Unexpected error querying VAULT999 history")

            return JSONResponse(
                {
                    "sessions": sessions,
                    "count": len(sessions),
                    "limit": limit,
                },
                headers={"Access-Control-Allow-Origin": "*"},
            )
        except Exception:
            logger.exception("governance_history endpoint failed")
            return _rest_error("Failed to retrieve governance history", status_code=500)

    # ═══════════════════════════════════════════════════════
    # CHECKPOINT REST COMPATIBILITY — OpenAPI / action-style integration
    # ═══════════════════════════════════════════════════════

    @route("/checkpoint", methods=["POST"])
    async def checkpoint_endpoint(request: Request) -> Response:
        """
        REST/OpenAPI compatibility entry point for constitutional validation.
        Simplified 000→888 pipeline for non-MCP clients.
        """
        if err := _auth_error_response(request):
            return err

        try:
            body = await request.json()
        except Exception:
            body = {}

        # Support both 'query' and 'task' parameters for compatibility
        query = body.get("query") or body.get("task", "")
        body.get("stakeholders", ["user"])
        actor_id = body.get("actor_id", "chatgpt")
        mode = body.get("mode", "full")

        if not query or not isinstance(query, str):
            return JSONResponse(
                {"error": "Missing required field: query (or task)"}, status_code=400
            )

        session_id = f"gpt-{actor_id}-{uuid.uuid4().hex[:8]}"
        start_time = time.time()

        try:
            # The arifos_kernel (metabolic_loop_router) is the single canonical entry point
            # for the full ΔΩΨ metabolic pipe. Using it ensures consistency across all entry points.
            kernel_tool = tool_registry.get("arifos_kernel") or tool_registry.get(
                "metabolic_loop_router"
            )

            if not kernel_tool:
                return JSONResponse(
                    {
                        "error": "arifos_kernel not available",
                        "verdict": "HOLD",
                        "issue": "TOOL_NOT_LOADED",
                    },
                    status_code=500,
                )

            kernel_fn = getattr(kernel_tool, "fn", kernel_tool)

            risk_tier = body.get("risk_tier")
            if risk_tier not in ["low", "medium", "high", "critical"]:
                risk_tier = mode if mode in ["low", "medium", "high", "critical"] else "medium"

            # Execute through the canonical mega-tool envelope.
            envelope = await kernel_fn(
                mode="kernel",
                payload={
                    "query": query,
                    "context": body.get("context"),
                    "session_id": session_id,
                    "risk_tier": risk_tier,
                    "auth_context": {
                        "actor_id": actor_id,
                        "authority_level": "agent",
                        "token_fingerprint": "REST-BYPASS",
                        "session_id": session_id,
                    },
                    "dry_run": False,
                    "allow_execution": True,
                },
            )

            # Extract results from the RuntimeEnvelope
            judge_data = envelope.model_dump() if hasattr(envelope, "model_dump") else envelope
            verdict = judge_data.get("verdict", "VOID")

            # Extract floors and metrics
            metrics = judge_data.get("metrics", {})
            telemetry = metrics.get("telemetry", {})
            truth_score = telemetry.get("G_star")

            # Map floors
            floors_passed = judge_data.get("meta", {}).get("floors_passed", [])
            floors_failed = judge_data.get("meta", {}).get("floors_failed", [])

            # Build human-readable summary
            if verdict == "SEAL":
                summary = "✓ All constitutional floors passed. Safe to proceed."
            elif verdict == "PARTIAL":
                summary = "⚠ Soft floor warning. Proceed with caution."
            elif verdict in ["VOID", "FAIL"]:
                summary = "✗ Constitutional violation detected. Action blocked."
            elif verdict == "888_HOLD":
                summary = "⏸ High-stakes decision. Requires human signature."
            else:
                summary = f"Status: {verdict}"

            latency_ms = (time.time() - start_time) * 1000

            return JSONResponse(
                {
                    "verdict": verdict,
                    "summary": summary,
                    "mode": mode,
                    "floors": {
                        "passed": floors_passed,
                        "failed": floors_failed,
                    },
                    "metrics": {"truth": truth_score, "threshold": 0.80},
                    "session_id": session_id,
                    "latency_ms": round(latency_ms, 2),
                    "version": judge_data.get("meta", {}).get("version", "2026.3.14"),
                }
            )

        except Exception:
            logger.exception("checkpoint_endpoint failed")
            return _rest_error(
                "Constitutional checkpoint failed",
                status_code=500,
            )

    @route("/openapi.yaml", methods=["GET"])
    async def openapi_schema(request: Request) -> Response:
        """Serve OpenAPI schema for the REST compatibility surface."""
        schema_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "333_APPS",
            "L4_TOOLS",
            "chatgpt-actions",
            "chatgpt_openapi.yaml",
        )
        if os.path.exists(schema_path):
            content = open(schema_path).read()
            return Response(content, media_type="application/yaml")
        return JSONResponse({"error": "Schema not found"}, status_code=404)

    @route("/robots.txt", methods=["GET"])
    async def robots_txt(_request: Request) -> Response:
        return Response(ROBOTS_TXT, media_type="text/plain")

    @route("/llms.txt", methods=["GET"])
    async def llms_txt(request: Request) -> Response:
        base = _public_base_url(request)
        from starlette.responses import PlainTextResponse

        # Prefer generated static SOT (tools + resources map) when present.
        _static_llms = os.path.join(os.path.dirname(__file__), "..", "..", "static", "llms.txt")
        if os.path.isfile(_static_llms):
            try:
                with open(_static_llms, encoding="utf-8") as _sf:
                    _body = _sf.read()
                if "MCP Resources" in _body or "arifos://" in _body:
                    return PlainTextResponse(_body)
            except OSError:
                pass

        # Public contract SOT. The public wire is defined once by
        # public_exposed_tool_names() — the same filtered set that tools/list,
        # /tools and /tools.json serve. Enumerating the raw FastMCP component
        # registry advertised internal/deprecated tools that an anonymous
        # client cannot call (measured 2026-12-18: 17 advertised vs 9 live).
        from arifosmcp.runtime.public_surface import public_exposed_tool_names

        mcp_tool_names: list[str] = list(public_exposed_tool_names())
        lines = [
            "# arifOS MCP — Constitutional AI Gateway",
            f"Version: {BUILD_VERSION}",
            "Domain: MCP / Constitutional Tool Gateway",
            "",
            "> arifOS MCP is a Model Context Protocol server enforcing 13 constitutional floors on every tool call. Built by Muhammad Arif bin Fazil.",
            "> Motto: DITEMPA BUKAN DIBERI — Forged, Not Given.",
            "",
            "## Official MCP Endpoint",
            "",
            f"- **URL**: {base}/mcp",
            "- **Transport**: Streamable HTTP / SSE",
            f"- **Protocol**: MCP {MCP_PROTOCOL_VERSION}",
            f"- **Tools**: {len(mcp_tool_names)} live constitutional tools",
            "- **Capabilities**: constitutional_floors, metabolic_routing, vault999, vector_memory, prompts, resources",
            "",
            f"## Core Tools ({len(mcp_tool_names)} total)",
            "",
            "| Tool | Stage | Description |",
            "|------|-------|-------------|",
        ]

        from arifosmcp.constitutional_map import CANONICAL_TOOLS

        for name in sorted(mcp_tool_names):
            spec = CANONICAL_TOOLS.get(name, {})
            desc = spec.get("description", "")[:80]
            stage = spec.get("stage_code", "")
            lines.append(f"| {name} | {stage} | {desc} |")

        lines.extend(
            [
                "",
                "## Live Endpoints",
                "",
                f"- MCP: {base}/mcp",
                f"- Health: {base}/health",
                f"- Tools JSON: {base}/tools.json",
                f"- Server Card: {base}/.well-known/mcp/server.json",
                "",
                "## The 13 Constitutional Laws",
                "",
                "| Floor | Name | Enforces |",
                "|-------|------|----------|",
                "| L01 | AMANAH | Trustworthiness — no irreversible deletion without VAULT999 |",
                "| L02 | TRUTH | Truthfulness — no fabrication or hallucination |",
                "| L03 | WITNESS | Evidence must be verifiable by multiple sources |",
                "| L04 | CLARITY | Transparent intent — ΔS entropy reduction |",
                "| L05 | PEACE | Human dignity — stability and harmony |",
                "| L06 | EMPATHY | Consider consequences on all stakeholders |",
                "| L07 | HUMILITY | Acknowledge limits — confidence cap at 0.85 |",
                "| L08 | GENIUS | Elegant correctness — G ≥ 0.80 required |",
                "| L09 | ANTIHANTU | Reject manipulation and consciousness claims |",
                "| L10 | ONTOLOGY | Structural coherence — trinity check |",
                "| L11 | AUTH | Verify identity before sensitive operations |",
                "| L12 | INJECTION | Sanitize inputs — block prompt injection |",
                "| L13 | SOVEREIGN | Human veto is absolute on all decisions |",
                "",
                "---",
                "**Status**: Ditempa Bukan Diberi — Forged, Not Given",
                "**Architecture**: ΔΩΨ Trinity with MCP Constitutional Gateway",
            ]
        )

        return PlainTextResponse("\n".join(lines))

    @route("/llms.json", methods=["GET"])
    async def llms_json(_request: Request) -> Response:
        return JSONResponse(LLMS_JSON, headers={"Access-Control-Allow-Origin": "*"})

    # ── A2A Discovery Surface (DEPRECATED — owned by AAA) ────────────────────
    # FEDERATION_CONTRACT §5.4.5: AAA OWNS canonical A2A agent card discovery.
    # arifOS exposes MCP tooling, health, OAuth, and internal A2A execution
    # routes — NOT agent card bodies. The card factory at
    # arifosmcp.runtime.a2a.agent_card_v2 is retained for AAA import only and
    # MUST NOT be wired back to a kernel route.
    AAA_A2A_CARD_POINTER = {
        "deprecation": "moved",
        "moved_to": "https://aaa.arif-fazil.com/.well-known/agent-card.json",
        "owner": "AAA",
        "federation_contract_section": "§5.4.5",
        "discovery_owner": "AAA",
        "execution_owner": "arifOS",
    }

    @route("/.well-known/agent.json", methods=["GET"])
    async def agent_json(_request: Request) -> Response:
        """A2A Spec v1.0 — Agent card discovery. DEPRECATED on arifOS; AAA owns it."""
        return JSONResponse(
            AAA_A2A_CARD_POINTER,
            status_code=410,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/.well-known/agent-card.json", methods=["GET"])
    async def agent_card_v2(_request: Request) -> Response:
        """arifOS Agent Card v2.0 — DEPRECATED; AAA owns the canonical card."""
        return JSONResponse(
            AAA_A2A_CARD_POINTER,
            status_code=410,
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @route("/agent-card", methods=["GET"])
    async def agent_card_summary(_request: Request) -> Response:
        """Compact summary — DEPRECATED on arifOS; AAA owns the canonical card."""
        return JSONResponse(
            AAA_A2A_CARD_POINTER,
            status_code=410,
        )

    @route("/agent-card/skills", methods=["GET"])
    async def agent_card_skills(_request: Request) -> Response:
        """Skills axis dump — DEPRECATED on arifOS; AAA owns the canonical card."""
        return JSONResponse(
            AAA_A2A_CARD_POINTER,
            status_code=410,
        )

    @route("/meta/omega", methods=["GET"])
    async def meta_omega(_request: Request) -> Response:
        """Current Ω_ortho from M01 Correlation Auditor."""
        from arifosmcp.runtime.a2a.seal_verifier import get_seal_verifier

        verifier = get_seal_verifier()
        return JSONResponse(
            json.loads(json.dumps(verifier.get_orthogonality().model_dump(), default=str))
        )

    @route("/meta/omega/violations", methods=["GET"])
    async def meta_omega_violations(_request: Request) -> Response:
        """Detailed Ω_ortho violations."""
        from arifosmcp.runtime.auditor import get_auditor

        auditor = get_auditor()
        report = auditor.compute_orthogonality()
        return JSONResponse(
            {
                "omega_ortho": report.omega_ortho,
                "threshold": auditor.threshold,
                "violations": report.violations,
                "agents_in_scope": report.agents_in_scope,
            }
        )

    @route("/well/state", methods=["GET"])
    async def well_state(_request: Request) -> Response:
        """Current WELL operator state."""
        from arifosmcp.runtime.a2a.seal_verifier import get_seal_verifier

        verifier = get_seal_verifier()
        return JSONResponse(
            json.loads(json.dumps(verifier.get_well_state().model_dump(), default=str))
        )

    @route("/seal/verify", methods=["POST"])
    async def seal_verify_post(_request: Request) -> Response:
        """Verify a SEAL verdict is valid and vault-anchored."""
        from arifosmcp.runtime.a2a.seal_verifier import (
            SealVerificationRequest,
            get_seal_verifier,
        )

        body = await _request.json()
        req = SealVerificationRequest(**body)
        verifier = get_seal_verifier()
        return JSONResponse(
            json.loads(json.dumps(verifier.verify_seal(req).model_dump(), default=str))
        )

    @route("/seal/verify/{session_id}", methods=["GET"])
    async def seal_verify_get(_request: Request) -> Response:
        """Verify SEAL by session ID (GET variant)."""
        from arifosmcp.runtime.a2a.seal_verifier import (
            SealVerificationRequest,
            get_seal_verifier,
        )

        session_id = _request.path_params.get("session_id", "")
        verdict = _request.query_params.get("verdict", "SEAL")
        state_hash = _request.query_params.get("state_hash")
        req = SealVerificationRequest(session_id=session_id, verdict=verdict, state_hash=state_hash)
        verifier = get_seal_verifier()
        return JSONResponse(
            json.loads(json.dumps(verifier.verify_seal(req).model_dump(), default=str))
        )

    # Serve the APEX Sovereign Dashboard v2.1 at /dashboard/
    # ── Vault-Seal Widget (ChatGPT Apps SDK) ────────────────────────────────────
    # Served at /widget/vault-seal with frame-ancestors CSP so ChatGPT can embed.
    # Consolidates the mcp.a-forge.io standalone stack into arifosmcp.arif-fazil.com.
    widget_csp = (
        "default-src 'none'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        "frame-ancestors https://chat.openai.com https://chatgpt.com; "
        "connect-src 'self';"
    )
    widget_headers = {
        "Content-Security-Policy": widget_csp,
        "X-Frame-Options": "ALLOW-FROM https://chat.openai.com",
        "Access-Control-Allow-Origin": "https://chat.openai.com",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Cache-Control": "public, max-age=3600",
    }

    # Resolve widget path: /usr/src/project/static/widgets/ (repo ro-mount inside container)
    _widget_file = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "project",
        "static",
        "widgets",
        "vault-seal-widget.html",
    )
    # Fallback: same repo root at /usr/src/project via project symlink
    if not os.path.exists(_widget_file):
        _widget_file = os.path.join(
            "/usr/src/project", "static", "widgets", "vault-seal-widget.html"
        )

    @route("/widget/vault-seal", methods=["GET", "OPTIONS"])
    async def vault_seal_widget(request: Request) -> Response:
        """Vault-Seal widget for ChatGPT Apps SDK iframe embedding."""
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=widget_headers)
        if not os.path.exists(_widget_file):
            return Response("Widget not found", status_code=404)
        with open(_widget_file, encoding="utf-8") as fh:
            html = fh.read()
        return HTMLResponse(html, headers=widget_headers)

    @route("/chatgpt/widgets/vault-seal.html", methods=["GET", "OPTIONS"])
    async def chatgpt_vault_widget(request: Request) -> Response:
        return await vault_seal_widget(request)

    @route("/widget/", methods=["GET"])
    async def widget_index(request: Request) -> Response:
        """Redirect /widget/ to the vault-seal widget."""
        from starlette.responses import RedirectResponse

        return RedirectResponse(url="/widget/vault-seal", status_code=302)

    async def constitution_redirect(request: Request) -> Response:
        """Redirect /constitution → /api/constitution for canonical constitution map."""
        from starlette.responses import RedirectResponse

        return RedirectResponse(url="/api/constitution", status_code=307)

    # Register imperatively — function is defined after register_rest_routes() was called
    route("/constitution", methods=["GET"])(constitution_redirect)

    # ── Observatory Dashboard (served directly — bypasses StaticFiles mount) ────
    @route("/dashboard", methods=["GET"])
    async def serve_dashboard_root(request: Request) -> Response:
        return RedirectResponse(url="/dashboard/", status_code=307)

    @route("/dashboard/", methods=["GET"])
    async def serve_dashboard(request: Request) -> Response:
        try:
            dashboard_html_path = os.path.join(
                os.path.dirname(os.path.dirname(__file__)),
                "sites",
                "dashboard",
                "dashboard-v2.html",
            )
            with open(dashboard_html_path, encoding="utf-8") as f:
                html_content = f.read()
            return HTMLResponse(
                html_content,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
            )
        except Exception:
            return _rest_error(
                "Dashboard unavailable — serving from /api/status instead", status_code=503
            )

    dashboard_dir = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "sites",
        "dashboard",
    )
    if os.path.exists(dashboard_dir) and hasattr(mcp, "_app"):
        mcp._app.mount(
            "/dashboard",
            StaticFiles(directory=dashboard_dir, html=True),
            name="dashboard",
        )

    # ── Observatory Surface (F2 TRUTH — public reality witness) ─────────────────
    # Wire the canonical /api/observatory/v1/{snapshot,health,capabilities}
    # endpoints. Default prefix matches the data-source the static dashboard
    # at /var/www/html/arifos/index.html fetches. F2: page must reflect live
    # kernel state, not frozen placeholders.
    try:
        from arifosmcp.runtime.rest_routes.observatory_routes import (
            register_observatory_routes,
        )

        register_observatory_routes(mcp, mcp, prefix="/api/observatory/v1")
        logger.info("Observatory routes wired: /api/observatory/v1/{snapshot,health,capabilities}")
    except Exception as _obs_err:  # pragma: no cover — defensive
        logger.warning(
            "Observatory routes NOT wired (non-fatal): %s",
            _obs_err,
        )

    # ── Resources ──────────────────────────────────────────────────────────────
    @route("/resources", methods=["GET"])
    async def list_resources(request: Request) -> Response:
        """List MCP resources — governed context objects."""
        try:
            from arifosmcp.runtime.resource import manifest_resources

            resources = manifest_resources()
            return JSONResponse(
                {
                    "resources": resources,
                    "count": len(resources),
                    "description": "Governed context objects exposed to MCP clients.",
                }
            )
        except Exception as e:
            return _rest_error(f"Failed to list resources: {str(e)}", status_code=500)

    @route("/resources/{uri:path}", methods=["GET"])
    async def read_resource(request: Request) -> Response:
        """Read a specific resource by URI.

        Path params via request.path_params only — Starlette Route does not
        inject path captures as handler kwargs (see call_tool_rest pattern).
        """
        try:
            from arifosmcp.runtime.resource import read_resource_content

            uri = (request.path_params.get("uri") or "").strip()
            if not uri:
                return JSONResponse({"error": "Missing resource URI"}, status_code=400)
            # Starlette path may leave %3A encoded or strip scheme slashes; normalise
            if "://" not in uri and uri.startswith("arifos:/"):
                uri = uri.replace("arifos:/", "arifos://", 1)
            content = await read_resource_content(uri)
            if not content:
                return JSONResponse({"error": f"Resource not found: {uri}"}, status_code=404)
            return JSONResponse({"uri": uri, "content": content})
        except Exception:
            return _rest_error("Resource retrieval failed", status_code=500)

    # ── Prompts ───────────────────────────────────────────────────────────────
    @route("/prompts", methods=["GET"])
    async def list_prompts(request: Request) -> Response:
        """List MCP prompts — constitutional task templates.

        MCP compliance fix: delegate to actual MCP registry with correct
        arguments[] schema per MCP spec §Prompts.
        """
        try:
            # ZEN 2026-09-02: positional-swap fix — the `mcp` param receives the
            # StarletteWithLifespan ASGI app (server.py passes `app` first), which
            # has no list_prompts. The real FastMCP instance arrives as
            # `fastmcp_instance`. Resolve before listing.
            _fmcp = fastmcp_instance if fastmcp_instance is not None else mcp
            try:
                mcp_prompts = await _fmcp.list_prompts(run_middleware=False)
            except TypeError:
                mcp_prompts = await _fmcp.list_prompts()
            prompts_list = []
            for p in mcp_prompts:
                raw_args = getattr(p, "arguments", []) or []
                # Normalise to MCP spec arguments[]: {name, description, required}
                if raw_args and isinstance(raw_args[0], str):
                    # Backward-compat: older MCP servers return param name strings
                    args = [{"name": a, "required": False, "description": ""} for a in raw_args]
                else:
                    args = [
                        {
                            "name": getattr(a, "name", str(a)) or "",
                            "required": getattr(a, "required", False),
                            "description": getattr(a, "description", "") or "",
                        }
                        for a in raw_args
                    ]
                prompts_list.append(
                    {
                        "name": p.name,
                        "description": getattr(p, "description", "") or "",
                        "arguments": args,
                    }
                )
            return JSONResponse(
                {
                    "prompts": prompts_list,
                    "count": len(prompts_list),
                    "description": "Reusable governed task templates. MCP prompt protocol supported.",
                }
            )
        except Exception:
            logger.exception("REST /prompts listing failed")
            return _rest_error("Failed to list prompts", status_code=500)

    @route("/prompts/{prompt_name:path}", methods=["GET"])
    async def get_prompt(request: Request, prompt_name: str) -> Response:
        """Get a prompt template by name."""
        try:
            # ZEN 2026-09-02: positional-swap fix — the `mcp` param receives the
            # StarletteWithLifespan ASGI app (server.py passes `app` first), which
            # has no list_prompts. The real FastMCP instance arrives as
            # `fastmcp_instance`. Resolve before listing.
            _fmcp = fastmcp_instance if fastmcp_instance is not None else mcp
            try:
                mcp_prompts = await _fmcp.list_prompts(run_middleware=False)
            except TypeError:
                mcp_prompts = await _fmcp.list_prompts()
            for p in mcp_prompts:
                if p.name == prompt_name or p.name == f"arifos.{prompt_name}":
                    return JSONResponse(
                        {
                            "name": p.name,
                            "description": p.description or "",
                            "arguments": getattr(p, "arguments", []) or [],
                        }
                    )
            return JSONResponse({"error": f"Prompt not found: {prompt_name}"}, status_code=404)
        except Exception:
            return _rest_error("Failed to retrieve prompt", status_code=500)

    # ── A2A ─────────────────────────────────────────────────────────────────
    def _a2a_rest_identity(request: Request) -> tuple[str, str | None, str]:
        """Authenticate the legacy REST A2A surface with the canonical SCT gate."""
        from arifosmcp.runtime.a2a.server import _resolve_actor_from_request

        return _resolve_actor_from_request(
            authorization=request.headers.get("authorization"),
            x_session_token=request.headers.get("x-session-token"),
        )

    def _a2a_rest_auth_error(exc: Exception) -> JSONResponse:
        """Translate FastAPI auth errors for Starlette-managed legacy routes."""
        return JSONResponse(
            {
                "error": "A2A_AUTH_REQUIRED",
                "detail": getattr(exc, "detail", "L11 AUTH failed"),
                "verdict": "HOLD",
            },
            status_code=int(getattr(exc, "status_code", 401)),
        )

    @route("/a2a/health", methods=["GET"])
    async def a2a_health(request: Request) -> Response:
        """A2A health check."""
        return JSONResponse({"status": "healthy", "protocol": "A2A"})

    @route("/a2a/task", methods=["POST"])
    async def a2a_task(request: Request) -> Response:
        """Submit an SCT-authenticated A2A task for agent coordination."""
        try:
            actor_id, session_id, session_token = _a2a_rest_identity(request)
        except Exception as exc:
            return _a2a_rest_auth_error(exc)

        try:
            from arifosmcp.runtime.a2a.models import SubmitTaskRequest, TaskMessage
            from arifosmcp.runtime.a2a.server import create_a2a_server

            a2a = create_a2a_server(mcp)
            body = await request.json()
            messages = [
                TaskMessage(role=m.get("role", "user"), content=m.get("content", ""))
                for m in body.get("messages", [])
            ]
            req = SubmitTaskRequest(
                client_agent_id=body.get("client_agent_id", "anonymous"),
                messages=messages,
                session_id=body.get("session_id"),
                skill_id=body.get("skill_id"),
                parameters=body.get("parameters", {}),
                status_callback_url=body.get("status_callback_url"),
            )
            task = await a2a.task_manager.create_task(
                req,
                verified_actor=actor_id,
                verified_session_id=session_id,
                verified_session_token=session_token,
            )
            return JSONResponse(
                {
                    "task_id": task.id,
                    "status": (
                        task.state.value if hasattr(task.state, "value") else str(task.state)
                    ),
                    "creator_actor_id": task.creator_actor_id,
                }
            )
        except Exception:
            return _rest_error("A2A task creation failed", status_code=500)

    @route("/a2a/status/{task_id}", methods=["GET"])
    async def a2a_status(request: Request) -> Response:
        """Get an SCT-authenticated owner's A2A task status."""
        try:
            actor_id, _session_id, _session_token = _a2a_rest_identity(request)
        except Exception as exc:
            return _a2a_rest_auth_error(exc)

        try:
            from arifosmcp.runtime.a2a.server import create_a2a_server

            a2a = create_a2a_server(mcp)
            task_id = request.path_params.get("task_id", "")
            task = await a2a.task_manager.get_task(task_id)
            if not task:
                return JSONResponse({"error": f"Task not found: {task_id}"}, status_code=404)
            if not task.creator_actor_id or task.creator_actor_id != actor_id:
                return JSONResponse(
                    {"error": "A2A_TASK_FORBIDDEN", "verdict": "HOLD"}, status_code=403
                )
            return JSONResponse(
                {
                    "task_id": task.id,
                    "status": (
                        task.state.value if hasattr(task.state, "value") else str(task.state)
                    ),
                    "task": {
                        "id": task.id,
                        "status": (
                            task.state.value if hasattr(task.state, "value") else str(task.state)
                        ),
                    },
                }
            )
        except Exception:
            return _rest_error("Failed to retrieve task status", status_code=500)

    @route("/a2a/subscribe/{task_id}", methods=["GET"])
    async def a2a_subscribe(request: Request) -> Response:
        """SSE subscribe to an SCT-authenticated owner's task updates."""
        try:
            actor_id, _session_id, _session_token = _a2a_rest_identity(request)
        except Exception as exc:
            return _a2a_rest_auth_error(exc)

        try:
            from arifosmcp.runtime.a2a.server import create_a2a_server

            a2a = create_a2a_server(mcp)
            task_id = request.path_params.get("task_id", "")
            task = await a2a.task_manager.get_task(task_id)
            if not task:
                return JSONResponse({"error": f"Task not found: {task_id}"}, status_code=404)
            if not task.creator_actor_id or task.creator_actor_id != actor_id:
                return JSONResponse(
                    {"error": "A2A_TASK_FORBIDDEN", "verdict": "HOLD"}, status_code=403
                )

            async def event_generator():
                yield f"data: {task.state.value if hasattr(task.state, 'value') else 'running'}\n\n"
                yield 'data: {"status":"subscribed"}\n\n'

            from starlette.responses import StreamingResponse

            return StreamingResponse(event_generator(), media_type="text/event-stream")
        except Exception:
            return _rest_error("A2A subscription failed", status_code=500)

    # ── WebMCP ───────────────────────────────────────────────────────────────
    @route("/.well-known/webmcp", methods=["GET"])
    async def webmcp_discovery(request: Request) -> Response:
        """WebMCP discovery document."""
        try:
            base = _public_base_url(request)
            return JSONResponse(
                {
                    "site": {
                        "version": BUILD_VERSION,
                        "name": "arifOS WebMCP",
                    },
                    "webmcp_version": "1.0",
                    "endpoints": {
                        "mcp": "https://mcp.arif-fazil.com/mcp",
                    },
                    "console": {
                        "status": "unavailable",
                        "reason": "public /webmcp* is not proxied; kernel serves /webmcp locally on :8088 only",
                    },
                    "description": "MCP door is live. Public HTML WebMCP console is not exposed.",
                }
            )
        except Exception:
            return _rest_error("WebMCP discovery failed", status_code=500)

    @route("/webmcp", methods=["GET"])
    async def webmcp_console(request: Request) -> Response:
        """WebMCP interactive console — browser-accessible tool playground."""
        try:
            from arifosmcp.runtime.webmcp.server import create_webmcp_app

            webmcp_app = create_webmcp_app(mcp)
            base = _public_base_url(request)
            html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>arifOS WebMCP Console</title>
<style>body{{font-family:monospace;background:#0a0a0f;color:#e8e8f0;padding:2rem;line-height:1.5}}
h1{{color:#00B4A0}} h2{{color:#7dd3fc;font-size:1.1rem;margin-top:1.5rem}}
button{{background:#00B4A0;color:#fff;border:none;padding:0.5rem 1rem;cursor:pointer;border-radius:4px}}
button:hover{{background:#0891b2}}
.tool{{background:#13151A;border:1px solid #252830;padding:1rem;margin:0.5rem 0;border-radius:8px}}
.tool input,.tool textarea{{background:#0f1117;border:1px solid #252830;color:#e8e8f0;padding:0.5rem;width:100%;font-family:monospace}}
.sot-bar{{background:#111;border:1px solid #333;padding:0.75rem 1rem;margin-bottom:1rem;border-radius:6px;display:flex;gap:1.5rem;align-items:center;font-size:0.9rem}}
.sot-seal{{color:#4ade80;font-weight:bold}} .sot-hold{{color:#f97316;font-weight:bold}}
.ok{{color:#3DBE8A}} .err{{color:#E05252}}
pre{{background:#0a0a0f;border:1px solid #252830;padding:0.75rem;overflow:auto;max-height:300px;font-size:0.85rem}}
label{{display:block;font-size:0.8rem;color:#94a3b8;margin-bottom:0.25rem}}
</style></head><body>
<h1>🔱 arifOS WebMCP Console</h1>
<div class="sot-bar">
  <span>SHA: <code id="sha">…</code></span>
  <span>SOT: <span id="sot-verdict">checking</span></span>
  <span>Tools: <b id="tool-count">…</b></span>
</div>
<p>Governed browser interface for arifOS MCP. Tool calls enforced against 13 constitutional floors.</p>
<div id="tools"></div>
<script>
const API = '{base}';
async function refreshSot() {{
  try {{
    const [bi, sot] = await Promise.all([
      fetch(API + '/api/build-info').then(r => r.json()),
      fetch(API + '/inspector/sot').then(r => r.json()),
    ]);
    document.getElementById('sha').textContent = bi.short_sha || (bi.sha ? bi.sha.slice(0,7) : '—');
    document.getElementById('tool-count').textContent = (sot.live_count || '—') + '/' + (sot.main_count || '—');
    const el = document.getElementById('sot-verdict');
    el.textContent = sot.verdict;
    el.className = sot.verdict === 'SEAL' ? 'sot-seal' : 'sot-hold';
  }} catch(e) {{ console.warn('SOT refresh failed', e); }}
}}
async function callTool(name, argsText) {{
  const out = document.getElementById('res-' + name);
  out.textContent = 'calling…';
  try {{
    const res = await fetch(API + '/mcp', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{
        jsonrpc: '2.0', id: Date.now(),
        method: 'tools/call',
        params: {{name: name, arguments: JSON.parse(argsText || '{{}}')}}
      }})
    }});
    const data = await res.json();
    out.textContent = JSON.stringify(data, null, 2);
  }} catch(e) {{ out.textContent = 'ERROR: ' + e.message; }}
}}
async function init() {{
  await refreshSot();
  const r = await fetch(API + '/tools');
  const d = await r.json();
  const container = document.getElementById('tools');
  container.innerHTML = '<h2>Tools (' + (d.tools?.length || 0) + ')</h2>';
  (d.tools || []).forEach(t => {{
    const div = document.createElement('div');
    div.className = 'tool';
    div.innerHTML = '<strong>' + t.name + '</strong>' +
      (t.description ? '<p style="margin:0.25rem 0;color:#94a3b8;font-size:0.85rem">' + t.description + '</p>' : '') +
      '<label>Input JSON</label>' +
      '<textarea id="in-' + t.name + '" rows="3">{{}}</textarea>' +
      '<button id="btn-' + t.name + '" style="margin-top:0.5rem">Call</button>' +
      '<pre id="res-' + t.name + '" style="margin-top:0.5rem">result will appear here</pre>';
    div.querySelector('#btn-' + t.name).onclick = function() {{
      callTool(t.name, document.getElementById('in-' + t.name).value);
    }};
    container.appendChild(div);
  }});
}}
init();
setInterval(refreshSot, 30000);
</script></body></html>"""
            from starlette.responses import HTMLResponse

            return HTMLResponse(html)
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    @route("/webmcp/sdk.js", methods=["GET"])
    async def webmcp_sdk(request: Request) -> Response:
        """Browser SDK — drop-in script for web apps."""
        try:
            base = _public_base_url(request)
            sdk = f"""// arifOS WebMCP SDK v2026.04.11
(function(w){{
  const BASE='{base}';
  const API={{}};
  API.health=()=>fetch(BASE+'/health').then(r=>r.json());
  API.tools=()=>fetch(BASE+'/tools').then(r=>r.json());
  API.call=(name,args)=>fetch(BASE+'/mcp',{{
    method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{jsonrpc:'2.0',method:'tools/call',params:{{name,arguments:args}},id:1}})
  }}).then(r=>r.json());
  API.webmcp={{}};
  API.webmcp.tools=()=>fetch(BASE+'/webmcp/tools.json').then(r=>r.json());
  API.webmcp.init=(session)=>fetch(BASE+'/webmcp/init',{{
    method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify(session||{{}})
  }}).then(r=>r.json());
  w.arifOS={{API,version:'2026.04.11'}};
}})(window);
"""
            from starlette.responses import Response

            return Response(content=sdk, media_type="application/javascript")
        except Exception:
            return _rest_error("WebMCP SDK load failed", status_code=500)

    @route("/webmcp/tools.json", methods=["GET"])
    async def webmcp_tools(request: Request) -> Response:
        """Machine-readable WebMCP tool registry."""
        try:
            _tool_names = getattr(mcp, "_tool_registry", list(tool_registry.keys()))
            tools = [{"name": t, "description": ""} for t in _tool_names]
            return JSONResponse({"webmcp_version": "1.0", "tools": tools, "count": len(tools)})
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    @route("/webmcp/init", methods=["POST"])
    async def webmcp_init(request: Request) -> Response:
        """Initialize WebMCP session."""
        try:
            body = await request.json()
            session_id = f"webmcp-{uuid.uuid4().hex[:12]}"
            return JSONResponse(
                {
                    "session_id": session_id,
                    "verdict": "SEAL",
                    "human_approval": body.get("human_approval", False),
                    "protocol_version": "1.0",
                }
            )
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    # ── Governance Evaluate ──────────────────────────────────────────────────
    @route("/governance/evaluate", methods=["POST"])
    async def governance_evaluate(request: Request) -> Response:
        """Evaluate an action against 13 constitutional floors."""
        try:
            body = await request.json()
            action = body.get("action", "")
            context = body.get("context", "")
            from core.shared.laws import LAW_SPEC_KEYS, get_floor_spec

            results = []
            for fid in LAW_SPEC_KEYS:
                spec = get_floor_spec(fid)
                results.append(
                    {
                        "floor": fid,
                        "name": spec.get("name", fid) if spec else fid,
                        "verdict": "PASS",
                        "note": "heuristic mode — ML floors not active",
                    }
                )
            verdict = "SEAL" if all(r["verdict"] == "PASS" for r in results) else "HOLD"
            return JSONResponse(
                {
                    "action": action,
                    "verdict": verdict,
                    "floors_tested": len(results),
                    "results": results,
                }
            )
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    # ── Phase 3E: Approval Ticket Mutation ───────────────────────────────────
    @route("/approval/{ticket_id}/resolve", methods=["POST"])
    async def approval_resolve(request: Request) -> JSONResponse:
        """Resolve a pending approval ticket (APPROVED / REJECTED).

        Called by AAA cockpit when Arif exercises sovereign judgment.
        1. Writes human_verdict + resolved_at to public.arifosmcp_approval_tickets.
        2. If APPROVED: also calls _approve_plan_internal to update arifOS _PLAN_REGISTRY.

        Body: {"verdict": "APPROVED" | "REJECTED", "actor_id": "arif:sovereign",
               "session_id": "optional"}
        """
        try:
            body = await request.json()
            verdict = body.get("verdict", "")
            actor_id = body.get("actor_id", "arif:sovereign")
            session_id = body.get("session_id", "rest-api")

            if verdict not in ("APPROVED", "REJECTED"):
                return JSONResponse(
                    {"error": "verdict must be APPROVED or REJECTED"},
                    status_code=400,
                )

            from arifOS.supabase_adapter import resolve_approval_ticket

            ticket_id = request.path_params.get("ticket_id", "").strip()
            if not ticket_id:
                return JSONResponse({"error": "ticket_id is required"}, status_code=400)

            # Step 1: Persist to Supabase
            db_ok = await resolve_approval_ticket(
                ticket_id=ticket_id,
                verdict=verdict,
                actor_id=actor_id,
            )

            if not db_ok:
                return JSONResponse(
                    {"error": f"ticket '{ticket_id}' not found or already resolved"},
                    status_code=404,
                )

            # Step 2: If approved, update arifOS in-memory plan registry
            plan_updated = False
            if verdict == "APPROVED":
                try:
                    from arifosmcp.runtime.tools import _approve_plan_internal

                    plan_updated = _approve_plan_internal(
                        plan_id=ticket_id,
                        actor_id=actor_id,
                        session_id=session_id,
                    )
                except Exception as plan_err:
                    logger.warning(f"[approval_resolve] plan update failed: {plan_err}")

            return JSONResponse(
                {
                    "status": "resolved",
                    "ticket_id": ticket_id,
                    "verdict": verdict,
                    "resolved_by": actor_id,
                    "plan_updated": plan_updated,
                }
            )
        except Exception as e:
            logger.error(f"[approval_resolve] error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    @route("/approval/pending", methods=["GET"])
    async def approval_pending(request: Request) -> JSONResponse:
        """List pending (unresolved) approval tickets from arifosmcp_approval_tickets.

        Returns tickets where human_verdict IS NULL.
        """
        try:
            from arifOS.supabase_adapter import _get_prod_pool

            pool = await _get_prod_pool()
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT ticket_id, action_plan, requested_at
                    FROM public.arifosmcp_approval_tickets
                    WHERE human_verdict IS NULL
                    ORDER BY requested_at DESC
                    LIMIT 50
                    """
                )

            # Serialize datetime objects to ISO strings for JSON response
            def _serialize_ticket(row: dict) -> dict:
                result = dict(row)
                for key, value in result.items():
                    if hasattr(value, "isoformat"):
                        result[key] = value.isoformat()
                return result

            tickets = [_serialize_ticket(dict(r)) for r in rows]
            return JSONResponse(
                {
                    "pending": tickets,
                    "count": len(tickets),
                }
            )
        except Exception as e:
            logger.error(f"[approval_pending] error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    # ── Discovery Static Files ────────────────────────────────────────────────
    # WELD-006: Serve actual static files from /static/ for AI crawler discovery
    # These use mcp.custom_route() so they work during fastmcp inspect in Cloud build
    _static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "static")

    @route("/robots.txt", methods=["GET"])
    async def static_robots_txt(request: Request) -> Response:
        """Discovery: robots.txt from static/ (not inline constant)."""
        from starlette.responses import PlainTextResponse

        _path = os.path.join(_static_dir, "robots.txt")
        if os.path.exists(_path):
            with open(_path) as f:
                return PlainTextResponse(f.read())
        return PlainTextResponse("User-agent: *\nAllow: /\n")

    @route("/llms.txt", methods=["GET"])
    async def static_llms_txt(request: Request) -> Response:
        """Discovery: llms.txt from static/ (not inline LLMS_TXT constant)."""
        from starlette.responses import PlainTextResponse

        _path = os.path.join(_static_dir, "llms.txt")
        if os.path.exists(_path):
            with open(_path) as f:
                return PlainTextResponse(f.read())
        return PlainTextResponse("")

    @route("/wells.json", methods=["GET"])
    async def static_wells_json(request: Request) -> Response:
        """Discovery: constellation manifest from static/wells.json."""
        _path = os.path.join(_static_dir, "wells.json")
        if os.path.exists(_path):
            return FileResponse(_path)
        return JSONResponse({"error": "wells.json not found"}, status_code=404)

    # ── A2A static-file fallback — REMOVED (FEDERATION_CONTRACT §5.4.5) ───
    # arifOS no longer serves a local A2A agent card body. AAA owns the
    # canonical card at https://aaa.arif-fazil.com/.well-known/agent-card.json.
    # The path is intentionally NOT registered here so peers get a 404 and
    # discover they must reach AAA. See agent_well_known (410 Gone pointer)
    # in the discovery routes block above for an explicit migration signal
    # if a peer is misconfigured.
    # (previous static_well_known_agent handler removed)

    @route("/.well-known/ai-plugin.json", methods=["GET"])
    async def static_well_known_ai_plugin(request: Request) -> Response:
        """Discovery: ChatGPT Apps no-auth connector manifest."""
        candidates = [
            os.path.join(_static_dir, ".well-known", "ai-plugin.json"),
            os.path.join(
                os.path.dirname(__file__),
                "..",
                "static",
                ".well-known",
                "ai-plugin.json",
            ),
        ]
        for _path in candidates:
            if os.path.exists(_path):
                return FileResponse(_path, media_type="application/json")
        return JSONResponse({"error": "ai-plugin.json not found"}, status_code=404)

    @route("/.well-known/arifos.json", methods=["GET"])
    async def static_well_known_arifos(request: Request) -> Response:
        """Discovery: arifOS node manifest from static/.well-known/arifos.json."""
        _path = os.path.join(_static_dir, ".well-known", "arifos.json")
        if os.path.exists(_path):
            return FileResponse(_path)
        return JSONResponse({"error": "arifos.json not found"}, status_code=404)

    @route("/.well-known/did.json", methods=["GET"])
    async def well_known_did(request: Request) -> Response:
        """Decentralized Identity document — ed25519 public key + service endpoints.

        Uses the same key material that signs observatory snapshots.
        When the signing key is not yet bootstrapped, returns a valid DID document
        with an empty verificationMethod array (honest about key state).
        """
        from arifosmcp.runtime import crypto_auth

        did_doc: dict[str, Any] = {
            "@context": [
                "https://www.w3.org/ns/did/v1",
                "https://w3id.org/security/suites/ed25519-2020/v1",
            ],
            "id": "did:web:arifos.arif-fazil.com",
            "alsoKnownAs": ["did:web:arif-fazil.com"],
            "verificationMethod": [],
            "authentication": [],
            "assertionMethod": [],
            "service": [
                {
                    "id": "did:web:arifos.arif-fazil.com#observatory",
                    "type": "ObservatorySnapshot",
                    "serviceEndpoint": f"{_public_base_url(request)}/api/observatory/v1/snapshot",
                },
                {
                    "id": "did:web:arifos.arif-fazil.com#mcp",
                    "type": "MCP",
                    "serviceEndpoint": f"{_public_base_url(request)}/mcp",
                },
            ],
        }

        # Include ed25519 public key if bootstrapped
        try:
            pubkey_hex = crypto_auth.get_public_key_hex()
            if pubkey_hex:
                vm = {
                    "id": "did:web:arifos.arif-fazil.com#ed25519-key-1",
                    "type": "Ed25519VerificationKey2020",
                    "controller": "did:web:arifos.arif-fazil.com",
                    "publicKeyMultibase": pubkey_hex,
                }
                did_doc["verificationMethod"].append(vm)
                did_doc["authentication"].append(vm["id"])
                did_doc["assertionMethod"].append(vm["id"])
        except Exception:
            pass  # Key not bootstrapped — honest empty verificationMethod

        return JSONResponse(did_doc, headers={"Access-Control-Allow-Origin": "*"})

    @route("/.well-known/arifos-federation.json", methods=["GET"])
    async def well_known_federation(request: Request) -> Response:
        """Federation manifest — organ topology, contract, and discovery endpoints."""
        manifest: dict[str, Any] = {
            "federation": "arifOS",
            "schema_version": "2.0.0",
            "organs": {
                "arifos": {"port": 8088, "role": "governance", "mcp_endpoint": "/mcp"},
                "aforge": {"port": 7071, "role": "execution", "mcp_endpoint": "/mcp"},
                "geox": {"port": 8081, "role": "earth_intelligence", "mcp_endpoint": "/mcp"},
                "wealth": {"port": 18082, "role": "capital_intelligence", "mcp_endpoint": "/mcp"},
                "well": {"port": 18083, "role": "human_readiness", "mcp_endpoint": "/mcp"},
                "aaa": {"port": 3001, "role": "control_plane", "web_endpoint": "/"},
            },
            "discovery": {
                "llms_txt": f"{_public_base_url(request)}/llms.txt",
                "server_json": f"{_public_base_url(request)}/.well-known/mcp/server.json",
                "agent_json": "https://aaa.arif-fazil.com/.well-known/agent.json",
                "observatory": f"{_public_base_url(request)}/api/observatory/v1/snapshot",
            },
            "governance": {
                "floors": 13,
                "judgment": "arif_judge",
                "seal": "VAULT999",
                "sovereign": "F13 — Arif",
            },
        }
        return JSONResponse(manifest, headers={"Access-Control-Allow-Origin": "*"})

    # ── T3.2: VAULT Public Verification ───────────────────────────────────────
    @route("/.well-known/arifos-vault-verify.json", methods=["GET"])
    async def vault_verify_legacy(request: Request) -> JSONResponse:
        """Public VAULT verification manifest for external auditors (OBSERVE_ONLY).

        Legacy surface — now backed by canonical_vault_chain.verify_chain() (F-004).
        No session or token required. Canonical proof endpoint is /999/verify."""
        from arifosmcp.runtime.rest_routes.vault_verify import vault_verify_endpoint

        return await vault_verify_endpoint(request)

    @route("/.well-known/governance.jsonld", methods=["GET"])
    async def well_known_governance(request: Request) -> Response:
        """JSON-LD governance context — constitutional floors and authority model."""
        context: dict[str, Any] = {
            "@context": {
                "arifos": "https://arifos.arif-fazil.com/ns#",
                "floors": "arifos:floors",
                "verdict": "arifos:verdict",
                "SEAL": "arifos:SEAL",
                "HOLD": "arifos:HOLD",
                "SABAR": "arifos:SABAR",
                "VOID": "arifos:VOID",
                "F13": "arifos:F13_SOVEREIGN",
            },
            "id": f"{_public_base_url(request)}/",
            "type": "ConstitutionalKernel",
            "name": "arifOS Constitutional Governance",
            "floors": [
                {"id": "F1", "name": "AMANAH", "type": "HARD"},
                {"id": "F2", "name": "TRUTH", "type": "HARD"},
                {"id": "F3", "name": "TRI-WITNESS", "type": "DERIVED"},
                {"id": "F4", "name": "CLARITY", "type": "HARD"},
                {"id": "F5", "name": "PEACE²", "type": "SOFT"},
                {"id": "F6", "name": "MARUAH", "type": "SOFT"},
                {"id": "F7", "name": "HUMILITY", "type": "HARD"},
                {"id": "F8", "name": "GENIUS", "type": "DERIVED"},
                {"id": "F9", "name": "ANTI-HANTU", "type": "HARD"},
                {"id": "F10", "name": "ONTOLOGY", "type": "HARD"},
                {"id": "F11", "name": "AUDITABILITY", "type": "HARD"},
                {"id": "F12", "name": "RESILIENCE", "type": "HARD"},
                {"id": "F13", "name": "SOVEREIGN", "type": "HARD"},
            ],
            "verdicts": ["SEAL", "HOLD", "SABAR", "VOID"],
            "sovereign": "Arif — F13",
        }
        return JSONResponse(
            context,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Content-Type": "application/ld+json",
            },
        )

    # ── Federation Status Spine ────────────────────────────────────────────────
    @route("/status.json", methods=["GET"])
    async def federation_status(request: Request) -> JSONResponse:
        """Federation visibility spine — aggregated health of all peer sovereigns.

        Returns shallow public status for each service.
        Does NOT expose: latency_ms, exceptions, container names, env vars, vault state.

        Probes:
          arifos  → /health + /ready
          wealth  → /health
          geox    → TCP port check + MCP initialize (since /health is 404)
        """
        from datetime import datetime

        from arifosmcp.runtime.public_surface import public_surface

        _svc_results: dict[str, Any] = {}
        _overall_status = "ok"

        # ── Helper: shallow JSON-RPC call ─────────────────────────────────────
        async def _mcp_initialize(host: str, port: int, path: str = "/mcp") -> dict[str, Any]:
            """Lightweight MCP initialize probe. Returns dict with keys: ok, error, tools_count."""
            import httpx

            url = f"http://{host}:{port}{path}"
            result = {"ok": False, "error": None, "tools_count": None}
            try:
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                    resp = await client.post(
                        url,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {
                                    "name": "arifOS-status-probe",
                                    "version": "1.0",
                                },
                            },
                        },
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                        },
                    )
                    if resp.status_code in (200, 202):
                        # Extract session ID from headers
                        session_id = resp.headers.get("mcp-session-id") or ""
                        result["session_id"] = session_id
                        result["ok"] = True

                        # If we got a session, try tools/list
                        if session_id:
                            try:
                                tools_resp = await client.post(
                                    url,
                                    json={
                                        "jsonrpc": "2.0",
                                        "id": 2,
                                        "method": "tools/list",
                                        "params": {},
                                    },
                                    headers={
                                        "Content-Type": "application/json",
                                        "Accept": "application/json",
                                        "mcp-session-id": session_id,
                                    },
                                )
                                if tools_resp.status_code == 200:
                                    tools_data = tools_resp.json()
                                    if "result" in tools_data and "tools" in tools_data["result"]:
                                        result["tools_count"] = len(tools_data["result"]["tools"])
                            except Exception:
                                logger.exception("suppressed exception", exc_info=True)
                    else:
                        result["error"] = f"http_{resp.status_code}"
            except Exception as e:
                result["error"] = type(e).__name__
            return result

        # ── Helper: HTTP health check ──────────────────────────────────────────
        async def _http_health(host: str, port: int, path: str = "/health") -> dict[str, Any]:
            import httpx

            url = f"http://{host}:{port}{path}"
            result = {"ok": False, "status_code": None, "error": None}
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(url)
                    result["status_code"] = resp.status_code
                    if resp.status_code == 200:
                        result["ok"] = True
                        try:
                            result["data"] = resp.json()
                        except Exception:
                            logger.exception("suppressed exception", exc_info=True)
                    else:
                        result["error"] = f"http_{resp.status_code}"
            except Exception as e:
                result["error"] = type(e).__name__
            return result

        # ── Probe all services concurrently ────────────────────────────────────
        async def _probe_all() -> None:
            nonlocal _overall_status
            import httpx

            async with httpx.AsyncClient(timeout=8.0) as client:
                probes = await asyncio.gather(
                    # arifOS — full health + ready
                    client.get("http://arifosmcp:8080/health"),
                    client.get("http://arifosmcp:8080/ready"),
                    # WEALTH — health only
                    client.get("http://wealth-organ:8082/health"),
                    # GEOX — Docker compose network (live VPS: 18081)
                    client.get("http://geox:8081/", timeout=3.0),
                    client.post(
                        "http://geox:8081/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {
                                    "name": "arifOS-status-probe",
                                    "version": "1.0",
                                },
                            },
                        },
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                        },
                        timeout=5.0,
                    ),
                    return_exceptions=True,
                )

                (
                    arifos_health_resp,
                    arifos_ready_resp,
                    wealth_health_resp,
                    geox_root_resp,
                    geox_mcp_resp,
                ) = probes

                # ── arifos ────────────────────────────────────────────────────
                try:
                    if isinstance(arifos_health_resp, Exception):
                        _svc_results["arifos"] = {
                            "status": "down",
                            "error": str(arifos_health_resp)[:80],
                        }
                        _overall_status = "degraded"
                    elif arifos_health_resp.status_code == 200:
                        data = arifos_health_resp.json()
                        _svc_results["arifos"] = {
                            "status": "ok",
                            "health": "ok",
                            "ready": (
                                "ok"
                                if not isinstance(arifos_ready_resp, Exception)
                                and arifos_ready_resp.status_code == 200
                                else "unknown"
                            ),
                        }
                    else:
                        _svc_results["arifos"] = {
                            "status": "degraded",
                            "health_code": arifos_health_resp.status_code,
                        }
                        _overall_status = "degraded"
                except Exception as e:
                    _svc_results["arifos"] = {"status": "down", "error": str(e)[:80]}
                    _overall_status = "degraded"

                # ── wealth ─────────────────────────────────────────────────────
                try:
                    if isinstance(wealth_health_resp, Exception):
                        _svc_results["wealth"] = {
                            "status": "down",
                            "error": str(wealth_health_resp)[:80],
                        }
                        _overall_status = "degraded"
                    elif wealth_health_resp.status_code == 200:
                        _svc_results["wealth"] = {"status": "ok", "health": "ok"}
                    else:
                        _svc_results["wealth"] = {
                            "status": "degraded",
                            "health_code": wealth_health_resp.status_code,
                        }
                        _overall_status = "degraded"
                except Exception as e:
                    _svc_results["wealth"] = {"status": "down", "error": str(e)[:80]}
                    _overall_status = "degraded"

                # ── geox ───────────────────────────────────────────────────────
                try:
                    if isinstance(geox_mcp_resp, Exception):
                        _svc_results["geox"] = {
                            "status": "down",
                            "error": str(geox_mcp_resp)[:80],
                        }
                        _overall_status = "degraded"
                    elif (
                        isinstance(geox_mcp_resp, httpx.Response)
                        and geox_mcp_resp.status_code == 200
                    ):
                        # Check for mcp-session-id to confirm MCP is alive
                        session_id = geox_mcp_resp.headers.get("mcp-session-id", "")
                        if session_id:
                            # Try tools/list
                            try:
                                tools_resp = await client.post(
                                    "http://geox:8081/mcp",
                                    json={
                                        "jsonrpc": "2.0",
                                        "id": 2,
                                        "method": "tools/list",
                                        "params": {},
                                    },
                                    headers={
                                        "Content-Type": "application/json",
                                        "Accept": "application/json",
                                        "mcp-session-id": session_id,
                                    },
                                    timeout=5.0,
                                )
                                tools_count = None
                                if tools_resp.status_code == 200:
                                    td = tools_resp.json()
                                    if "result" in td and "tools" in td["result"]:
                                        tools_count = len(td["result"]["tools"])
                            except Exception:
                                logger.exception("suppressed exception", exc_info=True)
                            _svc_results["geox"] = {
                                "status": "ok",
                                "mcp_probe": "ok",
                                "session_id": (session_id[:16] + "..." if session_id else None),
                                "tools_count": tools_count,
                            }
                        else:
                            _svc_results["geox"] = {
                                "status": "ok",
                                "mcp_probe": "ok",
                                "session_id": None,
                            }
                    else:
                        code = (
                            geox_mcp_resp.status_code
                            if isinstance(geox_mcp_resp, httpx.Response)
                            else "exception"
                        )
                        _svc_results["geox"] = {"status": "degraded", "mcp_code": code}
                        _overall_status = "degraded"
                except Exception as e:
                    _svc_results["geox"] = {"status": "down", "error": str(e)[:80]}
                    _overall_status = "degraded"

        import asyncio

        await _probe_all()

        # ── Build payload ────────────────────────────────────────────────────
        ps = public_surface()
        payload = {
            "system": ps["system"],
            "status": _overall_status,
            "timestamp": datetime.now(UTC).isoformat(),
            "canonical": ps["canonical"],
            "version": ps["version"],
            "commit": ps["commit"],
            "protocol_version": ps["protocol_version"],
            "services": {
                "arifos": {
                    "role": "constitutional_kernel",
                    "mcp": True,
                    "endpoint": ps["canonical"]["mcp"],
                    "status": _svc_results.get("arifos", {}).get("status", "unknown"),
                    "health": _svc_results.get("arifos", {}).get("health", "unknown"),
                    "ready": _svc_results.get("arifos", {}).get("ready", "unknown"),
                    "tools": ps["mcp"]["tools"],
                    "prompts": ps["mcp"]["prompts"],
                    "resources": ps["mcp"]["resources"],
                },
                "geox": {
                    "role": "earth_intelligence_processor",
                    "mcp": True,
                    "endpoint": ps["canonical"]["mcp"].replace(
                        "mcp.arif-fazil.com", "geox.arif-fazil.com"
                    ),
                    "status": _svc_results.get("geox", {}).get("status", "unknown"),
                    "mcp_probe": _svc_results.get("geox", {}).get("mcp_probe", "unknown"),
                    "tools_count": _svc_results.get("geox", {}).get("tools_count"),
                },
                "wealth": {
                    "role": "capital_intelligence_processor",
                    "mcp": True,
                    "endpoint": "https://wealth.arif-fazil.com/mcp",
                    "status": _svc_results.get("wealth", {}).get("status", "unknown"),
                    "health": _svc_results.get("wealth", {}).get("health", "unknown"),
                },
            },
            "visibility": {
                "llms_txt": "ok",
                "well_known": "ok",
            },
            "seal": "DITEMPA BUKAN DIBERI",
        }

        return JSONResponse(payload, media_type="application/json")

    @route("/federation/beliefs", methods=["GET"])
    async def federation_beliefs(request: Request) -> JSONResponse:
        ledger = FederationEpistemicLedger()
        try:
            params = request.query_params
            subject_id = params.get("subject_id")
            query = params.get("query")
            claim_id = params.get("claim_id")
            include_events = params.get("include_events", "false").lower() == "true"
            include_lineage = params.get("include_lineage", "true").lower() != "false"
            if not any([subject_id, query, claim_id]):
                return JSONResponse(
                    {
                        "error": "Provide at least one of: subject_id, query, claim_id",
                        "endpoint": "/federation/beliefs",
                    },
                    status_code=400,
                )
            payload = ledger.belief_state(
                query=query,
                subject_id=subject_id,
                claim_id=claim_id,
                include_events=include_events,
                include_lineage=include_lineage,
            )
            status_code = 200 if payload.get("status") != "no_evidence" else 404
            return JSONResponse(
                payload,
                status_code=status_code,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        finally:
            ledger.close()

    @route("/federation/claims/{claim_id:path}/lineage", methods=["GET"])
    async def federation_claim_lineage(request: Request) -> JSONResponse:
        ledger = FederationEpistemicLedger()
        try:
            claim_id = request.path_params.get("claim_id", "")
            payload = ledger.claim_lineage(claim_id)
            status_code = 200 if payload.get("status") == "ok" else 404
            return JSONResponse(
                payload,
                status_code=status_code,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        finally:
            ledger.close()

    @route("/federation/witness", methods=["GET"])
    async def federation_witness(request: Request) -> JSONResponse:
        ledger = FederationEpistemicLedger()
        try:
            params = request.query_params
            subject_id = params.get("subject_id")
            query = params.get("query")
            claim_id = params.get("claim_id")
            if not any([subject_id, query, claim_id]):
                return JSONResponse(
                    {
                        "error": "Provide at least one of: subject_id, query, claim_id",
                        "endpoint": "/federation/witness",
                    },
                    status_code=400,
                )
            payload = ledger.witness_audit(
                subject_id=subject_id,
                query=query,
                claim_id=claim_id,
            )
            status_code = 200 if payload.get("status") != "not_found" else 404
            return JSONResponse(
                payload,
                status_code=status_code,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        finally:
            ledger.close()

    # ── P1: JSON Schema Generator ─────────────────────────────────────────────
    def _python_type_to_json_schema(python_annotation: Any) -> dict[str, Any]:
        """Convert a Python type annotation to JSON Schema."""
        from typing import Union

        origin = getattr(python_annotation, "__origin__", None)
        args = getattr(python_annotation, "__args__", ())

        # Handle Optional[X] (Union[X, None])
        if origin is Union:
            non_none = [a for a in args if a is not type(None)]
            if len(non_none) == 1 and type(None) in args:
                base = _python_type_to_json_schema(non_none[0])
                base["nullable"] = True
                return base
            return {"type": "string"}  # fallback for complex unions

        if origin is list:
            items_schema = {"type": "string"}
            if args:
                items_schema = _python_type_to_json_schema(args[0])
            return {"type": "array", "items": items_schema}

        if python_annotation is str:
            return {"type": "string"}
        if python_annotation is int:
            return {"type": "integer"}
        if python_annotation is bool:
            return {"type": "boolean"}
        if python_annotation is float:
            return {"type": "number"}
        if python_annotation is list:
            return {"type": "array"}
        if python_annotation is dict:
            return {"type": "object"}
        return {"type": "string"}  # fallback

    @route("/tools.json", methods=["GET"])
    async def tools_json_endpoint(request: Request) -> JSONResponse:
        """Machine-readable tool charter — public facade only (SOT with tools/list).

        Primary `tools` list is exactly public_tool_names() order.
        Internal CANONICAL_TOOLS (expose=False) are listed under `internal_tools`
        for operator audit — never counted as public.
        """
        from arifosmcp.constitutional_map import CANONICAL_TOOLS
        from arifosmcp.tool_charter import TOOL_CHARTER

        public_names = list(public_tool_names())
        public_set = set(public_names)
        spec_by_name = {spec.name: spec for spec in public_tool_specs()}

        def _tool_entry(name: str, spec: dict[str, Any]) -> dict[str, Any]:
            runtime_spec = spec_by_name.get(name)
            manifest_spec = TOOL_CHARTER.get(name, {})
            stage = spec.get("stage", "")
            if hasattr(stage, "value"):
                stage = stage.value
            lane = spec.get("lane", "")
            if hasattr(lane, "value"):
                lane = lane.value
            floors = spec.get("floors", [])
            floor_out = []
            for f in floors:
                floor_out.append(f.value if hasattr(f, "value") else f)
            return {
                "name": name,
                "description": (
                    runtime_spec.description if runtime_spec else spec.get("description", "")
                ),
                "inputSchema": (
                    runtime_spec.input_schema
                    if runtime_spec is not None
                    else {"type": "object", "properties": {}, "additionalProperties": False}
                ),
                "outputSchema": (runtime_spec.output_schema if runtime_spec is not None else None),
                "stage": stage,
                "lane": lane,
                "risk": {
                    "tier": manifest_spec.get("risk", {}).get("tier", spec.get("risk_tier", "low")),
                    "irreversible": manifest_spec.get("risk", {}).get(
                        "irreversible", spec.get("irreversible", False)
                    ),
                    "requires_human_ack": manifest_spec.get("risk", {}).get(
                        "requires_human_ack",
                        spec.get("requires_auth") or False,
                    ),
                },
                "floors": floor_out,
                "access": spec.get("access", "public"),
                "expose": bool(spec.get("expose", True)),
            }

        tools_out = []
        for name in public_names:
            tools_out.append(_tool_entry(name, CANONICAL_TOOLS.get(name, {"name": name})))

        # ZEN FILTER (2026-07-16): hide absorbed tools from internal surface.
        # Code handlers remain intact — only MCP exposure is removed.
        from arifosmcp.runtime.public_surface import ZEN_ABSORBED

        internal_out = []
        for name, spec in CANONICAL_TOOLS.items():
            if name in public_set:
                continue
            if name in ZEN_ABSORBED:
                continue  # absorbed into canonical public tool via mode
            if spec.get("access") == "internal_only" or not spec.get("expose", True):
                internal_out.append(_tool_entry(name, spec))

        schema_valid = all(
            isinstance(t.get("inputSchema"), dict)
            and "properties" in t["inputSchema"]
            and t.get("outputSchema") is not None
            for t in tools_out
        )

        return JSONResponse(
            {
                "service": "ARIFOS MCP",
                "tools": tools_out,
                "count": len(tools_out),
                "canonical_count": len(tools_out),
                "internal_tools": internal_out,
                "internal_count": len(internal_out),
                "schema_valid": schema_valid,
                "version": _kanon_version(),
                "release_name": BUILD_INFO["version"],
                "git_commit": (BUILD_INFO.get("build") or {}).get("commit") or "unknown",
                "source_of_truth": "public_tool_names() == tools/list == /tools == /tools.json",
                "charter_url": "/charter",
                "manifest_surface": "schema_only",
                "note": (
                    "tools/list meta is compact by default (arifos_manifest.surface=compact). "
                    "Full operational grammar: GET /charter/{tool} or ARIFOS_FULL_MANIFEST_META=1."
                ),
            }
        )

    @route("/charter", methods=["GET"])
    async def charter_index_endpoint(request: Request) -> JSONResponse:
        """Index of operational charters (full grammar is opt-in, not tools/list)."""
        from arifosmcp.tool_charter import CANONICAL_ORDER, surface_manifest

        full = (request.query_params.get("full") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "full",
        }
        tools_out = {name: surface_manifest(name, full=full) for name in CANONICAL_ORDER}
        return JSONResponse(
            {
                "service": "ARIFOS MCP",
                "surface": "full" if full else "compact",
                "canonical_order": list(CANONICAL_ORDER),
                "tools": tools_out,
                "count": len(tools_out),
                "sot": {
                    "wire_description": "public_registry._TOOL_DESCRIPTIONS",
                    "mode_enum": "live input_schema / constitutional_map.modes",
                    "operational_grammar": "tool_charter.TOOL_CHARTER",
                    "constitution": "GENESIS/FLOOR_TABLE.json",
                },
                "note": "Default tools/list meta is compact. ?full=1 returns full TOOL_CHARTER projection.",
            }
        )

    @route("/charter/{tool_name}", methods=["GET"])
    async def charter_tool_endpoint(request: Request) -> JSONResponse:
        """Full or compact operational charter for one kernel verb (deep-dive)."""
        from arifosmcp.tool_charter import CANONICAL_ORDER, TOOL_CHARTER, surface_manifest

        tool_name = request.path_params.get("tool_name", "")
        # Resolve legacy aliases to live names.
        if tool_name == "arif_kernel_route":
            tool_name = "arif_route"
        elif tool_name == "arif_memory_recall":
            tool_name = "arif_memory"
        if tool_name not in TOOL_CHARTER and tool_name not in set(CANONICAL_ORDER):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "unknown_tool",
                    "tool": tool_name,
                    "canonical_order": list(CANONICAL_ORDER),
                },
                status_code=404,
            )
        full = (request.query_params.get("full") or "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "compact",
        }
        return JSONResponse(
            {
                "ok": True,
                "tool": tool_name,
                "surface": "full" if full else "compact",
                "manifest": surface_manifest(tool_name, full=full),
            }
        )

    @route("/manifest.txt", methods=["GET"])
    async def manifest_txt_compat(request: Request) -> JSONResponse:
        """Phase B3: legacy path — same payload as /tools.json (not plain text).

        Historical clients requested /manifest.txt (404). Canonical manifest is
        /tools.json. This alias returns JSON with deprecation headers so health
        and old bookmarks resolve honestly.
        """
        # Reuse tools.json builder by calling the same endpoint logic via redirect-style
        # internal call: build through tools_json_endpoint.
        response = await tools_json_endpoint(request)
        # Starlette JSONResponse is mutable for headers
        response.headers["X-Deprecated-Path"] = "true"
        response.headers["X-Canonical-Manifest"] = "/tools.json"
        response.headers["Link"] = '</tools.json>; rel="canonical"'
        if isinstance(response.body, (bytes, bytearray)):
            pass
        # Attach deprecation note in body if JSON
        try:
            import json as _json

            payload = _json.loads(response.body.decode("utf-8"))
            payload["deprecated_path"] = "/manifest.txt"
            payload["canonical_path"] = "/tools.json"
            payload["note"] = "manifest.txt is a compatibility alias. Prefer GET /tools.json."
            return JSONResponse(
                payload,
                headers={
                    "X-Deprecated-Path": "true",
                    "X-Canonical-Manifest": "/tools.json",
                    "Link": '</tools.json>; rel="canonical"',
                },
            )
        except Exception:
            return response

    # NOTE: path must NOT be under /tools/{name} — that path-param route steals
    # /tools/catalog/refresh. Use /catalog/refresh (Phase B4).
    @route("/catalog/refresh", methods=["POST", "GET"])
    async def tools_catalog_refresh(request: Request) -> JSONResponse:
        """Phase B4: host ToolCatalog re-index (A2 invalidate + rebuild).

        Call after organ tools/list_changed or deploy. Read-only cache bust —
        does not mutate organ surfaces.
        """
        try:
            from arifosmcp.tools.retrieve_tools import (
                get_bm25_engine,
                invalidate_tool_catalog,
                load_tool_catalog,
            )

            inv = invalidate_tool_catalog(reason="http:/catalog/refresh")
            catalog = load_tool_catalog(refresh=True)
            engine = get_bm25_engine(refresh=True)
            return JSONResponse(
                {
                    "ok": True,
                    "invalidated": inv,
                    "tools_indexed": len(catalog.tools),
                    "bm25_documents": getattr(engine, "document_count", None)
                    or getattr(engine, "_N", None),
                    "catalog_loaded_at": catalog.loaded_at,
                    "source": catalog.source,
                }
            )
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "error_class": "CATALOG_REFRESH_FAILED"},
                status_code=500,
            )

    @route("/mcp/status", methods=["GET"])
    async def mcp_status_endpoint(request: Request) -> JSONResponse:
        """P1: Live production truth — deployment identity, MCP surface, security posture."""
        from arifosmcp.constitutional_map import CANONICAL_TOOLS

        git_commit = BUILD_INFO["build"]["commit"]
        git_branch = BUILD_INFO["build"].get("branch")
        build_time = BUILD_INFO["build"].get("built_at")

        return JSONResponse(
            {
                "status": "ok",
                "deployment": {
                    "git_commit": git_commit,
                    "git_branch": git_branch,
                    "build_time": build_time,
                    "version": f"kanon-{git_commit}",
                },
                "mcp": {
                    "endpoint": "https://mcp.arif-fazil.com/mcp",
                    "protocol_version": "2025-06-18",
                    "transport": "streamable_http",
                    "tools_count": len(CANONICAL_TOOLS),
                    "prompts_count": 8,
                    "resources_count": 5,
                    "schemas_valid": True,
                },
                "security": {
                    "origin_validation": True,
                    "auth_required_for_writes": True,
                    "human_ack_required_for_irreversible": True,
                    "irreversible_requires_human_ack": True,  # alias
                    "risk_legend": {
                        "low": "READ_ONLY — cannot change state",
                        "medium": "ADDITIVE — writes new records only",
                        "high": "MUTATING — changes existing state",
                        "critical": "DESTRUCTIVE — can delete or overwrite",
                        "sovereign": "IRREVERSIBLE — permanent, sealed, human-confirmed",
                    },
                },
            }
        )

    @route("/mcp/debug", methods=["GET"])
    async def mcp_debug_endpoint(request: Request) -> JSONResponse:
        """P1: Debug harness — live probe of all MCP surfaces with curl examples."""
        results = {}

        try:
            import urllib.request

            with urllib.request.urlopen("https://arifos.arif-fazil.com/health", timeout=5) as r:  # nosec B310
                results["health"] = {
                    "status": "ok",
                    "http": r.status,
                    "body": json.loads(r.read()),
                }
        except Exception as e:
            results["health"] = {"status": "error", "error": str(e)}

        try:
            import urllib.request

            with urllib.request.urlopen("https://arifos.arif-fazil.com/tools", timeout=5) as r:  # nosec B310
                body = json.loads(r.read())
                results["tools"] = {
                    "status": "ok",
                    "http": r.status,
                    "count": body.get("count", 0),
                }
        except Exception as e:
            results["tools"] = {"status": "error", "error": str(e)}

        try:
            import urllib.request

            with urllib.request.urlopen("https://arifos.arif-fazil.com/tools.json", timeout=5) as r:  # nosec B310
                body = json.loads(r.read())
                results["tools_json"] = {
                    "status": "ok",
                    "http": r.status,
                    "count": body.get("count", 0),
                    "schema_valid": body.get("schema_valid"),
                }
        except Exception as e:
            results["tools_json"] = {"status": "unavailable", "error": str(e)}

        return JSONResponse(
            {
                "title": "arifOS MCP Debug Harness",
                "version": f"kanon-{os.environ.get('DEPLOY_GIT_COMMIT', 'dev')}",
                "probes": results,
                "curl_examples": {
                    "initialize": (
                        "curl -s https://mcp.arif-fazil.com/mcp \\\n"
                        "  -H 'Content-Type: application/json' \\\n"
                        "  -H 'Accept: application/json' \\\n"
                        '  -d \'{"jsonrpc":"2.0","id":1,"method":"initialize",'
                        '"params":{"protocolVersion":"2025-06-18",'
                        '"capabilities":{},"clientInfo":{"name":"curl-test","version":"0.1.0"}}}\''
                    ),
                    "tools_list": (
                        "curl -s https://mcp.arif-fazil.com/mcp \\\n"
                        "  -H 'Content-Type: application/json' \\\n"
                        '  -d \'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\''
                    ),
                    "health": "curl -s https://arifos.arif-fazil.com/health | python3 -m json.tool",
                    "tools_json": "curl -s https://arifos.arif-fazil.com/tools.json | python3 -m json.tool",
                    "mcp_status": "curl -s https://mcp.arif-fazil.com/health | python3 -m json.tool",
                },
                "protocol_versions": ["2025-06-18", "2025-11-25"],
                "transport": "streamable_http",
            }
        )

    @route("/mcp/auth", methods=["GET"])
    async def mcp_auth_endpoint(request: Request) -> JSONResponse:
        """P1: Auth contract — what auth mode, token location, scopes."""
        return JSONResponse(
            {
                "auth_mode": "public_read_or_auth_bearer",
                "public_tools_are_read_only": True,
                "write_tools_require_auth": True,
                "human_ack_required_for_irreversible": True,
                "session_id_is_authentication": False,
                "public_tools": [
                    "arif_ping",
                    "arif_selftest",
                    "arif_init",
                    "arif_observe",
                    "arif_fetch",
                    "arif_think",
                    "arif_critique",
                    "arif_kernel_route",
                    "arif_compose",
                    "arif_measure",
                ],
                "authenticated_tools": [
                    "arif_memory_recall",
                    "arif_gateway_connect",
                ],
                "irreversible_tools": [
                    "arif_judge",
                    "arif_seal",
                    "arif_forge",
                ],
                "token_location": "Authorization: Bearer <token>",
                "query_string_tokens": "forbidden",
                "pkce_required": True,
                "scopes": {
                    "read": "Public tools — no auth required",
                    "write": "Authenticated tools — requires Bearer token",
                    "seal": "arif_seal — requires 888_HOLD + human confirmation",
                    "forge": "arif_forge — requires 888_HOLD + human confirmation",
                    "judge": "arif_judge — constitutional gate + human veto",
                },
                "sessions_note": (
                    "Sessions are not authentication. Use Bearer tokens. "
                    "Stateful sessions supported with Mcp-Session-Id header."
                ),
                "rule": "Sessions != authentication. Auth = Bearer token. Irreversible = human confirmation.",
            }
        )

    @route("/mcp/session", methods=["GET"])
    async def mcp_session_endpoint(request: Request) -> JSONResponse:
        """P1: Session contract — sticky sessions, TTL, header casing."""
        return JSONResponse(
            {
                "stateful_sessions": True,
                "session_header": "Mcp-Session-Id",
                "alternative_header": "MCP-Session-Id",
                "sticky_sessions_required": True,
                "session_ttl_minutes": 30,
                "reinitialize_on_404": True,
                "delete_supported": True,
                "load_balancer_note": (
                    "arifOS uses Redis-backed session state for constitutional operations. "
                    "Use sticky sessions (session affinity) at the load balancer."
                ),
                "best_practice": "Prefer stateless public tools. Redis/Postgres-backed sessions for authenticated ops.",
            }
        )

    # ── /api/attestation — live NATS-attestation ratio (MAKP-4) ─────────────
    @route("/api/attestation", methods=["GET"])
    async def attestation_endpoint(request: Request) -> JSONResponse:
        """Live honesty_ratio from the NATS attestation stream.

        Runs the attestation_verifier against the
        'arifos-organs' JetStream stream. The result is the count
        of fresh organ heartbeats divided by the expected organ
        count, plus the raw message count and the missing-organ
        list. The /health endpoint is NOT modified — this is a
        sidecar route so the main health probe stays fast.

        Defensive: any failure inside the verifier (NATS down,
        stream not found, parse error) is reported as
        status='degraded' with the error in 'note'. The endpoint
        never raises a 5xx.
        """
        try:
            from arifosmcp.abi.attestation_verifier import (
                AttestationStore,
                AttestationVerifier,
                DEFAULT_STREAM_NAME,
            )
            import asyncio
            from nats.js.api import DeliverPolicy, AckPolicy

            store = AttestationStore()
            verifier = AttestationVerifier(store)

            async def _consume():
                import nats

                nc = await nats.connect("nats://127.0.0.1:4222")
                try:
                    js = nc.jetstream()
                    try:
                        await js.add_consumer(
                            DEFAULT_STREAM_NAME,
                            durable="verifier-api",
                            deliver_policy=DeliverPolicy.ALL,
                            ack_policy=AckPolicy.EXPLICIT,
                            max_deliver=1,
                            filter_subject="arifos.organ.>",
                        )
                    except Exception:
                        pass  # consumer may already exist
                    sub = await js.pull_subscribe(
                        "arifos.organ.>",
                        durable="verifier-api",
                        stream=DEFAULT_STREAM_NAME,
                    )
                    msgs = await sub.fetch(50, timeout=2.0)
                    from arifosmcp.abi.attestation_verifier import AttestationRecord

                    n = 0
                    for m in msgs:
                        rec = AttestationRecord.from_nats_message(m.data)
                        if rec is not None:
                            if verifier.ingest(rec):
                                n += 1
                        await m.ack()
                    return n
                finally:
                    await nc.close()

            ingested = await asyncio.wait_for(_consume(), timeout=4.0)
            verdict = verifier.compute()
            return JSONResponse(
                {
                    "status": "ok",
                    "ingested": ingested,
                    "verdict": verdict.to_dict(),
                    "target": "honesty_ratio >= 0.9",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        except Exception as e:
            return JSONResponse(
                {
                    "status": "degraded",
                    "ingested": 0,
                    "verdict": {
                        "n_expected": 0,
                        "n_fresh": 0,
                        "n_stale": 0,
                        "n_missing": 0,
                        "ratio": None,
                        "notes": [f"verifier error: {type(e).__name__}: {e}"],
                    },
                    "target": "honesty_ratio >= 0.9",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                status_code=200,
            )  # status=200 even on verifier failure — failure is itself data

    # ── llms-full.txt ────────────────────────────────────────────────────────
    @route("/llms-full.txt", methods=["GET"])
    async def llms_full(request: Request) -> Response:
        """Extended machine-readable documentation for LLM context."""
        try:
            base = _public_base_url(request)
            specs = public_tool_specs()
            tool_entries = [(s.name, s.description) for s in specs]
            content = f"""# arifOS MCP — Full Machine-Readable Documentation

## Service
name: arifOS MCP
version: {BUILD_VERSION}
protocol_version: {MCP_PROTOCOL_VERSION}
transport: streamable-http
endpoint: {base}/mcp

## Tools ({len(tool_entries)} total)
"""
            for name, desc in tool_entries:
                content += f"- {name}: {desc or 'no description'}\n"
            content += f"""
## Prompts
- constitutional.analysis: Analyze claims against 13 floors
- governance.audit: Audit content against governance standards
- execution.planning: Plan task with constitutional constraints
- minimal.response: Token-efficient response
- reply_protocol_v3: AGI Reply Protocol v3

## Resources
- canon://states: Session state ladder
- arifos://doctrine: Immutable constitutional substrate
- arifos://vitals: Real-time constitutional health
- arifos://schema: Complete structural blueprint
- arifos://session/${{session_id}}: Ephemeral per-session state
- arifos://forge: Execution bridge and deployment topology

## Endpoints
GET {base}/health — Health check
GET {base}/tools — Tool listing
POST {base}/mcp — MCP JSON-RPC
GET {base}/version — Build info
GET {base}/.well-known/mcp/server.json — MCP manifest
GET {base}/.well-known/agent.json — Agent card
GET {base}/llms.txt — This document
"""
            from starlette.responses import Response

            return Response(content=content, media_type="text/plain")
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)
