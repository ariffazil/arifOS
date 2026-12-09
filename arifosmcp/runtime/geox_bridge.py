"""
arifosmcp/runtime/geox_bridge.py — GEOX SSE MCP Client Bridge

DITEMPA BUKAN DIBERI — Forged, Not Given

Bridges arifOS kernel (port 8088) to GEOX organ (port 18081) via SSE + JSON-RPC POST.
The GEOX FastMCP server uses StreamableHTTP with SSE responses.

Pattern:
1. POST JSON-RPC to /mcp with Accept: text/event-stream
2. Server responds with SSE stream (event: message, data: <json>)
3. Parse SSE events to extract JSON-RPC responses

FIX (2026-07-04): MCP protocol requires session initialization before tools/list.
The bridge now manages a cached session ID with automatic re-initialization on expiry.
"""

from __future__ import annotations

import json
import logging
import math
import os
import statistics
import time
from collections.abc import Sequence
from typing import Any

import httpx

logger = logging.getLogger("arifosmcp.geox_bridge")

# Bare-metal: use localhost. Docker: override via GEOX_BRIDGE_HOST env var.
GEOX_HOST = os.getenv("GEOX_BRIDGE_HOST", "localhost")
# GEOX runs on port 8081 (bare-metal systemd).
GEOX_PORT = int(os.getenv("GEOX_BRIDGE_PORT", "8081"))
GEOX_BASE = f"http://{GEOX_HOST}:{GEOX_PORT}"

# ── MCP Session Cache ────────────────────────────────────────────────────────
# GEOX FastMCP requires a valid Mcp-Session-Id for all requests after initialize.
# We cache the session ID and re-initialize when expired (HTTP 400 "Missing session ID").
_geox_session_id: str | None = None
_geox_session_established_at: float = 0.0
_GEOX_SESSION_TTL_SECONDS = 600  # 10 minutes — conservative; server may expire sooner


async def _ensure_session(client: httpx.AsyncClient) -> str | None:
    """Ensure we have a valid GEOX MCP session. Returns session ID or None.

    MCP lifecycle (spec): initialize → notifications/initialized → tools/call.
    GEOX Phase A1 gate rejects tools/call until initialized is sent (D5 fix).
    """
    global _geox_session_id, _geox_session_established_at

    # Check if cached session is still fresh
    if (
        _geox_session_id
        and (time.time() - _geox_session_established_at) < _GEOX_SESSION_TTL_SECONDS
    ):
        return _geox_session_id

    # Initialize a new session
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "arifos-geox-bridge", "version": "1.0"},
        },
    }

    try:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        resp = await client.post(
            f"{GEOX_BASE}/mcp",
            json=init_payload,
            headers=headers,
        )
        if resp.status_code == 200:
            session_id = resp.headers.get("mcp-session-id")
            if session_id:
                session_id = session_id.strip()
                # D5: complete MCP lifecycle — GEOX lifecycle gate needs this
                try:
                    init_headers = {
                        **headers,
                        "Mcp-Session-Id": session_id,
                    }
                    await client.post(
                        f"{GEOX_BASE}/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "method": "notifications/initialized",
                        },
                        headers=init_headers,
                    )
                    logger.info(
                        "GEOX MCP notifications/initialized sent for session %s…",
                        session_id[:12],
                    )
                except Exception as notify_exc:
                    logger.warning(
                        "GEOX notifications/initialized failed (may still work): %s",
                        notify_exc,
                    )
                _geox_session_id = session_id
                _geox_session_established_at = time.time()
                logger.info(f"GEOX MCP session initialized: {_geox_session_id[:12]}...")
                return _geox_session_id
            else:
                logger.warning("GEOX initialize returned 200 but no mcp-session-id header")
        else:
            logger.warning(f"GEOX initialize returned HTTP {resp.status_code}")
    except Exception as e:
        logger.warning(f"GEOX session initialization failed: {e}")

    return None


async def _post_json_rpc(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    """
    Send a JSON-RPC request to GEOX with MCP session lifecycle management.

    Returns the parsed JSON-RPC result dict.
    Raises on error responses.
    """
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        # Ensure we have a valid session
        session_id = await _ensure_session(client)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        resp = await client.post(
            f"{GEOX_BASE}{endpoint}",
            json=payload,
            headers=headers,
        )

        # Handle session expiry: retry once with fresh session
        if resp.status_code == 400:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get("message", "")
            except Exception:
                err_msg = resp.text[:200]

            if "session" in err_msg.lower():
                logger.info("GEOX session expired, re-initializing...")
                _geox_session_id = None  # force re-init
                session_id = await _ensure_session(client)
                if session_id:
                    headers["Mcp-Session-Id"] = session_id
                    resp = await client.post(
                        f"{GEOX_BASE}{endpoint}",
                        json=payload,
                        headers=headers,
                    )

        if resp.status_code == 406:
            raise ConnectionError(
                "GEOX 406: Client must accept both application/json and text/event-stream. "
                "Check FastMCP transport configuration."
            )

        if resp.status_code >= 400:
            # Try to parse error from JSON body
            try:
                err_data = resp.json()
                msg = err_data.get("error", {}).get("message", resp.text[:200])
            except Exception:
                msg = resp.text[:200]
            raise ConnectionError(f"GEOX HTTP {resp.status_code}: {msg}")

        content_type = resp.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            buffer = b""
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    buffer += line[6:].encode()
        else:
            buffer = b""
            async for chunk in resp.aiter_bytes():
                buffer += chunk

        if not buffer:
            raise ConnectionError("GEOX returned empty response")

        parsed = json.loads(buffer)
        if parsed.get("error"):
            raise ConnectionError(f"GEOX JSON-RPC error: {parsed['error']}")

        return parsed.get("result", {})


async def call_geox_tool(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    actor_id: str | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """
    Call a GEOX MCP tool by name with arguments.

    D3: Always inject session_id/actor_id into top-level args + _envelope so
    GEOX does not fall back to session_id=anonymous / actor_id=anonymous.

    Example:
        result = await call_geox_tool("geox_well_compute_petrophysics", {
            "well_id": "WELL_001",
            "computation": "rhob",
            "params": {}
        }, session_id="SEAL-…", actor_id="arif")
    """
    args = dict(arguments or {})
    # D3 identity propagation — prefer explicit kwargs, then existing args/_envelope
    env = args.get("_envelope") if isinstance(args.get("_envelope"), dict) else {}
    sid = session_id or args.get("session_id") or env.get("session_id")
    aid = actor_id or args.get("actor_id") or env.get("actor_id")
    tid = trace_id or args.get("trace_id") or env.get("trace_id")
    if sid:
        args["session_id"] = sid
    if aid:
        args["actor_id"] = aid
    if tid:
        args["trace_id"] = tid
    # Always attach/merge _envelope for GEOX middleware IDENTITY_INJECT path
    if sid or aid or tid:
        merged = dict(env)
        if sid:
            merged["session_id"] = sid
        if aid:
            merged["actor_id"] = aid
        if tid:
            merged["trace_id"] = tid
        args["_envelope"] = merged
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": args,
        },
    }
    result = await _post_json_rpc("/mcp/", payload)
    # DEBUG: what does GEOX return before structuredContent extraction?
    _has_sc = isinstance(result, dict) and "structuredContent" in result
    _sc_keys = list(result.get("structuredContent", {}).keys())[:10] if _has_sc else []
    _sid = (
        result.get("structuredContent", {}).get("session_id")
        if _has_sc
        else result.get("session_id")
    )
    logger.warning(
        f"BRIDGE_RAW: has_structuredContent={_has_sc} keys={_sc_keys} session_id={_sid!r}"
    )
    # GEOX legacy handler wraps tool output in structuredContent.
    # Extract it so callers receive the actual tool data, not the wrapper.
    if _has_sc:
        return result["structuredContent"]
    return result


async def list_geox_tools() -> list[dict[str, Any]]:
    """List all tools available from GEOX MCP server."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {},
    }
    result = await _post_json_rpc("/mcp/", payload)
    return result.get("tools", [])


async def geox_health_check() -> dict[str, Any]:
    """
    Check GEOX server health via the /health REST endpoint AND tool surface.

    The REST /health endpoint carries domain identity fields
    (domain_law, physics_manifest_hash, identity) that the
    geox_health_check tool may not include. We merge both sources
    so organ attestation can verify GEOX's NATURAL_LAW anchor.
    """
    result: dict[str, Any] = {
        "status": "unhealthy",
        "organ": "GEOX",
        "host": GEOX_HOST,
    }

    # ── REST health endpoint (carries domain identity) ──────────────
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{GEOX_BASE}/health")
            # 2026-12-08 (333-AGI): record that the sensor ANSWERED, so the
            # tool-surface check below can tell "healthy organ" from "blind
            # sensor". Without this, a dead /health and a self-reported red
            # were indistinguishable (both left status at its default).
            result["health_endpoint"] = resp.status_code
            if resp.status_code == 200:
                health_data = resp.json()
                result["status"] = health_data.get("status", "healthy")
                result["version"] = health_data.get("version", "unknown")
                result["identity"] = health_data.get("identity", False)
                result["git_version"] = health_data.get("git_version", "unknown")
                # kernel_verdict passthrough (2026-10-07). GEOX /health publishes
                # it and folds it into its own `status` — a kernel HOLD makes GEOX
                # report status=degraded even though the organ is answering,
                # identity-verified and serving all 27 tools. This bridge copied
                # `status` but dropped `kernel_verdict`, so organ_attestation saw
                # an unexplained "degraded" and could only classify it
                # DEGRADED_CLAIM — an organ failure — which pre-blocked the bridge
                # before GEOX was ever invoked. Forwarding the verdict is what
                # lets attestation separate "this organ is broken" from "this
                # organ is correctly holding at a constitutional gate".
                result["kernel_verdict"] = health_data.get("kernel_verdict")
                # Domain identity — GEOX answers to NATURAL_LAW, not constitution
                result["domain_law"] = health_data.get("domain_law", "NATURAL_LAW")
                result["physics_manifest_hash"] = health_data.get(
                    "physics_manifest_hash", "sha256:missing"
                )
                result["identity_anchor_type"] = "physics_manifest"
                result["identity_anchor_hash"] = result["physics_manifest_hash"]
    except Exception as e:
        result["health_endpoint_error"] = str(e)

    # ── Tool surface check (verifies MCP tools are callable) ────────
    try:
        await call_geox_tool("geox_health_check", {})
        result["tool_surface"] = "reachable"
        # 2026-12-08 (333-AGI) false-green fix: tool liveness never overwrites
        # a red health signal. The old flip (`status = "healthy" # tool works
        # even if /health failed`) collapsed two distinct reds into green — an
        # unreachable /health (blind sensor) and a non-200 /health — the
        # moment the MCP tool answered. An organ that self-reports "unhealthy"
        # on a 200 keeps its own verdict; only a live tool against a blind or
        # non-200 sensor is softened to "degraded", never to "healthy".
        if result.get("status") == "unhealthy" and result.get("health_endpoint") != 200:
            result["status"] = "degraded"  # surface alive, health sensor blind/red
    except Exception as e:
        result["tool_surface_error"] = str(e)
        if result.get("status") != "unhealthy":
            result["status"] = "degraded"

    return result


# ═══════════════════════════════════════════════════════════════════════════════
# QC & CONFIDENCE PIPELINE (GeoX Post-Processing)
# ═══════════════════════════════════════════════════════════════════════════════


def compute_confidence_bands(values: Sequence[float]) -> dict[str, float | None]:
    """
    Compute p10/p50/p90 confidence bands from a series of geoscience values.
    Returns None for all bands if fewer than 3 data points.
    """
    clean = [v for v in values if isinstance(v, int | float) and math.isfinite(v)]
    n = len(clean)
    if n < 3:
        return {"p10": None, "p50": None, "p90": None, "n": n}

    clean_sorted = sorted(clean)
    p10_idx = max(0, int(n * 0.10) - 1)
    p50_idx = int(n * 0.50)
    p90_idx = min(n - 1, int(n * 0.90) - 1)

    return {
        "p10": round(clean_sorted[p10_idx], 4),
        "p50": round(clean_sorted[p50_idx], 4),
        "p90": round(clean_sorted[p90_idx], 4),
        "mean": round(statistics.mean(clean), 4),
        "stdev": round(statistics.stdev(clean), 4) if n > 1 else 0.0,
        "n": n,
    }


def validate_physics_constraint(
    result: dict[str, Any], constraint_type: str = "density"
) -> dict[str, Any]:
    """
    Validate a GEOX computation result against Physics-9 constraints.

    constraint_type:
        density   → rhob must be in [1.9, 2.95] g/cm³
        velocity  → vp must be in [1500, 6000] m/s
        porosity  → phi must be in [0, 0.4]
    """
    constraints = {
        "density": {"key": "rhob", "min": 1.9, "max": 2.95, "unit": "g/cm3"},
        "velocity": {"key": "vp", "min": 1500, "max": 6000, "unit": "m/s"},
        "porosity": {"key": "phi", "min": 0.0, "max": 0.4, "unit": "v/v"},
    }

    spec = constraints.get(constraint_type)
    if not spec:
        return {"valid": False, "error": f"Unknown constraint_type: {constraint_type}"}

    val = result.get(spec["key"])
    if val is None:
        return {"valid": False, "error": f"Missing key: {spec['key']}"}

    if not isinstance(val, int | float) or not math.isfinite(val):
        return {"valid": False, "error": f"Non-numeric value for {spec['key']}: {val}"}

    if val < spec["min"] or val > spec["max"]:
        return {
            "valid": False,
            "error": (
                f"Physics-9 violation: {spec['key']}={val} {spec['unit']} "
                f"outside [{spec['min']}, {spec['max']}]"
            ),
        }

    return {"valid": True, "key": spec["key"], "value": val, "unit": spec["unit"]}


def qc_verify_claim(
    result: dict[str, Any],
    required_evidence_refs: int = 3,
    min_confidence: str = "MEDIUM",
) -> dict[str, Any]:
    """
    Promote a GEOX claim from INGESTED to QC_VERIFIED or flag for review.

    Checks:
    1. At least required_evidence_refs citations
    2. Confidence level >= min_confidence
    3. No Physics-9 violations
    4. Non-null primary result
    """
    confidence_order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CERTAIN": 3}
    issues: list[str] = []

    # 1. Evidence refs
    refs = result.get("evidence_refs", [])
    if len(refs) < required_evidence_refs:
        issues.append(
            f"L03 WITNESS: Only {len(refs)} evidence refs (required {required_evidence_refs})"
        )

    # 2. Confidence
    actual_conf = result.get("confidence", "LOW")
    if confidence_order.get(actual_conf, 0) < confidence_order.get(min_confidence, 1):
        issues.append(f"L07 HUMILITY: Confidence {actual_conf} below threshold {min_confidence}")

    # 3. Physics-9
    physics_check = result.get("physics_check", {})
    if physics_check.get("valid") is False:
        issues.append(f"L09 ANTIHANTU: Physics check failed — {physics_check.get('error')}")

    # 4. Primary result
    primary = result.get("primary_result")
    if primary is None:
        issues.append("L02 TRUTH: No primary result in claim")

    if issues:
        return {
            "claim_state": "QC_HOLD",
            "previous_state": result.get("claim_state", "INGESTED"),
            "issues": issues,
            "verdict": "VOID",
        }

    return {
        "claim_state": "QC_VERIFIED",
        "previous_state": result.get("claim_state", "INGESTED"),
        "issues": [],
        "verdict": "SEAL",
    }
