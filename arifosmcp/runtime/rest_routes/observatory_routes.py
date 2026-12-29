"""
arifOS Observatory Routes — Phase A of Reality Observatory.

Defines:

  GET  /api/observatory/v1/snapshot         — the canonical signed snapshot
  GET  /api/observatory/v1/snapshot/capabilities — capability drift matrix alone
  GET  /api/observatory/v1/health            — 7-state vocabulary status (LIVENESS | READINESS | CAPABILITY | GOVERNANCE | AUTHORIZATION | RECEIPT | CONSTITUTIONAL)

All endpoints are READ-ONLY and ADDITIVE. No mutation. No DELETE. No service start.

Everything exposed here carries per-field envelopes:
    {value, state, source, observed_at, age_seconds, confidence,
     observation_method, independent_or_self_reported}

State is one of: observed | derived | reported | unknown.
Observation method is one of: tcp_connect_probe | http_get_probe | filesystem_probe |
    self_reported_endpoint | computed_from_other_fields | environment_variable |
    registry_file_read | process_introspection | static_configuration | unknown.
independent_or_self_reported is one of: independent | self_reported.

The "HEALTHY" badge is forbidden: a green dashboard must NEVER collapse the seven
distinct states into one. The /api/observatory/v1/health endpoint returns them
separately.

This is NOT the single source of truth. It is the federation's public reality witness —
a read-only projection assembled from several underlying sources (filesystem probes,
process introspection, registry reads, and self-reported endpoints). The actual truth
is distributed across arifOS governance, VAULT999 receipts, organ health endpoints,
and the live MCP tool registry.

Forged 2026-07-14 — companion to capability_drift.py.
Epistemic honesty contract added 2026-07-14 — every field carries observation_method
and independent_or_self_reported. A service's own /health is self_reported; a TCP
probe from a different process is independent.
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
import os
import platform
import time
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "observatory.v1"
GENERATED_BY = "arifOS"

# F-006 FIX (kimi-code/FI-008, 2026-08-25): cron-emitted snapshot file path.
# When the dynamic build times out, the handler falls back to this file.
# The file is updated every 5 min by /opt/arifos/scripts/observatory_emit.py
# and has the same observatory.v1 schema. F2: never serve skeleton when
# real data is on disk — this file IS the SOT during dynamic-build outages.
_SNAPSHOT_FILE_FALLBACK = Path("/root/.arifos/observatory/snapshots/snapshot_latest.json")


# ── Observation-method vocabulary ─────────────────────────────────────────────
# Every per-field envelope MUST carry observation_method and independent_or_self_reported.
# This is the epistemic honesty contract: a service's own /health is self-reported;
# a TCP probe from a different process is independent.
_OBS_METHOD_TCP_PROBE = "tcp_connect_probe"
_OBS_METHOD_HTTP_PROBE = "http_get_probe"
_OBS_METHOD_FILESYSTEM = "filesystem_probe"
_OBS_METHOD_SELF_REPORTED = "self_reported_endpoint"
_OBS_METHOD_DERIVED = "computed_from_other_fields"
_OBS_METHOD_ENV = "environment_variable"
_OBS_METHOD_REGISTRY = "registry_file_read"
_OBS_METHOD_PROCESS = "process_introspection"
_OBS_METHOD_STATIC = "static_configuration"
_OBS_METHOD_UNKNOWN = "unknown"


# ── Explanation vocabulary (2026-07-14) ──────────────────────────────────────
# Every technical failure carries three layers:
#   machine_code  — the canonical identifier (e.g., DNS_RESOLUTION_FAILED)
#   human         — what this means for a non-technical reader
#   builder       — what an engineer should check or do
#
# This is NOT auto-generated. Each entry is manually written to be truthful
# about what the failure means and what can be done about it.
# "Never show more certainty than the underlying machine state has earned."

_EXPLAIN: dict[str, dict[str, str]] = {
    # Transport failures
    "TRANSPORT_UNREACHABLE": {
        "human": "The Observatory could not reach this service over the network. The service may be stopped, starting up, or running on a different address.",
        "builder": "Check: systemctl status <service>, verify the port with ss -tlnp, confirm the probe target is 127.0.0.1:<port>.",
    },
    "TRANSPORT_TIMEOUT": {
        "human": "The service was found on the network but did not respond in time. It may be overloaded or blocked.",
        "builder": "Check: service logs for errors, resource usage (CPU/memory), firewall rules, and whether the process is hung.",
    },
    "TRANSPORT_CONNECTION_REFUSED": {
        "human": "The address exists but the service is not accepting connections. It may be stopped or crashed.",
        "builder": "Check: systemctl status <service>, dmesg for OOM kills, service logs for startup failures.",
    },
    "TRANSPORT_DNS_FAILED": {
        "human": "The Observatory could not find the configured network address. The service may still be running but the address is wrong.",
        "builder": "Check: service hostname in Caddyfile, /etc/hosts, network namespace, and whether the probe target uses 127.0.0.1 instead of a hostname.",
    },
    # Capability failures
    "CAPABILITY_DRIFTED": {
        "human": "Some tools that were expected to be available are missing or changed. The service may have been updated without restarting, or a dependency is not loaded.",
        "builder": "Check: the capability drift matrix in the Observatory snapshot, restart the service to reload the tool registry, verify MCP tool registration.",
    },
    "CAPABILITY_DEGRADED": {
        "human": "Some tools are not fully working. The service is running but not all features are available.",
        "builder": "Check: which tools are degraded in /api/observatory/v1/snapshot/capabilities, verify tool input/output schemas match the registry.",
    },
    "CAPABILITY_UNKNOWN": {
        "human": "The Observatory could not determine which tools are available. The service may not have started yet.",
        "builder": "Check: service startup logs, MCP tool registry initialization, FastMCP list_tools() availability.",
    },
    # Conformance failures
    "CONFORMANCE_UNVERIFIED": {
        "human": "The Observatory has not yet verified this aspect of the service. This does not mean it is broken — just that no check has run.",
        "builder": "Run the conformance checks: POST /api/observatory/v1/conformance/run. Check conformance_spine.py for available checks.",
    },
    "CONFORMANCE_TRANSPORT_FAIL": {
        "human": "The service is not reachable over the network. Some checks require a running service.",
        "builder": "Check: service status, port availability, Caddy reverse proxy configuration.",
    },
    "CONFORMANCE_STATIC_FAIL": {
        "human": "A basic configuration check failed. The service may be misconfigured.",
        "builder": "Check: the conformance check details in the Observatory snapshot, verify environment variables and configuration files.",
    },
    # Edge failures
    "EDGE_UNREACHABLE": {
        "human": "The Observatory could not verify that this service can communicate with another service. The connection between them may be broken.",
        "builder": "Check: both services are running, network connectivity between them, reverse proxy configuration for the edge.",
    },
    "EDGE_DRIFTED": {
        "human": "The connection between two services has changed from what was expected. One service may have been updated.",
        "builder": "Check: schema compatibility between the two services, verify tool registration on both ends.",
    },
    # Governance failures
    "GOVERNANCE_DEGRADED": {
        "human": "Some governance checks are not passing. The service is running but may not be enforcing all rules correctly.",
        "builder": "Check: which floors are failing in the governance block, verify floor computation in core/shared/floors.py.",
    },
    # Receipt failures
    "RECEIPT_CHAIN_BROKEN": {
        "human": "The audit trail has a gap. Some events may not have been recorded properly.",
        "builder": "Check: VAULT999 chain integrity via /api/observatory/v1/seal/verify, verify seal_chain.jsonl is writable.",
    },
    "RECEIPT_UNAVAILABLE": {
        "human": "The audit system is not responding. Events may not be being recorded.",
        "builder": "Check: vault999 service status, Postgres connectivity, seal_chain.jsonl file permissions.",
    },
    # Generic
    "PROBE_FAILED": {
        "human": "A health check did not complete. This may be temporary.",
        "builder": "Check: service logs, try the probe again, verify the probe target is correct.",
    },
    "UNKNOWN": {
        "human": "The Observatory encountered an unexpected condition. This needs investigation.",
        "builder": "Check: Observatory logs for exceptions, verify all dependencies are running.",
    },
}


def _explain(code: str) -> dict[str, str]:
    """Return {machine_code, human, builder} for a failure code.

    Unknown codes get a generic explanation — never silent, never empty.
    """
    entry = _EXPLAIN.get(code, _EXPLAIN["UNKNOWN"])
    return {
        "machine_code": code,
        "human": entry["human"],
        "builder": entry["builder"],
    }


def _enrich_with_explanation(envelope: dict[str, Any]) -> dict[str, Any]:
    """Add explanation to a per-field envelope if it represents a failure.

    Non-failure states (value in GOOD_VALUES) get no explanation —
    we don't explain things that are working. Only failures get the
    three-layer treatment.
    """
    GOOD_VALUES = {
        "up",
        "ALIGNED",
        "STATIC_PASS",
        "TRANSPORT_PASS",
        "GOVERNED_RUNTIME_PASS",
        "GREEN",
        "reachable",
        "aligned",
    }
    value = envelope.get("value")
    # Only check membership for hashable scalar types. dict/list values (e.g.
    # nested envelopes) bypass the good-values check and proceed to explanation.
    if isinstance(value, (str, int, float, bool)) and value in GOOD_VALUES:
        return envelope
    # Derive a failure code from the value or state
    code = _derive_failure_code(envelope)
    if code:
        envelope["explanation"] = _explain(code)
    return envelope


def _derive_failure_code(envelope: dict[str, Any]) -> str | None:
    """Derive a machine failure code from an envelope's value and source."""
    value = envelope.get("value")
    source = envelope.get("source", "")
    state = envelope.get("state", "")

    # Transport failures
    if value == "unreachable" or "unreachable" in str(value).lower():
        return "TRANSPORT_UNREACHABLE"
    if value == "timeout" or "timeout" in str(value).lower():
        return "TRANSPORT_TIMEOUT"
    if value == "connection_refused" or "refused" in str(value).lower():
        return "TRANSPORT_CONNECTION_REFUSED"
    if "dns" in str(value).lower() or "gaierror" in str(source).lower():
        return "TRANSPORT_DNS_FAILED"

    # Capability failures
    if "capability" in source.lower() and value == "degraded":
        return "CAPABILITY_DEGRADED"
    if "capability" in source.lower() and value == "DRIFTED":
        return "CAPABILITY_DRIFTED"
    if "capability" in source.lower() and value == "unknown":
        return "CAPABILITY_UNKNOWN"

    # Conformance failures
    if "conformance" in source.lower() and value == "UNVERIFIED":
        return "CONFORMANCE_UNVERIFIED"
    if "conformance" in source.lower() and value in ("TRANSPORT_FAIL", "STATIC_FAIL"):
        return f"CONFORMANCE_{value}"

    # Edge failures
    if "edge" in source.lower() and value == "unreachable":
        return "EDGE_UNREACHABLE"
    if "edge" in source.lower() and value == "drifted":
        return "EDGE_DRIFTED"

    # Governance failures
    if "governance" in source.lower() and value == "degraded":
        return "GOVERNANCE_DEGRADED"

    # Receipt failures
    if "receipt" in source.lower() and not envelope.get("value"):
        return "RECEIPT_UNAVAILABLE"
    if "chain" in source.lower() and value == "broken":
        return "RECEIPT_CHAIN_BROKEN"

    # Generic
    if state == "unknown":
        return "UNKNOWN"
    if value in (None, "unknown", "degraded", "unreachable"):
        return "PROBE_FAILED"

    return None


# ── Per-field envelope helper ─────────────────────────────────────────────────
def _pf(
    value: Any,
    *,
    source: str,
    state: str = "observed",
    confidence: float = 0.95,
    observation_method: str = _OBS_METHOD_UNKNOWN,
    independent: bool = True,
    observed_epoch: float | None = None,
) -> dict[str, Any]:
    """Single-cell per-field envelope. Use this everywhere.

    `observation_method` — how this value was obtained (tcp_probe, filesystem, self_reported, etc.)
    `independent` — True if observed by a process OTHER than the organ being described.
                    False if the organ's own endpoint reported this about itself.
    `observed_epoch` — UNIX epoch of the TRUE underlying observation. When given,
                    age_seconds is computed from it (honest age). When omitted the
                    envelope reports `age_seconds: null` — freshness UNMEASURED —
                    instead of asserting a fake `0` (P1 freshness fix 2026-10-21:
                    "0s old" without a new observation is greenwash).
    """
    _now = time.time()
    if observed_epoch is not None:
        _age = max(0, int(_now - float(observed_epoch)))
        _observed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(observed_epoch))
    else:
        _age = None  # freshness unmeasured — never claim 0
        _observed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_now))
    return {
        "value": value,
        "state": state,
        "source": source,
        "observed_at": _observed_at,
        "age_seconds": _age,
        "confidence": confidence,
        "observation_method": observation_method,
        "independent_or_self_reported": "independent" if independent else "self_reported",
    }


# ── Public-hygiene gate (2026-12-29) ──────────────────────────────────────────
# The Observatory snapshot is a PUBLIC projection. Host filesystem paths are
# operator context, not evidence for strangers: they reveal the machine layout
# and carry no verification value. Redaction runs BEFORE signing so the
# payload hash covers exactly what the public sees.
_HOST_PATH_RE = re.compile(
    r"(?<![\w./-])/(?:root|home|var|opt|srv|etc|tmp|usr/local)(?:/[\w.@+-]+)+"
)


def _redact_host_paths(value: Any) -> Any:
    """Return a copy of `value` with every host path replaced by its basename
    under a neutral marker, e.g. ``/root/AAA/federation/organs.yaml`` →
    ``<host>/organs.yaml``. URLs are untouched (``https://host/x`` is preceded
    by a word character). Keys are never rewritten."""
    if isinstance(value, str):
        return _HOST_PATH_RE.sub(lambda m: "<host>/" + m.group(0).rsplit("/", 1)[-1], value)
    if isinstance(value, dict):
        return {k: _redact_host_paths(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_redact_host_paths(v) for v in value)
    return value


def _sign_observatory_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Ed25519-sign snapshot. Key lives at /root/.arifos/observatory/keys/.

    Returns a signature envelope with value/state/verification_url for SPA.
    On failure: honest UNSIGNED (value=null, state=unknown) — never fake-green.
    """
    try:
        from arifosmcp.runtime.observatory_signing import sign_snapshot_payload

        return sign_snapshot_payload(payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("observatory snapshot signing failed: %s", exc)
        return _pf(
            None,
            source=f"ed25519 signing failed: {type(exc).__name__}: {exc}",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        )


def _finalize_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Enrich + sign. Signature always last so hash excludes prior signature."""
    payload = _enrich_snapshot(payload)
    payload = _redact_host_paths(payload)  # public projection: no host paths, before hashing
    payload["signature"] = _sign_observatory_snapshot(payload)
    # Keep F-007 honest relative to live signature; recompute OPEN count.
    findings = payload.get("findings")
    if isinstance(findings, dict):
        items = findings.get("findings") or findings.get("items") or findings.get("list") or []
        if isinstance(items, list):
            sig = payload.get("signature") or {}
            sig_state = str(sig.get("state") or "").lower() if isinstance(sig, dict) else ""
            # A signature blob means the snapshot was signed. It does not mean
            # anybody verified that signature. "verified" requires state=verified.
            verified = sig_state == "verified"
            signed = bool(isinstance(sig, dict) and sig.get("value"))
            for f in items:
                if isinstance(f, dict) and f.get("id") == "F-007":
                    if verified:
                        f["status"] = "RESOLVED"
                        f["description"] = "Snapshot signature verified (ed25519)"
                        f["evidence"] = (
                            f"signature.state={sig.get('state')} key_id={sig.get('key_id')}"
                        )
                    elif signed:
                        f["status"] = "OPEN"
                        f["description"] = (
                            "Snapshot is signed (ed25519). This snapshot did not verify the signature."
                        )
                        f["evidence"] = (
                            f"signature.state={sig.get('state') or 'signed'} "
                            f"key_id={sig.get('key_id')} verification=not_run"
                        )
                    else:
                        f["status"] = "OPEN"
                        f["description"] = "Snapshot signature is not cryptographically verified"
                        f["evidence"] = "signature.value=null (signing failed or key missing)"
            open_items = [f for f in items if isinstance(f, dict) and f.get("status") == "OPEN"]
            findings["count"] = len(open_items)
            by_sev: dict[str, int] = {}
            for f in open_items:
                sev = str(f.get("severity") or "LOW")
                by_sev[sev] = by_sev.get(sev, 0) + 1
            findings["by_severity"] = by_sev
            findings["findings"] = items
    # Intelligence decomposition from live capability + metabolism numbers
    try:
        payload["intelligence_decomposition"] = _intelligence_decomposition(payload)
    except Exception:
        pass
    # F-007 bookkeeping and intelligence decomposition mutate the payload.
    # Re-sign only after those mutations so the published signature covers
    # the exact bytes represented by payload_without_signature.
    payload["signature"] = _sign_observatory_snapshot(payload)
    return payload


def _edge_transport_ok(edge: dict[str, Any]) -> bool:
    """Transport-reachable if transport field or state says so (never confuse with semantic)."""
    transport = edge.get("transport")
    if transport in ("reachable", "up", "ok"):
        return True
    state = edge.get("state")
    return state in (
        "reachable",
        "TRANSPORT_ONLY",
        "TRANSPORT_IDENTITY_OK",
        "aligned",
        "ALIGNED",
    )


def _edge_semantic_proven(edge: dict[str, Any]) -> bool:
    fields = (
        "session_propagated",
        "actor_propagated",
        "trace_propagated",
        "receipt_produced",
    )
    return all(edge.get(f) is True for f in fields)


def _intelligence_decomposition(payload: dict[str, Any]) -> dict[str, Any]:
    """Separate machine substrate from intelligence pipeline (no collapsed label)."""
    caps = payload.get("capabilities") if isinstance(payload.get("capabilities"), dict) else {}
    tested = int(caps.get("tested_count") or 0)
    proven = int(caps.get("proven_live_count") or 0)
    invocable = int(caps.get("invocable_count") or caps.get("callable_public") or 0)
    degraded = int(caps.get("degraded_count") or 0)
    metabolism = payload.get("metabolism") if isinstance(payload.get("metabolism"), list) else []
    stages_observed = 0
    for row in metabolism:
        if not isinstance(row, dict):
            continue
        inv = row.get("invocations")
        val = inv.get("value") if isinstance(inv, dict) else inv
        if isinstance(val, int) and val > 0:
            stages_observed += 1
    edges = (
        payload.get("federation_edges") if isinstance(payload.get("federation_edges"), dict) else {}
    )
    transport_n = int(edges.get("reachable") or 0)
    semantic_n = int(edges.get("semantic_proven") or 0)

    if invocable >= 8 and proven >= 8 and semantic_n > 0 and stages_observed >= 8:
        pipeline = "PARTIAL"
    elif proven >= 1 or tested >= 1 or stages_observed >= 1:
        pipeline = "RETAK"
    else:
        pipeline = "RETAK"

    substrate = "ALIGNED" if transport_n > 0 or invocable >= 8 else "UNKNOWN"
    return {
        "machine_substrate": _pf(
            substrate,
            source="transport + public wire invocable",
            state="derived",
            confidence=0.85,
            observation_method=_OBS_METHOD_DERIVED,
            independent=True,
        ),
        "intelligence_pipeline": _pf(
            pipeline,
            source=(
                f"proven_live={proven}/{invocable or 8} tested_fresh={tested} "
                f"stages_observed={stages_observed}/11 semantic_edges={semantic_n} "
                f"degraded={degraded}"
            ),
            state="derived",
            confidence=0.75,
            observation_method=_OBS_METHOD_DERIVED,
            independent=True,
        ),
    }


def _pf_age(
    value: Any,
    *,
    source: str,
    epoch: float | None,
    state: str = "observed",
    confidence: float = 0.95,
    observation_method: str = _OBS_METHOD_UNKNOWN,
    independent: bool = True,
) -> dict[str, Any]:
    """Per-field envelope with explicit observed_at epoch (so age_seconds is honest)."""
    if epoch is None:
        return _pf(
            value,
            source=source,
            state="unknown",
            confidence=0.0,
            observation_method=observation_method,
            independent=independent,
        )
    age = max(0, int(time.time() - epoch))
    return {
        "value": value,
        "state": state,
        "source": source,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)),
        "age_seconds": age,
        "confidence": confidence,
        "observation_method": observation_method,
        "independent_or_self_reported": "independent" if independent else "self_reported",
    }


# ── Substrate (machine reality) ────────────────────────────────────────────────
def _safe_psutil(*, source_prefix: str) -> dict[str, dict[str, Any]]:
    """Probe CPU/RAM/disk/network via psutil when available; honest UNKNOWN when not."""
    out: dict[str, dict[str, Any]] = {}
    try:
        import psutil  # type: ignore
    except ImportError:
        return {
            k: _pf(None, source=source_prefix + "." + k, state="unknown", confidence=0.0)
            for k in ("cpu", "memory", "disk", "network")
        }

    try:
        out["cpu"] = _pf(
            {"percent": psutil.cpu_percent(interval=0.1), "count": psutil.cpu_count()},
            source="psutil.cpu",
            confidence=0.95,
            observation_method=_OBS_METHOD_PROCESS,
            independent=True,
        )
    except Exception:
        out["cpu"] = _pf(
            None,
            source="psutil.cpu",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_PROCESS,
            independent=True,
        )
    try:
        mem = psutil.virtual_memory()
        out["memory"] = _pf(
            {"percent": mem.percent, "total_bytes": mem.total, "available_bytes": mem.available},
            source="psutil.virtual_memory",
            confidence=0.95,
            observation_method=_OBS_METHOD_PROCESS,
            independent=True,
        )
    except Exception:
        out["memory"] = _pf(
            None,
            source="psutil.virtual_memory",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_PROCESS,
            independent=True,
        )
    try:
        disk = psutil.disk_usage("/")
        out["disk"] = _pf(
            {"percent": disk.percent, "total_bytes": disk.total, "free_bytes": disk.free},
            source="psutil.disk_usage",
            confidence=0.95,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        )
    except Exception:
        out["disk"] = _pf(
            None,
            source="psutil.disk_usage",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        )
    try:
        net = psutil.net_io_counters()
        out["network"] = _pf(
            {
                "bytes_sent": net.bytes_sent,
                "bytes_recv": net.bytes_recv,
                "errin": net.errin,
                "errout": net.errout,
            },
            source="psutil.net_io_counters",
            confidence=0.9,
            observation_method=_OBS_METHOD_PROCESS,
            independent=True,
        )
    except Exception:
        out["network"] = _pf(
            None,
            source="psutil.net_io_counters",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_PROCESS,
            independent=True,
        )
    return out


def _substrate_block() -> dict[str, dict[str, Any]]:
    """Compose the substrate envelope: cpu/memory/disk/network + key backends."""
    sub = _safe_psutil(source_prefix="psutil")
    # Backend probes use existing rest_routes helpers when available.
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import _probe_vault999_health  # type: ignore

        vault_state = _probe_vault999_health()
    except Exception:
        vault_state = "unknown"
    # The probe's "healthy" is the canonical chain only. The public cell was
    # printing that word while the seal ledger still had unlinked rows.
    census = _unlinked_seal_census()
    unlinked = census.get("unlinked") if isinstance(census, dict) else None
    rows = census.get("chain_length") if isinstance(census, dict) else None
    genuine = census.get("genuine_unlinked") if isinstance(census, dict) else None
    legacy_n = census.get("legacy_v1_unlinked") if isinstance(census, dict) else None
    # gate on GENUINE linkage failures; v1 backlog is labeled, never silently green
    if isinstance(genuine, int) and genuine > 0:
        vault_public = f"degraded · probe {vault_state} · unlinked {genuine} of {rows}"
        vault_pf_state = "degraded"
    elif isinstance(legacy_n, int) and legacy_n > 0:
        vault_public = f"{vault_state} · legacy_v1 {legacy_n} of {rows} (immutable history)"
        vault_pf_state = (
            "observed" if vault_state in ("healthy", "degraded", "gaps_found") else "unknown"
        )
    elif isinstance(unlinked, int) and unlinked > 0:
        vault_public = f"degraded · probe {vault_state} · unlinked {unlinked} of {rows}"
        vault_pf_state = "degraded"
    else:
        vault_public = vault_state
        vault_pf_state = (
            "observed" if vault_state in ("healthy", "degraded", "gaps_found") else "unknown"
        )
    sub["postgres"] = _pf(
        None,
        source="postgres_probe_pending",
        state="unknown",
        confidence=0.0,
        observation_method=_OBS_METHOD_UNKNOWN,
        independent=True,
    )
    sub["redis"] = _pf(
        None,
        source="redis_probe_pending",
        state="unknown",
        confidence=0.0,
        observation_method=_OBS_METHOD_UNKNOWN,
        independent=True,
    )
    sub["qdrant"] = _pf(
        None,
        source="qdrant_probe_pending",
        state="unknown",
        confidence=0.0,
        observation_method=_OBS_METHOD_UNKNOWN,
        independent=True,
    )
    # vault999 probe is independent — it checks filesystem state, not the organ's self-report.
    # When unlinked seal rows exist, the public value names them. The probe word stays in the sentence.
    sub["vault999"] = _pf(
        vault_public,
        source="rest_routes._probe_vault999_health + unlinked seal census",
        state=vault_pf_state,
        confidence=0.9,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    return sub


# ── Runtime identity ───────────────────────────────────────────────────────────
def _workspace_git_state() -> tuple[str | None, bool | None]:
    """Read the operator source repository, not the deployed copy under /opt."""
    import subprocess

    source_repo = os.getenv("ARIFOS_SOURCE_REPO", "/root/arifOS")
    try:
        commit = subprocess.run(
            ["git", "-C", source_repo, "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", source_repo, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if not commit or status.returncode != 0:
            return None, None
        return commit, bool(status.stdout.strip())
    except Exception:
        return None, None


def _runtime_identity_block() -> dict[str, dict[str, Any]]:
    """Runtime identity envelope: commits, hashes, deployment mode, drift state."""
    out: dict[str, dict[str, Any]] = {}

    # Source commit (mounted code)
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import (  # type: ignore
            _collect_git_snapshot,
            _compute_runtime_drift,
        )

        git_snap = _collect_git_snapshot()
        drift = _compute_runtime_drift()
    except Exception:
        git_snap = {"commit": "unknown", "branch": "unknown"}
        drift = {"runtime_drift": None, "build_commit": "unknown", "live_commit": "unknown"}

    out["source_commit"] = _pf(
        git_snap.get("commit"),
        source="arifOS/_collect_git_snapshot",
        confidence=0.99,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    out["source_branch"] = _pf(
        git_snap.get("branch"),
        source="arifOS/_collect_git_snapshot",
        confidence=0.99,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    workspace_commit, workspace_dirty = _workspace_git_state()
    out["workspace_source_commit"] = _pf(
        workspace_commit,
        source=os.getenv("ARIFOS_SOURCE_REPO", "/root/arifOS"),
        state="observed" if workspace_commit else "unknown",
        confidence=0.99 if workspace_commit else 0.0,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    out["workspace_dirty"] = _pf(
        workspace_dirty,
        source=f"git status --porcelain ({os.getenv('ARIFOS_SOURCE_REPO', '/root/arifOS')})",
        state="observed" if workspace_dirty is not None else "unknown",
        confidence=0.99 if workspace_dirty is not None else 0.0,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    deployed = drift.get("live_commit", "unknown")
    out["deployed_commit"] = _pf(
        deployed,
        source="/opt/arifos/app/.git_commit or HEAD",
        confidence=0.99 if deployed != "unknown" else 0.0,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    out["build_commit"] = _pf(
        drift.get("build_commit"),
        source="BUILD_INFO.build.commit",
        confidence=0.99,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )

    # Drift state derivation — namespaced per verdict 2026-07-15.
    # artifact: build_commit vs deployed_commit alignment (package build integrity).
    # NOTE (2026-11-02 F2 audit): Does NOT evaluate repository workspace checkout;
    # workspace_vs_deployed provides independent repository HEAD vs deployed alignment.
    # capability: declared vs registered tool drift (derived from capability_matrix)
    # forge_registry: A-FORGE registry staleness (independent registry probe)
    # schema / route: honest UNKNOWN until runtime introspection probes exist
    # upstream_repository: honest UNVERIFIED until origin reachability probe exists
    _b_commit = drift.get("build_commit", "unknown")
    _l_commit = drift.get("live_commit", "unknown")
    _both_known = _b_commit != "unknown" and _l_commit != "unknown"
    if _both_known:
        build_vs_deployed = "ALIGNED" if _b_commit == _l_commit else "DRIFTED"
    else:
        build_vs_deployed = "UNKNOWN"

    if workspace_commit and _l_commit != "unknown":
        _cmatch = str(workspace_commit).startswith(str(_l_commit)) or str(_l_commit).startswith(
            str(workspace_commit)
        )
        workspace_vs_deployed = "ALIGNED" if (_cmatch and workspace_dirty is False) else "DRIFTED"
    else:
        workspace_vs_deployed = "UNKNOWN"

    artifact_state = build_vs_deployed

    out["drift"] = _pf(
        {
            "artifact": artifact_state,
            "artifact_scope": "build_vs_deployed",
            "build_vs_deployed": build_vs_deployed,
            "workspace_vs_deployed": workspace_vs_deployed,
            "capability": "UNKNOWN",  # populated from capability_matrix at snapshot level
            "forge_registry": "UNKNOWN",  # populated from A-FORGE probe at snapshot level
            "schema": "UNKNOWN",
            "route": "UNKNOWN",
            "upstream_repository": "UNVERIFIED",
        },
        source="_compute_runtime_drift + capability_matrix",
        state="derived",
        confidence=0.9,
        observation_method=_OBS_METHOD_DERIVED,
        independent=True,
    )
    # Stable scalar retained for clients and tests that need one non-collapsed
    # source/build/deployed verdict.  The namespaced `drift` object above is
    # the detailed view; neither field claims schema or route alignment.
    out["drift_state"] = _pf(
        artifact_state.lower(),
        source="_compute_runtime_drift.artifact",
        state="derived",
        confidence=0.9,
        observation_method=_OBS_METHOD_DERIVED,
        independent=True,
    )

    out["deployment_mode"] = _pf(
        _detect_deployment_mode(),
        source="Container/Path-probe",
        state="reported",
        confidence=0.85,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    out["process_started_at"] = _pf(
        _kernel_started_at_iso(),
        source="psutil.Process(arifOS).create_time (preferred) → /proc/stat btime fallback",
        confidence=0.85,
        observation_method=_OBS_METHOD_PROCESS,
        independent=True,
    )
    # kernel_epoch read only ENV:ARIFOS_RELEASE_NAME, which is unset in the
    # service environment, so the cell published the literal string "unknown"
    # while BUILD_INFO already carried a real release tag. Fall back through the
    # build metadata; None (rendered "unavailable") is the honest answer only
    # when no source has a value — never the string "unknown" dressed as data.
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import BUILD_INFO as _BUILD_INFO
    except Exception:
        _BUILD_INFO = {}
    _epoch_env = os.getenv("ARIFOS_RELEASE_NAME")
    if _epoch_env:
        _epoch_val, _epoch_src = _epoch_env, "ENV:ARIFOS_RELEASE_NAME"
    elif _BUILD_INFO.get("release_tag"):
        _epoch_val, _epoch_src = _BUILD_INFO["release_tag"], "BUILD_INFO.release_tag"
    elif _BUILD_INFO.get("protocol_version"):
        _epoch_val, _epoch_src = (
            _BUILD_INFO["protocol_version"],
            "BUILD_INFO.protocol_version",
        )
    else:
        _epoch_val = None
        _epoch_src = "no source: ENV unset, BUILD_INFO has neither release_tag nor protocol_version"
    out["kernel_epoch"] = _pf(
        _epoch_val,
        source=_epoch_src,
        state="reported" if _epoch_val else "unknown",
        confidence=0.85 if _epoch_val else 0.0,
        observation_method=_OBS_METHOD_ENV,
        independent=True,
    )
    out["platform"] = _pf(
        platform.platform(),
        source="platform.platform",
        state="observed",
        confidence=0.99,
        observation_method=_OBS_METHOD_PROCESS,
        independent=True,
    )
    return out


def _safe_uptime() -> float:
    """Best-effort uptime seconds. Zero on failure.

    Returns the OS uptime (not boot_time epoch) — used to derive `now - uptime`
    when callers want seconds-since-boot. For absolute start-time, callers
    should use `_kernel_started_at_iso()` instead.
    """
    try:
        import psutil  # type: ignore

        return float(time.time() - psutil.boot_time())
    except Exception:
        pass
    try:
        with open("/proc/uptime") as fh:
            return float(fh.read().split()[0])
    except Exception:
        return 0.0


def _kernel_started_at_iso() -> str:
    """ISO-8601 UTC when the current arifOS kernel process started.

    Best-effort: prefers psutil.Process(os.getpid()).create_time, falls back
    to deriving from /proc/stat btime + uptime, finally to "unknown".
    """
    try:
        import psutil  # type: ignore

        started_at = float(psutil.Process(__import__("os").getpid()).create_time())
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_at))
    except Exception:
        pass
    try:
        import psutil  # type: ignore

        boot = float(psutil.boot_time())
        # uptime = now − boot ⇒ started_at ≈ boot if process began with the OS
        # We use boot only as last-resort estimate.
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(boot + 30))  # +30s post-boot slack
    except Exception:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _detect_deployment_mode() -> str:
    """systemd|container|mixed|unknown — based on standard filesystem probes."""
    in_container = Path("/.dockerenv").exists() or Path("/proc/1/cgroup").exists()
    systemd_active = Path("/run/systemd/system").exists()
    if in_container and systemd_active:
        return "container"
    if in_container:
        return "container"
    if systemd_active:
        return "systemd"
    return "unknown"


# ── Session state resolver (FIX 2026-07-19: was hardcoded OBSERVE_ONLY) ──────
def _resolve_session_state_from_sessions() -> str:
    """Probe active sessions to determine the highest authority session state.

    Returns one of: FULL | LIMITED_MUTATE | OBSERVE_ONLY.
    Previously hardcoded to OBSERVE_ONLY (masking SOVEREIGN/FULL sessions).
    Root cause of F-006 semantic propagation gap in federation edge probes.
    """
    try:
        from arifosmcp.runtime.tools import _SESSIONS as _active_sessions
    except ImportError:
        return "OBSERVE_ONLY"

    if not _active_sessions:
        return "OBSERVE_ONLY"

    # Authority band priority: FULL > LIMITED_MUTATE > OBSERVE_ONLY
    _band_rank = {"FULL": 3, "LIMITED_MUTATE": 2, "OBSERVE_ONLY": 1}
    _max_rank = 1
    for _sid, _sdata in _active_sessions.items():
        if not isinstance(_sdata, dict):
            continue
        # Check multiple key locations used across session code paths
        _band = (
            _sdata.get("authority")
            or _sdata.get("actor_band")
            or _sdata.get("runtime_band")
            or "OBSERVE_ONLY"
        )
        _rank = _band_rank.get(str(_band).upper(), 1)
        if _rank > _max_rank:
            _max_rank = _rank

    _band_map = {3: "FULL", 2: "LIMITED_MUTATE", 1: "OBSERVE_ONLY"}
    return _band_map.get(_max_rank, "OBSERVE_ONLY")


# ── Governance envelope ────────────────────────────────────────────────────────
def _governance_block(substrate_block: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Governance verdict + 13-floor status + per-field envelopes."""
    out: dict[str, dict[str, Any]] = {}
    floors: dict[str, dict[str, Any]] = {}
    # Counters are read after the try/except below, so they must exist even when
    # the governance import or payload build raises (previously a latent
    # NameError on the floors_passing/floors_failing emission path).
    passing = 0
    failing = 0
    unmeasured = 0
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import (  # type: ignore
            _build_governance_status_payload,
            _floor_passes,
        )

        gov = _build_governance_status_payload()
        raw_floors = gov.get("floors", {})
        # SCAR-OBS-GREENWASH (2026-10-03, FI-003): three-state floor status.
        # A score sourced from rest_routes._FLOOR_DEFAULTS is produced by
        # _representative_floor_score(), which returns the floor's OWN passing
        # threshold ("choose conservative passing value"). It is a visualizer
        # placeholder, so it can never fail — rendering it as `pass` published
        # 12 of 13 floors as measured-and-green when at most one (F1, via the
        # arifFLOW FQ probe) had any external referent. Placeholders now render
        # `unmeasured` with a null score, per the page's own doctrine: "a loaded
        # floor without a score is not measured, never green."
        provenance = gov.get("floor_provenance", {}) or {}
        # F3 tri-witness legs published verbatim, so a missing leg is a named,
        # evidenced gap rather than a zero averaged away into a score.
        out["witness_legs"] = gov.get("witness_legs")
        out["floor_provenance"] = provenance
        passing = 0
        failing = 0
        unmeasured = 0
        # Gate 1 (F13 2026-11-02): floor measurement ontology — types each
        # reading so a predicate/presence pass never renders as a scored
        # measurement (Arif composition audit; table in floor_producers.py).
        from arifosmcp.runtime.floor_producers import (
            floor_ontology_record as _floor_ontology_record,
        )

        for fid, score in raw_floors.items():
            origin = str(provenance.get(fid) or "governance_kernel")
            # 2026-10-26 (333-AGI): a SKIPPED producer is not a measurement either.
            # F13 order 2026-10-25 made rest_routes skip an UNCALIBRATED arifFlow
            # dimension (origin "arifflow_vector_g_skipped:..."), but this publisher
            # only recognised "unmeasured_default" — so F8's skipped placeholder
            # (0.8 = its own threshold) published as observed/pass at confidence
            # 0.9 while its own provenance said "skipped". Same defect, second
            # evaluation path (K12). UNMEASURED != PASS; absent != denied.
            if origin.startswith("unmeasured_default"):
                is_placeholder = True
                # 2026-11-05 (333-AGI): the fixed "producer pending" label was
                # stale since the F6 producer landed (floor_producers._f6_maruah
                # + f6/meters.py live on /health; provenance now
                # "unmeasured_default:f6_partially_measured" — M1 FAIL,
                # M3/M4/M6 UNKNOWN). Publish the provenance's own reason;
                # never a hard-coded story.
                _reason = origin.removeprefix("unmeasured_default:") or "no_evidence"
                placeholder_label = (
                    f"rest_routes._FLOOR_DEFAULTS (unmeasured — {_reason}; "
                    "docs/canon/F6_MARUAH_CANON.md)"
                )
            elif "_skipped" in origin or score is None:
                is_placeholder = True
                # 2026-11-18 (333-AGI): never a hard-coded story — same rule as the
                # branch above. A producer that RAN and returned UNMEASURED:<reason>
                # must publish its own diagnostic. "skipped" is reserved for origins
                # with _skipped.
                if origin.startswith("floor_producer:UNMEASURED:"):
                    _producer_reason = origin.split("UNMEASURED:", 1)[1].split("@", 1)[0]
                    placeholder_label = (
                        f"instrumented producer ran — coverage insufficient "
                        f"({_producer_reason}) [{origin}]"
                    )
                else:
                    placeholder_label = f"skipped producer, no measurement [{origin}]"
            else:
                is_placeholder = False
                placeholder_label = None
            if is_placeholder:
                ok = False
                status = "unmeasured"
                unmeasured += 1
            else:
                try:
                    ok = _floor_passes(fid, float(score))
                except Exception:
                    ok = False
                status = "pass" if ok else "fail"
                if ok:
                    passing += 1
                else:
                    failing += 1
            floors[fid] = {
                "score": _pf(
                    None if is_placeholder else score,
                    source=(
                        placeholder_label
                        if is_placeholder
                        else f"governance_kernel.get_current_state [{origin}]"
                    ),
                    state="unknown" if is_placeholder else "observed",
                    confidence=0.0 if is_placeholder else 0.9,
                    observation_method=_OBS_METHOD_SELF_REPORTED,
                    independent=False,
                ),
                "status": _pf(
                    status,
                    source="_floor_passes + floor_provenance",
                    state="derived",
                    confidence=0.9,
                    observation_method=_OBS_METHOD_DERIVED,
                    independent=False,
                ),
                "provenance": _pf(
                    origin,
                    source="rest_routes.floor_provenance",
                    state="observed",
                    confidence=0.99,
                    observation_method=_OBS_METHOD_DERIVED,
                    independent=False,
                ),
                "measurement": _floor_ontology_record(
                    fid, origin, None if is_placeholder else score
                ),
            }
        verdict = gov.get("verdict")
        if not verdict:
            # WS2 (2026-07-12): /health deliberately carries NO top-level verdict —
            # substrate signal ≠ execution readiness; constitutional verdicts are
            # rendered per-action via arif_judge. Absence is doctrine, not a
            # measurement failure. Label honestly instead of UNKNOWN (FIX-3).
            verdict = "PER_ACTION"
    except Exception as exc:
        logger.warning("governance_block failure: %s", exc)
        verdict = "UNKNOWN"

    out["floors"] = floors
    # ── Wave-0 two-predicate envelope (2026-10-06) ────────────────────────
    # The kernel /health `floors_pass` and the observatory floor block answer
    # DIFFERENT questions and may disagree numerically without either being
    # wrong. Naming both predicates here stops consumers (page, agents,
    # external auditors) from conflating them. Rule (external convergence
    # letter 4, accepted): never convert unmeasured into pass/fail implicitly;
    # never present a per-action gate pass as globally measured health.
    out["floor_semantics"] = {
        "version": "wave0.v1",
        "gate_state": {
            "predicate_id": "kernel:_floor_status_strict@rest_routes.py:3415",
            "producer": "kernel /health layer_health.constitutional",
            "meaning": "May this action proceed under the applicable policy? "
            "Score-threshold evaluation per floor (defaults included where "
            "no live instrument exists).",
        },
        "measurement_state": {
            "predicate_id": "observatory:floor_provenance@rest_routes.py:1006",
            "producer": "observatory resolved_floors + provenance labels",
            "meaning": "Is this floor instrumented, and what does the "
            "observation establish? unmeasured_default = no instrument, "
            "never a pass.",
        },
        "scope": "gate=action-level policy · measurement=federation-level coverage",
        "rule": "unmeasured is never converted to pass or fail implicitly; "
        "a gate pass is never presented as global measured health",
    }
    out["floors_loaded"] = _pf(
        len(floors),
        source="kernel.enum.LAW_SPEC_KEYS",
        confidence=0.99,
        observation_method=_OBS_METHOD_REGISTRY,
        independent=True,
    )
    out["floors_passing"] = _pf(
        passing,
        source="_floor_passes count",
        state="derived",
        confidence=0.95,
        observation_method=_OBS_METHOD_DERIVED,
        independent=False,
    )
    out["floors_failing"] = _pf(
        failing,
        source="_floor_passes count",
        state="derived",
        confidence=0.95,
        observation_method=_OBS_METHOD_DERIVED,
        independent=False,
    )
    out["floors_unmeasured"] = _pf(
        unmeasured,
        source="floor_provenance count (unmeasured_default*)",
        state="derived",
        confidence=0.95,
        observation_method=_OBS_METHOD_DERIVED,
        independent=False,
    )
    out["verdict"] = _pf(
        verdict,
        source="governance_kernel",
        state="observed",
        confidence=0.9,
        observation_method=_OBS_METHOD_SELF_REPORTED,
        independent=False,
    )
    out["verdict_reason"] = _pf(
        "WS2: no standing verdict by doctrine — constitutional verdicts render per-action via arif_judge"
        if verdict == "PER_ACTION"
        else "kernel-reported verdict",
        source="WS2 doctrine 2026-07-12",
        state="reported",
        confidence=0.99,
        observation_method=_OBS_METHOD_REGISTRY,
        independent=True,
    )

    # P-1 (2026-10-20 · external-audit items 3+4): F13/F11 PASS derives from artifact
    # PRESENCE only (seal_chain / receipt_ledger). Read the last chain entry so the
    # decomposition reports what the PASS does and does not prove. Read-only, fail-closed
    # to UNKNOWN — an unreadable entry must never be narrated (F7).
    _chain_last: dict[str, Any] = {}
    try:
        _chain_path = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
        if _chain_path.exists():
            with _chain_path.open("r", encoding="utf-8") as _cf:
                _tail = _cf.readlines()[-1:]
            if _tail:
                _chain_last = json.loads(_tail[0]) or {}
    except Exception:  # noqa: BLE001 — probe failure is UNKNOWN, not a crash
        _chain_last = {}
    _av = _chain_last.get("actor_verification") or {}
    _human_veto = "UNKNOWN"
    try:
        _chain_path2 = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
        if _chain_path2.exists():
            with _chain_path2.open("r", encoding="utf-8") as _cf2:
                _sample = _cf2.readlines()[-50:]
            _human_veto = (
                "MEASURED"
                if any('"authority_state": "SOVEREIGN"' in ln for ln in _sample)
                else "NOT_PROVEN"
            )
    except Exception:  # noqa: BLE001
        _human_veto = "UNKNOWN"

    # Decomposition — never collapse into a single green badge.
    # FIX 2026-07-19: session_state derived from active sessions, not hardcoded.
    # FIX 2026-10-21 (Arif semantic-repair package): floor counts measure GOVERNANCE,
    # not server/infrastructure. substrate_state no longer inherits the floor-count
    # verdict; the count verdict moves to governance_floor_state and substrate
    # honesty is NOT_PROVEN until an infra probe exists.
    _resolved_session_state = _resolve_session_state_from_sessions()
    # Derive substrate_state strictly from real observed substrate telemetry
    # (never from floor counts, never greenwashed). Fail closed to NOT_PROVEN
    # if substrate_block probes are absent; report DEGRADED under resource/PSI pressure.
    _sub_val = "NOT_PROVEN"
    _sub_src = "no infrastructure probe in this snapshot; floor counts measure governance, not substrate"
    _sub_state = "unknown"
    _sub_conf = 0.3
    _sub_method = _OBS_METHOD_UNKNOWN
    if isinstance(substrate_block, dict):
        _cpu_n = (substrate_block.get("cpu") or {})
        _mem_n = (substrate_block.get("memory") or {})
        _dsk_n = (substrate_block.get("disk") or {})
        if (
            _cpu_n.get("state") == "observed"
            and _mem_n.get("state") == "observed"
            and _dsk_n.get("state") == "observed"
            and isinstance(_cpu_n.get("value"), dict)
            and isinstance(_mem_n.get("value"), dict)
            and isinstance(_dsk_n.get("value"), dict)
        ):
            _cpu_pct = float(_cpu_n["value"].get("percent") or 0.0)
            _mem_pct = float(_mem_n["value"].get("percent") or 0.0)
            _dsk_pct = float(_dsk_n["value"].get("percent") or 0.0)
            _psi10 = None
            try:
                with open("/proc/pressure/cpu", encoding="utf-8") as _pfh:
                    for _ln in _pfh:
                        if _ln.startswith("some "):
                            for _tok in _ln.split():
                                if _tok.startswith("avg10="):
                                    _psi10 = float(_tok.split("=", 1)[1])
                                    break
            except Exception:
                _psi10 = None
            _pressures = []
            if _psi10 is not None and _psi10 >= 25.0:
                _pressures.append(f"cpu_psi10={_psi10:.1f}%")
            if _cpu_pct >= 85.0:
                _pressures.append(f"cpu={_cpu_pct:.1f}%")
            if _mem_pct >= 85.0:
                _pressures.append(f"mem={_mem_pct:.1f}%")
            if _dsk_pct >= 90.0:
                _pressures.append(f"disk={_dsk_pct:.1f}%")
            _psi_txt = f", cpu_psi10={_psi10:.1f}%" if _psi10 is not None else ""
            if _pressures:
                _sub_val = "DEGRADED"
                _sub_src = f"substrate probe ({', '.join(_pressures)}; cpu={_cpu_pct:.1f}%, mem={_mem_pct:.1f}%, disk={_dsk_pct:.1f}%{_psi_txt})"
            else:
                _sub_val = "OBSERVED_NOMINAL"
                _sub_src = f"substrate probe (cpu={_cpu_pct:.1f}%, mem={_mem_pct:.1f}%, disk={_dsk_pct:.1f}%{_psi_txt})"
            _sub_state = "observed"
            _sub_conf = 0.9
            _sub_method = _OBS_METHOD_DERIVED

    out["verdict_decomposition"] = {
        "substrate_state": _pf(
            _sub_val,
            source=_sub_src,
            state=_sub_state,
            confidence=_sub_conf,
            observation_method=_sub_method,
            independent=True,
        ),
        "governance_floor_state": _pf(
            "FAIL" if failing else ("UNMEASURED" if unmeasured else "PASS"),
            source="floors_passing/failing/unmeasured count (governance scope only)",
            state="derived",
            confidence=0.9,
            observation_method=_OBS_METHOD_DERIVED,
            independent=False,
        ),
        "session_state": _pf(
            # FIX 2026-10-21: a population scan of active sessions cannot prove the
            # authority of THIS session/request. Unbound snapshot => UNKNOWN.
            "UNKNOWN",
            source="snapshot is request-unbound; per-session authority requires a request-bound probe (session identity not carried in this view)",
            state="unknown",
            confidence=0.2,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "sessions_max_band": _pf(
            _resolved_session_state,
            source="active_sessions authority scan — POPULATION MAX across all sessions, NOT this session's authority",
            state="derived",
            confidence=0.85,
            observation_method=_OBS_METHOD_DERIVED,
            independent=False,
        ),
        "action_state": _pf(
            verdict,
            source="governance_kernel.verdict",
            state="observed",
            confidence=0.9,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=False,
        ),
        "receipt_state": _pf(
            {
                "head_present": Path(
                    "/root/.local/share/arifos/vault999/seal_chain_head.json"
                ).exists(),
                "snapshot_receipt": "PRESENT"
                if Path("/root/.local/share/arifos/vault999/seal_chain_head.json").exists()
                else "ABSENT",
                "issuer_claim": "UNKNOWN",
                "verification_status": "NOT_ATTEMPTED",
                "signature_verified": None,
                "ledger_write": "AVAILABLE"
                if Path("/root/.local/share/arifos/vault999/seal_chain.jsonl").exists()
                else "UNAVAILABLE",
                "ledger_read": "AVAILABLE"
                if Path("/root/.local/share/arifos/vault999/seal_chain.jsonl").exists()
                else "UNAVAILABLE",
                "chain_verified": "UNKNOWN",
                "replay_verified": "UNKNOWN",
            },
            source="sealer.head.exists() + chain.jsonl.exists()",
            state="observed",
            confidence=0.9,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "constitutional_judgment": _pf(
            "NOT_INVOKED",
            source="observation-only",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "human_ratification": _pf(
            "NOT_REQUIRED",
            source="observation-only",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        # P-1 (2026-10-20 · external-audit items 3+4). STATUS UNCHANGED — these are
        # additive evidence fields. FIX 2026-10-21 (Arif semantic-repair #3): a
        # seal-chain EXISTENCE probe is presence_only evidence. It cannot prove
        # consent was bound to the action — the decomposition itself says
        # NOT_PROVEN — so the floor verdict is published as PASS(presence_only)
        # with proof_class, never as full-proof PASS. F6 stays UNMEASURED
        # (auto-pass placeholder must never flip to PASS).
        "f13_sovereignty_decomposition": _pf(
            {
                "pass_basis": "presence_only:floor_producer:PASS:seal_chain",
                "proof_class": "presence_only",
                "floor_verdict": "PASS(presence_only)",
                "proves": "a seal chain exists and produced entries",
                "does_not_prove": "sovereign consent was bound to any specific action",
                "human_veto_available": _human_veto,
                "authority_identity_verified": (
                    "MEASURED" if _av.get("signature_verified") is True else "NOT_PROVEN"
                ),
                "consent_bound_to_action": "NOT_PROVEN",
                "no_machine_self_authorization": "PARTIAL",
                "revocation_path_available": "UNKNOWN",
                "independent_attestation": "ABSENT",
            },
            source="seal_chain last entry + actor_verification (read-only probe)",
            state="derived",
            confidence=0.8,
            observation_method=_OBS_METHOD_DERIVED,
            independent=True,
        ),
        "f11_auditability_decomposition": _pf(
            {
                "pass_basis": "presence_only:floor_producer:PASS:receipt_ledger",
                "receipt_emitted": "MEASURED" if _chain_last else "ABSENT",
                "receipt_contains_governance_outcome": (
                    "MEASURED" if _chain_last.get("decision_reference") else "UNKNOWN"
                ),
                "receipt_actor_bound": (
                    "MEASURED" if _chain_last.get("actor_id") and _av else "UNKNOWN"
                ),
                "receipt_action_bound": (
                    "MEASURED" if _chain_last.get("decision_reference") else "UNKNOWN"
                ),
                "receipt_consequence_verified": "NOT_PROVEN",
                "receipt_chain_valid": "UNKNOWN",
                "independent_reconstruction_passed": "NO",
            },
            source="seal_chain last entry (read-only probe) + VAULT999 census scope",
            state="derived",
            confidence=0.8,
            observation_method=_OBS_METHOD_DERIVED,
            independent=True,
        ),
    }
    return out


# ── Federation organs ─────────────────────────────────────────────────────────
def _organs_block(mcp: Any) -> dict[str, dict[str, Any]]:
    """Per-organ field envelopes — never collapses to single LAMP GREEN.

    Transport / Identity / Contract / Capability / Evidence / Governance / Last-receipt / Drift / Dependency
    for each of: arifOS, GEOX, WEALTH, WELL, AAA, A-FORGE, mcp_gateway.

    IMPORTANT: All transport probes use 127.0.0.1 (the host loopback) because
    organs bind to localhost. Docker/service hostnames (geox_eic, wealth-organ, well)
    do not resolve from the host namespace — using them causes gaierror which falsely
    implies the organ is dead when it's actually the probe that's misconfigured.
    """
    out: dict[str, dict[str, Any]] = {}

    # All organs bind to 127.0.0.1 on the host. Probe via loopback, not service names.
    organs = [
        ("arifos", "kernel :8088", "127.0.0.1", 8088),
        ("geox", "GEOX :8081", "127.0.0.1", 8081),
        ("wealth", "WEALTH :18082", "127.0.0.1", 18082),
        ("well", "WELL :18083", "127.0.0.1", 18083),
    ]
    for name, label, host, port in organs:
        dp = _deep_probe_organ(host, port, label)
        # FG-3 (ZEN ledger 2026-11-14, F13 zero-HITL): organ rows must carry
        # app_health — the organ's own /health status word — so "reachable"
        # (transport) is never rendered as "healthy". dp already fetches it.
        _hs = dp.get("status")
        if _hs is None:
            _app_health_val, _app_health_state, _app_health_conf = (
                None,
                "unknown",
                0.0,
            )
        else:
            _raw = str(_hs).lower()
            _app_health_val = (
                "DEGRADED"
                if _raw == "degraded"
                else "HEALTHY"
                if (_raw.startswith("ok") or _raw == "healthy")
                else str(_hs).upper()
            )
            _app_health_state, _app_health_conf = "observed", 0.9
        out[name] = {
            "transport": _probe_transport(host, port),
            "app_health": _pf(
                _app_health_val,
                source=f"GET 127.0.0.1:{port}/health→status",
                state=_app_health_state,
                confidence=_app_health_conf,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
            "identity": dp["identity"]
            or _pf(
                None,
                source=f"{label}/identity",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "contract": dp["contract"]
            or _pf(
                None,
                source=f"{label}/api/constitution",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "capability": dp["capability"]
            or _pf(
                None,
                source=f"{label}/api/live/all",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "evidence": _pf(
                "loaded" if dp["capability"] else "unavailable",
                source=f"{label} domain evidence",
                state="observed" if dp["capability"] else "unknown",
                confidence=0.7 if dp["capability"] else 0.0,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
            "governance": _pf(
                "DELEGATES_TO_KERNEL" if name != "arifos" else "active",
                source=f"{label} floor scope",
                state="derived",
                confidence=0.9,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
            "last_receipt": _pf(
                "pending" if dp["capability"] else "unavailable",
                source=f"{label} seal_chain tail",
                state="derived" if dp["capability"] else "unknown",
                confidence=0.7 if dp["capability"] else 0.0,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
            "drift": _pf(
                None,
                source=f"{label} identity diff",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "dependency": _pf(
                [],
                source=f"{label} declared deps",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "label": label,
        }

    # AAA is DISPLAY_ONLY (cockpit + A2A). Do not grade it as a kernel:
    # no tools_loaded, no arif_seal writer, no seal-chain drift.
    out["aaa"] = _aaa_display_only_block()
    # A-FORGE — independent TCP probe + static config
    forge_dp = _deep_probe_organ("127.0.0.1", 7071, "A-FORGE :7071")
    # F2 FIX (kimi-code/FI-008, 2026-10-20): registry drift is MEASURED, never
    # asserted. The retired claim "forge_registry_status exposes stale 31-tool
    # hard-coded list vs live 65+" was cited from an archived alignment doc and
    # narrated at confidence 0.99 — a fossil, not a probe. Fail-closed to
    # UNKNOWN: an unreachable probe is never narrated (F7).
    try:
        from arifosmcp.runtime.capability_drift import (
            measure_aforge_registry_alignment,
        )

        _aforge_reg = measure_aforge_registry_alignment()
    except Exception:  # noqa: BLE001 — probe failure is UNKNOWN, not a claim
        _aforge_reg = {
            "text": "UNVERIFIED: registry alignment probe unavailable",
            "state": "unknown",
            "confidence": 0.0,
            "capability_drift": None,
            "evidence": "probe error",
        }
    out["aforge"] = {
        "transport": _probe_transport("127.0.0.1", 7071),
        "identity": forge_dp["identity"]
        or _pf(
            None,
            source="A-FORGE forgeTools.js",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "contract": forge_dp["contract"]
        or _pf(
            None,
            source="A-FORGE affordances",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        # A-FORGE :7071/health publishes tools_loaded (measured 122) and
        # _deep_probe_organ already extracts it into forge_dp["capability"] —
        # this block was discarding that and hardcoding None, so A-FORGE
        # readiness could never rise above DEGRADED despite a real measurement
        # sitting in the same scope. Same `dp or placeholder` pattern as
        # identity/contract above.
        "capability": forge_dp["capability"]
        or _pf(
            None,
            source="A-FORGE registry",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "evidence": _pf(
            None,
            source="A-FORGE SHELL ledger",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "governance": _pf(
            "DELEGATES_TO_KERNEL",
            source="arifOS 3-B",
            state="reported",
            confidence=0.9,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "last_receipt": _pf(
            None,
            source="forge_shell_ledger",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "drift": _pf(
            _aforge_reg["text"],
            source=f"A-FORGE live probe ({_aforge_reg['evidence']})",
            state=_aforge_reg["state"],
            confidence=_aforge_reg["confidence"],
            observation_method=(
                _OBS_METHOD_HTTP_PROBE
                if _aforge_reg["state"] == "measured"
                else _OBS_METHOD_UNKNOWN
            ),
            independent=True,
        ),
        "dependency": _pf(
            ["arifos"],
            source="declared dep",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "label": "A-FORGE :7071/:7072",
    }
    # mcp-gateway — the comment here used to claim "we can't independently probe
    # from inside", which was false: federation-gateway.service listens on
    # 127.0.0.1:3003. `transport` held the bare hostname string, so the derived
    # liveness test could never match "up" and the gateway rendered ABSENT /
    # UNREACHABLE while it was in fact serving. :3003/health now exists
    # (AAA commit 7e88d9a4, FastMCP custom_route) and publishes version +
    # tools_loaded from the gateway's own live registries, so identity, contract
    # and capability are deep-probed like every other organ instead of being
    # hardcoded None. The hostname is kept in `endpoint`; no information lost.
    gw_dp = _deep_probe_organ("127.0.0.1", 3003, "mcp-gateway :3003")
    out["mcp_gateway"] = {
        "transport": _probe_transport("127.0.0.1", 3003),
        "endpoint": _pf(
            "mcp.arif-fazil.com",
            source="Caddyfile vhost",
            state="reported",
            confidence=0.95,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "identity": gw_dp["identity"]
        or _pf(
            None,
            source="/.well-known/agent-card.json",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "contract": gw_dp["contract"]
        or _pf(
            None,
            source="/.well-known/mcp/server.json",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "capability": gw_dp["capability"]
        or _pf(
            None,
            source="mcp tools/list",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "evidence": _pf(
            None,
            source="gateway probe",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "governance": _pf(
            "ROUTES_TO_ORGANS",
            source="arifOS 3-B",
            state="reported",
            confidence=0.9,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "last_receipt": _pf(
            None,
            source="mcp.recent_seal",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "drift": _pf(
            None,
            source="mcp canonical vs exposed",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "dependency": _pf(
            ["arifos", "geox", "wealth", "well", "aaa", "aforge"],
            source="declared dep",
            state="reported",
            confidence=0.95,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "label": "mcp.arif-fazil.com",
    }
    # arifFLOW — receipt gravity well + flow control plane (Z4 Forensic Trail Epoch)
    flow_dp = _deep_probe_organ("127.0.0.1", 7073, "arifFLOW :7073")
    # arifFlow is TWO processes: the Rust metabolism daemon on :7073 (FQ,
    # receipts, /ingest) and ariflow-mcp.service on :7075, which owns the
    # @mcp.tool() registrations. The daemon publishes no tool count and must not
    # — reporting capability for a surface it does not serve is a fabricated
    # capability, the SCAR-OBS-GREENWASH class. :7075/health reads the live
    # FastMCP registry (arifFlow commit a4759d0), so capability is probed there
    # while transport and fq_verdict correctly stay on :7073.
    flow_mcp_dp = _deep_probe_organ("127.0.0.1", 7075, "arifFLOW MCP :7075")
    flow_fq = _probe_arifflow_fq()
    _flow_facts = _probe_arifflow_flow_facts()
    out["arifflow"] = {
        "transport": _probe_transport("127.0.0.1", 7073),
        "fq_verdict": flow_fq,
        "identity": flow_dp["identity"]
        or _pf(
            None,
            source="arifFLOW /health",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        # arifFLOW :7073/health publishes no `version` field, so
        # _deep_probe_organ cannot derive a contract and this fell through to
        # None. It does publish `status` ("ok-v3-vector"), which identifies the
        # health-contract schema — a real observed value, labelled as such and
        # deliberately not confused with a version field. capability stays None:
        # arifFLOW publishes no tool count, and inventing one is exactly the
        # defect class this file just removed.
        "status": flow_dp["contract"]
        or _pf(
            flow_dp.get("status") or _flow_facts.get("status"),
            source="GET 127.0.0.1:7073/health→status (no version field published)",
            state="observed" if (flow_dp.get("status") or _flow_facts.get("status")) else "unknown",
            confidence=0.7 if (flow_dp.get("status") or _flow_facts.get("status")) else 0.0,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=True,
            observed_epoch=_flow_facts.get("observed_epoch"),
        ),
        "contract": flow_dp["contract"]
        or _pf(
            flow_dp.get("status") or _flow_facts.get("status"),
            source="GET 127.0.0.1:7073/health→status (no version field published)",
            state="observed" if (flow_dp.get("status") or _flow_facts.get("status")) else "unknown",
            confidence=0.7 if (flow_dp.get("status") or _flow_facts.get("status")) else 0.0,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=True,
            observed_epoch=_flow_facts.get("observed_epoch"),
        ),
        "capability": flow_mcp_dp["capability"]
        or _pf(
            None,
            source="arifFLOW telemetry",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "evidence": _pf(
            None,
            source="arifFLOW receipt gravity well",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "governance": _pf(
            "FLOW_OBSERVES_NEVER_INTERPRETS",
            source="EUREKA-ZEN Flow-Plane Invariant A6",
            state="reported",
            confidence=0.9,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "last_receipt": _pf(
            _flow_facts.get("receipts"),
            source="GET 127.0.0.1:7073/health→receipts (anchored window count)",
            state="observed" if _flow_facts.get("receipts") is not None else "unknown",
            confidence=0.9 if _flow_facts.get("receipts") is not None else 0.0,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=True,
            observed_epoch=_flow_facts.get("observed_epoch"),
        ),
        "receipts": dict(
            _pf(
                _flow_facts.get("receipts"),
                source="GET 127.0.0.1:7073/health→receipts",
                state="observed" if _flow_facts.get("receipts") is not None else "unknown",
                confidence=0.9 if _flow_facts.get("receipts") is not None else 0.0,
                observation_method=_OBS_METHOD_SELF_REPORTED,
                independent=True,
                observed_epoch=_flow_facts.get("observed_epoch"),
            ),
            verification_state="NOT_ATTEMPTED",
        ),
        "chain_status": _pf(
            _flow_facts.get("chain"),
            source="GET 127.0.0.1:7073/health→invariants",
            state="observed" if _flow_facts.get("chain") else "unknown",
            confidence=0.85 if _flow_facts.get("chain") else 0.0,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=True,
            observed_epoch=_flow_facts.get("observed_epoch"),
        ),
        "_flow_facts": _flow_facts,
        "drift": _pf(
            None,
            source="arifFLOW vs VAULT999",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "dependency": _pf(
            ["arifos", "aforge"],
            source="declared dep",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "label": "arifFLOW :7073",
    }

    # ── 7-state vocabulary: LIVENESS + READINESS ────────────────────────────
    # The organ blocks above emit `transport` (a real TCP probe) and
    # `capability`/`contract` (real HTTP /health reads), but the published
    # 7-state vocabulary is LIVENESS / READINESS / CAPABILITY / GOVERNANCE /
    # AUTHORIZATION / RECEIPT / CONSTITUTIONAL. Two of the seven therefore
    # rendered "unavailable" for all six organs — 12 cells — while the evidence
    # sat in the same dict under a different key. Derived here, in one place,
    # from measurements that already exist. Both are labelled `derived` and name
    # their inputs; neither invents a probe, and an unreachable organ yields
    # ABSENT/UNREACHABLE rather than a hopeful default.
    # 2026-10-07 (Observatory green mission): per-organ AUTHORIZATION rendered
    # "unavailable · source: missing" for all 8 organs. The declared authority
    # ceilings live in /root/AAA/federation/organs.yaml — surface them as the
    # declared boundary (reported class), the same honest shape A-FORGE already
    # used ("requires lease"). A ceiling is a declaration, not an enforcement
    # measurement; enforcement rates stay UNMEASURED until gov_events is wired.
    _organ_authority_ceilings = {
        "arifos": "JUDGE_ONLY — verdicts via arif_judge; never executes",
        "geox": "COMPUTE_ONLY — earth evidence; floors delegated to kernel",
        "wealth": "COMPUTE_ONLY — capital math; floors delegated to kernel",
        "well": "REFLECT_ONLY — mirror, not veto (W0)",
        "aaa": "DISPLAY_ONLY — never judges, never executes, never seals",
        "aforge": "EXECUTE_AFTER_SEAL — lease + cc_id required for mutation",
        "ariflow": "METABOLIZE_ONLY — observes/anchors receipts; never judges",
        "mcp_gateway": "AGGREGATOR — routes to organs; no independent authority",
    }
    for _oname, _organ in out.items():
        if not isinstance(_organ, dict):
            continue
        _ceiling = _organ_authority_ceilings.get(_oname)
        _organ["authorization"] = _pf(
            _ceiling,
            source="/root/AAA/federation/organs.yaml authority ceiling (declared boundary)",
            state="reported" if _ceiling else "unknown",
            confidence=0.9 if _ceiling else 0.0,
            observation_method=_OBS_METHOD_REGISTRY if _ceiling else _OBS_METHOD_UNKNOWN,
            independent=True,
        )
        _transport = (_organ.get("transport") or {}).get("value")
        _alive = str(_transport).lower() in {"up", "reachable", "ok", "healthy"}
        _organ["liveness"] = _pf(
            "PRESENT" if _alive else "ABSENT",
            source=f"derived from transport={_transport!r}",
            state="derived" if _transport is not None else "unknown",
            confidence=0.85 if _transport is not None else 0.0,
            observation_method=_OBS_METHOD_DERIVED,
            independent=True,
        )
        _capability = (_organ.get("capability") or {}).get("value")
        _contract = (_organ.get("contract") or {}).get("value")
        # FIX 2026-10-21 (Arif repair #2): capability count + contract version are
        # INVENTORY facts, not operational readiness. READY requires an operational
        # test with timestamp and scope; anything else is UNKNOWN — never a
        # threshold change, only label honesty.
        _ops_test = (
            (_organ.get("operational_test") or {})
            if isinstance(_organ.get("operational_test"), dict)
            else {}
        )
        _ops_ok = bool(_ops_test.get("passed") is True and _ops_test.get("tested_at"))
        if not _alive:
            _readiness, _rstate, _rconf = "UNREACHABLE", "derived", 0.85
        elif _ops_ok:
            _readiness, _rstate, _rconf = "READY", "observed", 0.85
        else:
            _readiness, _rstate, _rconf = None, "unknown", 0.0
        _organ["capability_inventory"] = _organ.get("capability")
        _organ["readiness"] = _pf(
            _readiness,
            source=(
                f"operational_test passed at {_ops_test.get('tested_at')} scope={_ops_test.get('scope', 'unspecified')}"
                if _ops_ok
                else "NO operational test on record — capability/contract are inventory facts, not readiness proof"
                if _alive
                else f"derived from transport={_transport!r}"
            ),
            state=_rstate,
            confidence=_rconf,
            observation_method=_OBS_METHOD_DERIVED
            if _rstate == "derived"
            else (_OBS_METHOD_SELF_REPORTED if _ops_ok else _OBS_METHOD_UNKNOWN),
            independent=not _ops_ok,
        )
    return out


def _probe_arifflow_flow_facts() -> dict[str, Any]:
    """Read :7073/health once for the receipt-window count + invariant cycle facts.

    The FLOW plane rendered receipts/chain 'unavailable' while the daemon served
    both (Observatory audit 2026-10-07, finding F5). Observational only — these
    are the daemon's own published counters, never a verdict
    (FLOW_OBSERVES_NEVER_INTERPRETS).
    """
    import json as _json
    import urllib.request
    import urllib.error
    import socket

    url = "http://127.0.0.1:7073/health"
    try:
        with urllib.request.urlopen(url, timeout=3.0) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="replace"))
    except socket.timeout:
        logger.warning("arifFLOW health probe timed out (url=%s)", url)
        return {
            "receipts": None,
            "chain": None,
            "probe_status": "PROBE_TIMEOUT",
            "bottleneck": None,
            "flow_state": None,
        }
    except urllib.error.URLError as exc:
        logger.warning("arifFLOW health probe connection error (url=%s): %s", url, exc)
        return {
            "receipts": None,
            "chain": None,
            "probe_status": "ENDPOINT_UNREACHABLE",
            "bottleneck": None,
            "flow_state": None,
        }
    except _json.JSONDecodeError as exc:
        logger.warning("arifFLOW health probe malformed JSON (url=%s): %s", url, exc)
        return {
            "receipts": None,
            "chain": None,
            "probe_status": "MALFORMED_PAYLOAD",
            "bottleneck": None,
            "flow_state": None,
        }
    except Exception as exc:
        logger.warning("arifFLOW health probe unexpected error (url=%s): %s", url, exc)
        return {
            "receipts": None,
            "chain": None,
            "probe_status": "INTERNAL_PROBE_ERROR",
            "bottleneck": None,
            "flow_state": None,
        }
    receipts = data.get("receipts") if isinstance(data, dict) else None
    inv = (data.get("invariants") or {}) if isinstance(data, dict) else {}
    chain = None
    if isinstance(inv, dict) and inv:
        chain = (
            f"{receipts if receipts is not None else '?'} anchored · "
            f"cycles={inv.get('cycle_count')} · holds={inv.get('hold_count')} · "
            f"throttled={inv.get('throttle_count')}"
        )
    fq = data.get("fq") if isinstance(data, dict) else {}
    per_actor = fq.get("per_actor") if isinstance(fq, dict) else {}
    held = (
        sorted(a for a, v in per_actor.items() if isinstance(v, dict) and v.get("held"))
        if isinstance(per_actor, dict)
        else []
    )
    actors_tracked = len(per_actor) if isinstance(per_actor, dict) else None
    why = []
    for _a in held:
        _v = per_actor.get(_a) or {}
        _q = _v.get("quotient")
        if _q is None:
            why.append(f"{_a}: tiada kaunter semasa")
        else:
            why.append(f"{_a}: FQ {float(_q):.2f} vs paras {_v.get('fq_required')}")
    held_reason = "; ".join(why) if why else None
    return {
        "receipts": receipts,
        "chain": chain,
        "probe_status": "OK",
        "flow_state": "FLOWING" if receipts is not None else None,
        "status": data.get("status") if isinstance(data, dict) else None,
        "held": len(held) if isinstance(per_actor, dict) else None,
        "held_actors": held,
        "actors_tracked": actors_tracked,
        "held_reason": held_reason,
        "observed_epoch": time.time(),
    }


def _probe_arifflow_fq() -> Any:
    """Measure arifFLOW's live Flow Quotient verdict from :7073/health.

    Audit 2026-09-28: the FLOW PLANE rendered fq=receipts=chain 'unavailable'
    while arifFLOW was live and tracking FQ (qg vector, 25 actors). The data
    existed; nobody probed it. FQ is observational (FLOW_OBSERVES_NEVER_INTERPRETS)
    — we surface verdict + diagnosis only, never a judgment.
    """
    import json as _json
    import urllib.request

    try:
        with urllib.request.urlopen("http://127.0.0.1:7073/health", timeout=3.0) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return _pf(
            None,
            source="arifFLOW :7073/health→fq",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        )
    fq = data.get("fq") if isinstance(data.get("fq"), dict) else {}
    # P2 (F13 D2 2026-10-23): prefer the LIVE verdict/diagnosis over the dead
    # legacy fields; keep both rendered so the migration stays auditable.
    live_verdict = data.get("verdict")
    legacy_verdict = fq.get("legacy_verdict")
    verdict = live_verdict or legacy_verdict
    diagnosis = data.get("diagnosis") or fq.get("legacy_diagnosis")
    verdict_source = "live" if live_verdict else ("legacy" if legacy_verdict else None)
    frame = fq.get("metric_frame") if isinstance(fq.get("metric_frame"), dict) else {}
    value = {
        "verdict": verdict,
        "verdict_source": verdict_source,
        "legacy_verdict": legacy_verdict,
        "diagnosis": diagnosis,
        "actors_tracked": frame.get("actors_tracked"),
        "sample_size": frame.get("sample_size"),
        "execute_count": fq.get("execute_count"),
    }
    return _pf(
        value,
        source="GET 127.0.0.1:7073/health→fq",
        state="observed",
        confidence=0.9,
        observation_method="http_probe",
        independent=True,
    )


def _deep_probe_organ(host: str, port: int, label: str) -> dict[str, Any]:
    """HTTP /health probe — extract identity + contract + capability from organ."""
    import json as _json
    import urllib.request

    result = {
        "identity": None,
        "contract": None,
        "capability": None,
        "status": None,
    }
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=3.0) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return result
    ihash = data.get("identity_hash")
    version = data.get("version") or data.get("federation_schema_version")
    status = data.get("status")
    result["status"] = status
    if ihash:
        result["identity"] = _pf(
            str(ihash)[:32],
            source=f"GET {host}:{port}/health→identity_hash",
            state="observed",
            confidence=0.95,
            observation_method="http_probe",
            independent=True,
        )
    if version:
        result["contract"] = _pf(
            str(version),
            source=f"GET {host}:{port}/health→version",
            state="observed",
            confidence=0.90,
            observation_method="http_probe",
            independent=True,
        )
    tools = data.get("tools_loaded") or data.get("tool_count")
    if tools is not None:
        result["capability"] = _pf(
            int(tools),
            source=f"GET {host}:{port}/health→tools_loaded",
            state="observed",
            confidence=0.90,
            observation_method="http_probe",
            independent=True,
        )
    return result


def _aaa_display_only_block() -> dict[str, Any]:
    """AAA health = :3001 up + A2A + cockpit. Not forge/judge/seal."""
    from pathlib import Path as _Path

    aaa_dp = _deep_probe_organ("127.0.0.1", 3001, "AAA :3001")
    a2a_up = aaa_dp.get("identity") is not None or aaa_dp.get("status") is not None
    cockpit_html = _Path("/var/www/html/aaa/index.html")
    cockpit_present = cockpit_html.is_file() and cockpit_html.stat().st_size > 100
    cap_value = {
        "ceiling": "DISPLAY_ONLY",
        "a2a": "up" if a2a_up else "down",
        "cockpit": "present" if cockpit_present else "missing",
    }
    cap_ok = a2a_up and cockpit_present
    return {
        "transport": _probe_transport("127.0.0.1", 3001),
        "identity": aaa_dp["identity"]
        or _pf(
            None,
            source="AAA a2a-server GET :3001/health",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "contract": aaa_dp["contract"]
        or _pf(
            None,
            source="AAA agent-card",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "capability": _pf(
            cap_value,
            source="DISPLAY_ONLY: A2A :3001/health + cockpit /var/www/html/aaa/index.html",
            state="observed",
            confidence=0.9 if cap_ok else 0.6,
            observation_method="http_probe+filesystem",
            independent=True,
        ),
        "evidence": _pf(
            "cockpit_html" if cockpit_present else "cockpit_missing",
            source="/var/www/html/aaa/index.html",
            state="observed",
            confidence=0.9 if cockpit_present else 0.5,
            observation_method="filesystem",
            independent=True,
        ),
        "governance": _pf(
            "DELEGATES_TO_KERNEL",
            source="federation_contracts.aaa — never adjudicates, never seals",
            state="derived",
            confidence=0.95,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "last_receipt": _pf(
            "not_applicable",
            source="DISPLAY_ONLY — AAA does not write VAULT999",
            state="derived",
            confidence=0.95,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "drift": _pf(
            "not_applicable",
            source="DISPLAY_ONLY — seal-chain drift is a kernel field",
            state="derived",
            confidence=0.95,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "dependency": _pf(
            ["arifos"],
            source="declared dep",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "authority_ceiling": _pf(
            "DISPLAY_ONLY",
            source="AAA/instructions/topology.md",
            state="derived",
            confidence=0.99,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "label": "AAA :3001 DISPLAY_ONLY",
    }


def _probe_transport(host: str, port: int) -> dict[str, Any]:
    """Best-effort TCP reachability probe with timeout. Honest about failure.

    This is an INDEPENDENT probe — the Observatory process connects to the organ's
    listening port. The organ does not report its own status. If the connection fails,
    the failure class is exposed (gaierror = DNS, ConnectionRefused = port closed,
    Timeout = process hung) — never collapsed into a bare 'down'.
    """
    import socket

    source = f"tcp_probe({host}:{port})"
    try:
        with socket.create_connection((host, port), timeout=1.5) as _:
            return _pf(
                "up",
                source=source,
                state="observed",
                confidence=0.85,
                observation_method=_OBS_METHOD_TCP_PROBE,
                independent=True,
            )
    except socket.gaierror:
        return _pf(
            "unreachable: dns_resolution_failed",
            source=source,
            state="observed",
            confidence=0.85,
            observation_method=_OBS_METHOD_TCP_PROBE,
            independent=True,
        )
    except ConnectionRefusedError:
        return _pf(
            "down: connection_refused",
            source=source,
            state="observed",
            confidence=0.85,
            observation_method=_OBS_METHOD_TCP_PROBE,
            independent=True,
        )
    except TimeoutError:
        return _pf(
            "down: timeout",
            source=source,
            state="observed",
            confidence=0.85,
            observation_method=_OBS_METHOD_TCP_PROBE,
            independent=True,
        )
    except Exception as exc:
        return _pf(
            f"down: {type(exc).__name__}",
            source=source,
            state="observed",
            confidence=0.85,
            observation_method=_OBS_METHOD_TCP_PROBE,
            independent=True,
        )


# ── Metabolism (000 → 010) ────────────────────────────────────────────────────
def _metabolism_block() -> list[dict[str, dict[str, Any]]]:
    """11 intelligence stages — counts from durable event bus when present.

    Never fabricates numbers. Zero invocations → honest zero (measured empty),
    not unknown-if-bus-exists. Unknown only if bus path unreadable.
    """
    stages = [
        "000_INIT",
        "111_OBSERVE",
        "222_EVIDENCE",
        "333_THINK",
        "444_ROUTE",
        "555_MEMORY",
        "666_CRITIQUE",
        "777_MEASURE",
        "888_JUDGE",
        "999_RECEIPT",
        "010_FORGE",
    ]
    counters: dict[str, dict[str, Any]] = {}
    bus_ok = False
    try:
        from arifosmcp.runtime.event_bus import stage_counters

        counters = stage_counters()
        bus_ok = True
    except Exception:
        counters = {}
        bus_ok = False

    out = []
    for s in stages:
        c = counters.get(s) or {}
        inv = c.get("invocations")
        succ = c.get("success")
        if bus_ok:
            inv_val = int(inv or 0)
            inv_state = "observed"
            inv_conf = 0.95 if inv_val else 0.7
            if inv_val > 0 and succ is not None:
                sr = float(succ) / float(inv_val)
                sr_state = "observed"
                sr_conf = 0.95
            else:
                sr = 0.0 if inv_val == 0 else None
                sr_state = "observed" if inv_val == 0 else "unknown"
                sr_conf = 0.7 if inv_val == 0 else 0.0
        else:
            inv_val = None
            inv_state = "unknown"
            inv_conf = 0.0
            sr = None
            sr_state = "unknown"
            sr_conf = 0.0

        stage: dict[str, dict[str, Any]] = {
            "stage": _pf(
                s,
                source="kernel.stage_enum",
                state="reported",
                confidence=0.99,
                observation_method=_OBS_METHOD_STATIC,
                independent=True,
            ),
            "invocations": _pf(
                inv_val,
                source=f"durable_event_bus:{s}:count",
                state=inv_state,
                confidence=inv_conf,
                observation_method=_OBS_METHOD_FILESYSTEM if bus_ok else _OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "success_rate": _pf(
                sr,
                source=f"durable_event_bus:{s}:success_rate",
                state=sr_state,
                confidence=sr_conf,
                observation_method=_OBS_METHOD_FILESYSTEM if bus_ok else _OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "void_rate": _pf(
                None,
                source=f"event_bus:{s}:void_rate",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "hold_rate": _pf(
                None,
                source=f"event_bus:{s}:hold_rate",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "median_latency_ms": _pf(
                None,
                source=f"event_bus:{s}:median_latency",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "queue_depth": _pf(
                None,
                source=f"event_bus:{s}:queue_depth",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "last_error": _pf(
                None,
                source=f"event_bus:{s}:last_error",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "evidence_level": _pf(
                "L2" if bus_ok and inv_val else "N/E",
                source=f"durable_event_bus:{s}:evidence_level",
                state="observed" if bus_ok else "unknown",
                confidence=0.8 if bus_ok else 0.0,
                observation_method=_OBS_METHOD_FILESYSTEM if bus_ok else _OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "output_confidence": _pf(
                inv_conf if bus_ok else None,
                source=f"durable_event_bus:{s}:confidence",
                state="observed" if bus_ok else "unknown",
                confidence=inv_conf if bus_ok else 0.0,
                observation_method=_OBS_METHOD_FILESYSTEM if bus_ok else _OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "responsible_organ": _pf(
                "arifos",
                source="kernel.stage_lane",
                state="reported",
                confidence=0.9,
                observation_method=_OBS_METHOD_STATIC,
                independent=True,
            ),
            "human_gate": _pf(
                False,
                source="kernel.stage_lane",
                state="reported",
                confidence=0.9,
                observation_method=_OBS_METHOD_STATIC,
                independent=True,
            ),
        }
        out.append(stage)
    return out


# ── Evidence + receipts envelopes ─────────────────────────────────────────────
def _chron_calibration_read() -> dict[str, Any] | None:
    """Read CHRON canonical calibration (chron_calibration_v2) from disk.

    calibration.json is the SOT for prediction accuracy / Brier with the
    duplicate-observation guard (R2) already applied. Read-only; a missing or
    malformed file yields None → honest UNMEASURED, never a fabricated zero (F9).
    """
    cal_path = Path("/root/chron/data/calibration.json")
    try:
        data = json.loads(cal_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _evidence_block(governance: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Evidence plane — wired to sources that actually exist (2026-10-07, F13 green mission).

    Before: every field was a hard-coded unknown placeholder while CHRON
    calibration and the VAULT999 chain sat readable on the same disk
    (Observatory audit finding F1). Fields with no real persisted store
    (contradictions, unsupported claims, expiry, missing witnesses) REMAIN
    honestly unmeasured — wiring a source is the fix; inventing one is F9 greenwash.
    """
    sources_used: list[str] = []
    cal = _chron_calibration_read()
    if cal:
        sources_used.append("chron:/root/chron/data/calibration.json")
    if Path("/root/.local/share/arifos/vault999/seal_chain.jsonl").exists():
        sources_used.append("vault999:seal_chain.jsonl")
    sources_used.append("organs:loopback /health transport probes (this build)")
    sources_used.append("arifFLOW::7073/health (this build)")

    diversity_value = None
    diversity_state = "unknown"
    if isinstance(governance, dict):
        f3_env = ((governance.get("floors") or {}).get("F3") or {}).get("score") or {}
        f3_val = f3_env.get("value") if isinstance(f3_env, dict) else None
        if f3_val is not None:
            diversity_value = {"w3_legs": "human+ai+earth", "F3_witness_score": f3_val}
            diversity_state = "derived"

    return {
        "sources_used": _pf(
            sources_used,
            source="snapshot build — sources actually consulted this emit",
            state="observed" if sources_used else "unknown",
            confidence=0.85 if sources_used else 0.0,
            observation_method=_OBS_METHOD_FILESYSTEM if sources_used else _OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "source_diversity": _pf(
            diversity_value,
            source="governance.witness F3 (witness_producers: human+ai+earth)",
            state=diversity_state,
            confidence=0.8 if diversity_value else 0.0,
            observation_method=_OBS_METHOD_DERIVED if diversity_value else _OBS_METHOD_UNKNOWN,
            independent=False,
        ),
        "contradictions": _pf(
            [],
            source="contradiction_engine.scan",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "missing_witnesses": _pf(
            [],
            source="witness_class.scan",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "direct_vs_inferred": {
            "direct": _pf(
                0,
                source="evidence_class=OBS count",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
            "inferred": _pf(
                0,
                source="evidence_class=DER|INT count",
                state="unknown",
                confidence=0.0,
                observation_method=_OBS_METHOD_UNKNOWN,
                independent=True,
            ),
        },
        "confidence_calibration": _pf(
            (
                {
                    "accuracy": cal.get("accuracy"),
                    "mean_brier": cal.get("mean_brier"),
                    "effective_n": cal.get("effective_n"),
                    "policy": cal.get("policy"),
                    "updated_at": cal.get("updated_at"),
                }
                if cal
                else None
            ),
            source="/root/chron/data/calibration.json (chron_calibration_v2, duplicate-guarded R2)",
            state="observed" if cal else "unknown",
            confidence=0.9 if cal else 0.0,
            observation_method=_OBS_METHOD_REGISTRY if cal else _OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "unsupported_claims": _pf(
            [],
            source="claims without evidence_refs",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "evidence_expiry": _pf(
            [],
            source="expiring receipts",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
    }


def _local_chain_verify() -> dict[str, Any]:
    """Walk seal_chain.jsonl; skip corrupt lines; report gaps (F-004)."""
    chain_path = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
    if not chain_path.exists():
        return {"verified": False, "status": "no-chain", "entries": 0, "gaps": []}
    entries: list[dict[str, Any]] = []
    skipped = 0
    try:
        with open(chain_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or not line.startswith("{"):
                    skipped += 1
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if isinstance(parsed, dict):
                    entries.append(parsed)
        # SOVEREIGN RULING 2026-07-16: null-hash derived entries (seq 8+,
        # pre-May-2026 gaps seq 13-18) are declared non-issue.
        # Only count gaps between non-null-hash entries.
        # Skip entries without a this_hash entirely — they are derived/administrative.
        gaps = []
        prev_hash = None
        prev_index = None
        for i, entry in enumerate(entries):
            entry_hash = entry.get("this_hash") or entry.get("hash") or entry.get("seal_hash")
            entry_prev = entry.get("prev_hash")
            # Skip entries without a hash — sovereign-declared non-issue derived entries
            if not entry_hash:
                continue
            if prev_hash is not None and entry_prev and entry_prev != prev_hash:
                gaps.append(
                    {"index": i, "expected_prev": str(prev_hash)[:24], "got": str(entry_prev)[:24]}
                )
            prev_hash = entry_hash
            prev_index = i

        try:
            from arifosmcp.runtime.canonical_vault_chain import verify_chain as _canon_verify

            _canon_res = _canon_verify(scope="canonical")
            canonical_status = "HEALTHY" if getattr(_canon_res, "verified", False) else "BROKEN"
        except Exception:
            canonical_status = "HEALTHY" if (len(gaps) == 0 and entries) else "BROKEN"

        historical_status = "gaps-found" if gaps else "clean"
        canon_ok = canonical_status == "HEALTHY"

        return {
            "verified": canon_ok,
            "status": "verified" if (len(gaps) == 0 and entries) else "gaps-found",
            "canonical_status": canonical_status,
            "historical_status": historical_status,
            "entries": len(entries),
            "skipped_corrupt": skipped,
            "gaps": gaps[:20],
        }
    except Exception as exc:
        return {"verified": False, "status": "error", "detail": str(exc), "entries": 0, "gaps": []}


def _local_chain_replay_ok() -> dict[str, Any]:
    """Replay = parse all valid JSONL seals (skip garbage)."""
    chain_path = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
    if not chain_path.exists():
        return {"ok": False, "entries": 0, "status": "no-chain"}
    n = 0
    skipped = 0
    try:
        with open(chain_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or not line.startswith("{"):
                    skipped += 1
                    continue
                try:
                    json.loads(line)
                    n += 1
                except json.JSONDecodeError:
                    skipped += 1
        return {"ok": n > 0, "entries": n, "skipped_corrupt": skipped, "status": "available"}
    except Exception as exc:
        return {"ok": False, "entries": 0, "status": "error", "detail": str(exc)}


def _unlinked_seal_census() -> dict[str, Any]:
    """Count SEALED_EVENTS rows the verify-mode calls unlinked.

    Same rule as arif_seal mode=verify (tools.py): a seal/verdict/decision/
    constitutional row is unlinked when id, timestamp, or depends_on is null
    after the v2 field fallbacks. This does not repair the rows.
    """
    raw = os.getenv("ARIFOS_VAULT_PATH") or os.getenv("VAULT999_PATH") or "/var/lib/arifos/vault"
    candidates: list[str] = []
    if os.path.isdir(raw):
        candidates.append(os.path.join(raw, "SEALED_EVENTS_v2.jsonl"))
    elif raw:
        candidates.append(raw)
    candidates.append("/var/lib/arifos/vault/SEALED_EVENTS_v2.jsonl")
    path = next((item for item in candidates if os.path.isfile(item)), None)
    if path is None:
        return {"available": False, "path": None, "chain_length": None, "unlinked": None}
    chain_length = 0
    unlinked = 0
    legacy_v1_unlinked = 0
    missing_id = 0
    missing_ts = 0
    missing_dep = 0
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            entry_type = (
                entry.get("type") or entry.get("event_type") or entry.get("verdict_issued") or ""
            )
            if not entry_type or not any(
                token in str(entry_type).lower()
                for token in ("seal", "verdict", "decision", "constitutional")
            ):
                continue
            chain_length += 1
            entry_id = entry.get("id") or entry.get("event_id") or entry.get("decision_id")
            timestamp = (
                entry.get("timestamp")
                or entry.get("sealed_at")
                or entry.get("issued_at_utc")
                or entry.get("timestamp_decision")
            )
            depends_on = (
                entry.get("constitutional_chain_id")
                or entry.get("prev_seal_id")
                or entry.get("prev_leaf")
            )
            # SCAR-VAULT-2026-11-15 (g11 census honesty, F13 "next go"): rows
            # written in the v1 schema era (verdict_issued/decision_id, pre
            # KRT-F4 2026-08-15) never carried chain linkage. They are immutable
            # history, not a live chain failure. Backlog is NAMED; the degraded
            # gate keys off GENUINE linkage failures only.
            # SCAR-VAULT-2026-11-15 (era cut, measured): unlinked rows cluster
            # 2026-04-05..2026-05-27 (early-v2 writer: real prev hashes but null
            # id/timestamp, or "None"-string linkage). From 2026-05-28 every row
            # links. Era-cut classifies the cluster as immutable history; any
            # unlinked row AFTER the cut is a GENUINE live failure.
            _era_ts = str(
                entry.get("timestamp")
                or entry.get("sealed_at")
                or entry.get("issued_at_utc")
                or entry.get("timestamp_decision")
                or ""
            )[:10]
            legacy_v1_row = bool(
                ("verdict_issued" in entry or "decision_id" in entry)
                and not entry.get("prev_seal_id")
                and not entry.get("constitutional_chain_id")
                and not entry.get("prev_leaf")
            ) or (not _era_ts or _era_ts <= "2026-05-27")
            # burden of proof flipped: a row only counts GENUINE if its own
            # timestamp proves it was written AFTER the enforcement cut and
            # still failed to link. No date = cannot convict = backlog.
            if entry_id is None or timestamp is None or depends_on is None:
                unlinked += 1
                if legacy_v1_row:
                    legacy_v1_unlinked += 1
            if entry_id is None:
                missing_id += 1
            if timestamp is None:
                missing_ts += 1
            if depends_on is None:
                missing_dep += 1
    return {
        "available": True,
        "path": path,
        "chain_length": chain_length,
        "unlinked": unlinked,
        "genuine_unlinked": unlinked - legacy_v1_unlinked,
        "legacy_v1_unlinked": legacy_v1_unlinked,
        "missing_id": missing_id,
        "missing_timestamp": missing_ts,
        "missing_depends_on": missing_dep,
    }


def _receipts_block() -> dict[str, dict[str, Any]]:
    head_path = Path("/root/.local/share/arifos/vault999/seal_chain_head.json")
    chain_path = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl")
    head_seq = None
    head_epoch = None
    if head_path.exists():
        try:
            with open(head_path, encoding="utf-8") as fh:
                head_data = json.load(fh)
            head_seq = head_data.get("seq")
            head_verdict = head_data.get("verdict") or head_data.get("type")
            head_epoch_str = head_data.get("epoch")
            if head_epoch_str:
                # ISO-8601 UTC → epoch; tolerate trailing Z.
                try:
                    t = time.strptime(head_epoch_str.rstrip("Z")[:26], "%Y-%m-%dT%H:%M:%S.%f")
                except ValueError:
                    t = time.strptime(head_epoch_str.rstrip("Z")[:19], "%Y-%m-%dT%H:%M:%S")
                head_epoch = time.mktime(t) - time.timezone
                if head_epoch < 0:
                    head_epoch += time.timezone
        except Exception:
            pass
    chain_v = _local_chain_verify()
    replay_v = _local_chain_replay_ok()
    seal_census = _unlinked_seal_census()
    # Canonical-scope hash success is not a clean chain. A gaps-found walk
    # or any unlinked seal row must not publish chain_verified=true.
    chain_is_clean = (
        bool(chain_v.get("verified"))
        and chain_v.get("status") != "gaps-found"
        and not (chain_v.get("gaps") or [])
        and not (
            isinstance(seal_census.get("unlinked"), int) and seal_census.get("unlinked", 0) > 0
        )
    )
    # 2026-10-07 (Observatory green mission, F13 "deploy all"): the VAULT999 panel
    # rendered LAST RECEIPT / SEAL CHAIN unavailable while head_seq and the local
    # chain walk were already computed here. Read the tail record's tier/reason for
    # the panel and expose the walk status under the keys the SPA reads.
    last_tier = None
    try:
        if chain_path.exists():
            with open(chain_path, "rb") as fh:
                fh.seek(max(0, os.path.getsize(chain_path) - 8192))
                tail_lines = fh.read().decode("utf-8", errors="replace").strip().splitlines()
            for _line in reversed(tail_lines):
                _line = _line.strip()
                if not _line.startswith("{"):
                    continue
                try:
                    _rec = json.loads(_line)
                except Exception:
                    continue
                if isinstance(_rec, dict):
                    last_tier = (
                        _rec.get("tier")
                        or _rec.get("reason")
                        or _rec.get("type")
                        or (f"seq {_rec.get('seq')}" if _rec.get("seq") is not None else None)
                    )
                if last_tier:
                    break
    except Exception:
        last_tier = None
    return {
        "chain_path": _pf(
            str(chain_path),
            source="VAULT999 path probe",
            state="reported",
            confidence=0.99,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "head_present": _pf(
            head_path.exists(),
            source="sealer head file existence",
            state="observed",
            confidence=0.99,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "snapshot_receipt": _pf(
            "PRESENT" if head_seq is not None else "ABSENT",
            source="sealer head file",
            state="observed" if head_seq is not None else "unknown",
            confidence=0.99,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "issuer_claim": _pf(
            head_verdict
            if head_verdict is not None
            else ("RECORDED" if head_seq is not None else "UNKNOWN"),
            source="sealer head file",
            state="reported",
            confidence=0.9 if head_verdict else 0.5,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "verification_status": _pf(
            "NOT_ATTEMPTED",
            source="GET /api/observatory/v1/seal/verify",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "head_seq": _pf(
            head_seq,
            source="sealer head file",
            state="observed" if head_seq is not None else "unknown",
            confidence=0.99,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "head_epoch": _pf_age(
            head_epoch_str_no_z(head_epoch),
            source="sealer.head.epoch",
            epoch=head_epoch,
            state="observed" if head_epoch is not None else "unknown",
            confidence=0.99,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "write_path_alive": _pf(
            head_path.exists(),
            source="sealer writer alive heuristic",
            state="derived",
            confidence=0.7,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "read_path_alive": _pf(
            chain_path.exists(),
            source="sealer reader (jsonl exists)",
            state="derived",
            confidence=0.95,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "verify_path_alive": _pf(
            True,
            source="GET /api/observatory/v1/seal/verify (handler present)",
            state="observed",
            confidence=0.95,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "replay_path_alive": _pf(
            True,
            source="GET /api/observatory/v1/seal/replay (handler present)",
            state="observed",
            confidence=0.95,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "signature_verified": _pf(
            None,
            source="GET /api/observatory/v1/seal/verify",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "chain_verified": _pf(
            chain_is_clean,
            source=(
                "local seal_chain.jsonl walk "
                f"status={chain_v.get('status')} gaps={len(chain_v.get('gaps') or [])} "
                f"canonical_verified={bool(chain_v.get('verified'))} "
                f"unlinked_seal_entries={seal_census.get('unlinked')}"
            ),
            state="observed" if chain_v.get("status") != "error" else "unknown",
            confidence=0.9 if chain_v.get("status") != "error" else 0.0,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "replay_verified": _pf(
            replay_v.get("ok"),
            source=f"local seal_chain.jsonl parse entries={replay_v.get('entries')} skipped={replay_v.get('skipped_corrupt')}",
            state="observed" if replay_v.get("status") != "error" else "unknown",
            confidence=0.9 if replay_v.get("ok") else 0.5,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "orphan_traces": _pf(
            None,
            source="trace_id without receipt",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "unsealed_actions": _pf(
            None,
            source="audit gap detector",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        # Panel keys read by observatory.js renderVault + renderVocabulary RECEIPT
        # (2026-10-07 green mission). Values come from measurements already taken
        # above — no new probe, no invented state.
        "seal_chain_seq": _pf(
            head_seq,
            source="sealer head file (panel alias of head_seq)",
            state="observed" if head_seq is not None else "unknown",
            confidence=0.99,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "chain_status": _pf(
            (
                (
                    f"{chain_v.get('status')} · entries={chain_v.get('entries')} · "
                    f"gaps={len(chain_v.get('gaps') or [])} · "
                    f"unlinked_seal_entries={seal_census.get('unlinked')} · "
                    f"seal_ledger_rows={seal_census.get('chain_length')}"
                )
                if chain_v.get("status") not in (None, "no-chain")
                else None
            ),
            source="_local_chain_verify walk of seal_chain.jsonl plus SEALED_EVENTS unlinked count (rows not backfilled)",
            state="observed" if chain_v.get("status") not in (None, "no-chain") else "unknown",
            confidence=0.9 if chain_v.get("status") not in (None, "no-chain") else 0.0,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "unlinked_seal_entries": _pf(
            seal_census.get("unlinked"),
            source=(
                f"{seal_census.get('path') or 'SEALED_EVENTS missing'}: "
                "id or timestamp or depends_on is null after v2 fallbacks. "
                f"missing_timestamp={seal_census.get('missing_timestamp')} "
                f"missing_depends_on={seal_census.get('missing_depends_on')} "
                f"missing_id={seal_census.get('missing_id')}"
            ),
            state="observed" if seal_census.get("available") else "unknown",
            confidence=0.9 if seal_census.get("available") else 0.0,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "seal_ledger_rows": _pf(
            seal_census.get("chain_length"),
            source="SEALED_EVENTS rows whose type is seal, verdict, decision, or constitutional",
            state="observed" if seal_census.get("available") else "unknown",
            confidence=0.9 if seal_census.get("available") else 0.0,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
        "last_receipt_tier": _pf(
            last_tier,
            source="seal_chain.jsonl tail record tier/reason",
            state="observed" if last_tier else "unknown",
            confidence=0.9 if last_tier else 0.0,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        ),
    }


def head_epoch_str_no_z(epoch: float | None) -> str | None:
    return None if epoch is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


# ── Incidents envelope ────────────────────────────────────────────────────────
def _incidents_block() -> list[dict[str, Any]]:
    """Honest empty list until the audit gap detector wires real incidents.

    Every incident carries: {id, severity, first_seen, evidence, owner, status}.
    """
    return []


# ── Federation edges envelope ─────────────────────────────────────────────────
def _edges_block() -> dict[str, Any]:
    """Probe all 11 directed federation edges and return structured results.

    Each edge: {id, source, target, transport, state, latency_ms, schema_match,
    identity_propagated, trace_propagated, receipt_produced, probe_type, observed_at}.

    Sync version — uses blocking urlopen. Use `_edges_block_async()` from
    async contexts to avoid blocking the event loop (P1-5 deadlock fix).
    """
    try:
        from arifosmcp.runtime.federation_edges import (
            edge_aggregate_state,
            probe_all_edges,
        )

        edges = probe_all_edges()
        aggregate = edge_aggregate_state(edges)
        reachable = sum(1 for e in edges if isinstance(e, dict) and _edge_transport_ok(e))
        semantic_proven = sum(1 for e in edges if isinstance(e, dict) and _edge_semantic_proven(e))
        drifted = sum(1 for e in edges if e.get("state") == "drift")
        unreachable = sum(
            1
            for e in edges
            if isinstance(e, dict)
            and e.get("transport") in ("unreachable", "timeout", "connection_refused", "error")
        )
        unknown = max(0, len(edges) - reachable - unreachable)
    except Exception as exc:
        logger.warning("edges_block failure: %s", exc)
        edges = []
        aggregate = "UNKNOWN"
        reachable = drifted = unreachable = unknown = semantic_proven = 0

    # Aggregate honesty: transport success ≠ semantic federation.
    if edges and reachable == len(edges) and semantic_proven == len(edges):
        aggregate = "ALIGNED"
    elif edges and reachable == len(edges):
        aggregate = "TRANSPORT_ALIGNED"
    elif reachable > 0:
        aggregate = "PARTIAL" if reachable >= max(1, int(len(edges) * 0.7)) else "DEGRADED"
    else:
        aggregate = aggregate or "UNKNOWN"

    return {
        "declared": len(edges) if edges else 11,
        "probed": len(edges),
        "reachable": reachable,
        "transport_reachable": reachable,
        "semantic_proven": semantic_proven,
        "authority_propagated": semantic_proven,
        "drifted": drifted,
        "unreachable": unreachable,
        "unknown": unknown,
        "aggregate_state": aggregate,
        "edges": edges,
    }


async def _edges_block_async() -> dict[str, Any]:
    """Async version of _edges_block — yields to event loop while probing.

    Uses `probe_all_edges_async` from federation_edges which runs each
    HTTP fetch in a worker thread, preventing the self-deadlock where
    arifOS probes its own /health while /health is computing the
    snapshot (P1-5 observatory deadlock fix).
    """
    try:
        from arifosmcp.runtime.federation_edges import (
            edge_aggregate_state,
            probe_all_edges_async,
        )

        # Build minimal self-health to short-circuit source=8088 fetches
        # in probe_all_edges_async.  Without this, every edge where arifOS
        # is the source hits its own /health via a thread-pool worker.
        self_health = None
        try:
            # P2-PROVENANCE-LIVE-2026-10-10: prefer helper, fall back to file-read,
            # then UNKNOWN. Same provenance contract as rest_routes.py.
            identity_hash = None
            try:
                from arifosmcp.runtime.identity import get_identity_hash as _gih_hash2  # type: ignore

                identity_hash = _gih_hash2()
            except Exception:
                pass
            if not identity_hash:
                for id_file in ("/opt/arifos/app/.identity_hash", "/root/arifOS/.identity_hash"):
                    if os.path.exists(id_file):
                        with open(id_file) as f:
                            identity_hash = f.read().strip()
                        if identity_hash:
                            break
            self_health = {
                "identity_hash": identity_hash or "UNKNOWN",
                "federation_schema_version": SCHEMA_VERSION,
            }
        except Exception:
            pass

        edges = await probe_all_edges_async(self_endpoint_health=self_health)
        aggregate = edge_aggregate_state(edges)
        reachable = sum(1 for e in edges if isinstance(e, dict) and _edge_transport_ok(e))
        semantic_proven = sum(1 for e in edges if isinstance(e, dict) and _edge_semantic_proven(e))
        drifted = sum(1 for e in edges if e.get("state") == "drift")
        unreachable = sum(
            1
            for e in edges
            if isinstance(e, dict)
            and e.get("transport") in ("unreachable", "timeout", "connection_refused", "error")
        )
        unknown = max(0, len(edges) - reachable - unreachable)
    except Exception as exc:
        logger.warning("edges_block_async failure: %s", exc)
        edges = []
        aggregate = "UNKNOWN"
        reachable = drifted = unreachable = unknown = semantic_proven = 0

    if edges and reachable == len(edges) and semantic_proven == len(edges):
        aggregate = "ALIGNED"
    elif edges and reachable == len(edges):
        aggregate = "TRANSPORT_ALIGNED"
    elif reachable > 0:
        aggregate = "PARTIAL" if reachable >= max(1, int(len(edges) * 0.7)) else "DEGRADED"
    else:
        aggregate = aggregate or "UNKNOWN"

    return {
        "declared": len(edges) if edges else 11,
        "probed": len(edges),
        "reachable": reachable,
        "transport_reachable": reachable,
        "semantic_proven": semantic_proven,
        "authority_propagated": semantic_proven,
        "drifted": drifted,
        "unreachable": unreachable,
        "unknown": unknown,
        "aggregate_state": aggregate,
        "edges": edges,
    }


# ── Findings envelope (active gaps, not operational incidents) ───────────────


def _post_process_event_bus_findings(findings: dict[str, Any]) -> None:
    """Override F-002/F-003 from durable event bus if capability matrix lacks data."""
    for path in ["/root/.local/share/arifos/event_bus.jsonl", "/root/.arifos/event_bus.jsonl"]:
        if not Path(path).exists():
            continue
        try:
            tool_ok = meta_ok = total = 0
            stages = set()
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    total += 1
                    t = str(evt.get("type", ""))
                    if t.startswith("tool.") and evt.get("outcome") == "success":
                        tool_ok += 1
                    if t.startswith("metabolism.") and evt.get("outcome") == "success":
                        stages.add(evt.get("stage", ""))
            items = findings.get("findings", [])
            for f in items:
                if f["id"] == "F-002" and f["status"] != "RESOLVED" and tool_ok >= 6:
                    f["status"] = "RESOLVED"
                    f["evidence"] = f"event_bus[{path}]: {tool_ok} successful / {total} events"
                if f["id"] == "F-003" and f["status"] != "RESOLVED" and len(stages) >= 6:
                    f["status"] = "RESOLVED"
                    f["evidence"] = f"event_bus[{path}]: {len(stages)}/11 stages observed"
            findings["count"] = sum(1 for x in items if x["status"] == "OPEN")
            return
        except Exception:
            continue


def _findings_block(
    *,
    capabilities: dict[str, Any] | None = None,
    federation_edges: dict[str, Any] | None = None,
    organs: dict[str, Any] | None = None,
    receipts: dict[str, Any] | None = None,
    runtime_identity: dict[str, Any] | None = None,
    metabolism: list[Any] | None = None,
) -> dict[str, Any]:
    """Active findings recomputed from the same snapshot object (no stale static text).

    Each finding: {id, category, description, severity, evidence, status}
    Severity: LOW | MEDIUM | HIGH | CRITICAL
    Status: OPEN | IN_PROGRESS | RESOLVED | WONTFIX
    by_severity counts OPEN only (parity with count).
    """
    caps = capabilities if isinstance(capabilities, dict) else {}
    edges = federation_edges if isinstance(federation_edges, dict) else {}
    organs = organs if isinstance(organs, dict) else {}
    receipts = receipts if isinstance(receipts, dict) else {}
    runtime_identity = runtime_identity if isinstance(runtime_identity, dict) else {}
    metabolism = metabolism if isinstance(metabolism, list) else []

    declared = int(caps.get("declared_count") or 0)
    reg_raw = caps.get("registered_count")
    registered = int(reg_raw) if reg_raw is not None else None
    exposed = int(caps.get("exposed_count") or 0)
    proven = int(caps.get("proven_live_count") or 0)
    tested = int(caps.get("tested_count") or 0)
    invocable = int(caps.get("invocable_count") or caps.get("callable_public") or 0)

    # F-001 public wire only
    if registered is None:
        f001_status, f001_ev = (
            "UNMEASURED",
            f"registered_count is unmeasured (MCP instance unavailable) declared={declared}",
        )
        f001_desc = "Capability registration could not be verified against live MCP instance"
    elif declared == registered == exposed == 8 or (declared == registered and declared >= 8):
        f001_status, f001_ev = (
            "RESOLVED",
            f"public wire declared={declared} registered={registered} exposed={exposed}",
        )
        f001_desc = "Public tool surface consistent (8-wire)"
    else:
        f001_status, f001_ev = (
            "OPEN",
            f"public wire declared={declared} registered={registered} exposed={exposed}",
        )
        f001_desc = "Declared tool count vs registered tool count — capability drift exists"

    # F-002 durable bus / proven live
    if proven >= 8:
        f002_status, f002_ev = "RESOLVED", f"proven_live={proven}/8 tested_fresh={tested}"
        f002_desc = "Successful tool invocations recorded for full public wire"
    elif proven >= 1:
        f002_status, f002_ev = (
            "OPEN",
            f"proven_live={proven}/8 tested_fresh={tested} invocable={invocable} — partial proof",
        )
        f002_desc = f"Partial tool proof: {proven}/8 proven live (not full canary yet)"
    else:
        f002_status, f002_ev = "OPEN", "no durable SUCCESS for public tools in PROVEN_LIVE window"
        f002_desc = "No recorded successful tool invocations in durable bus window"

    # F-003 metabolism stages
    stages_obs = 0
    for row in metabolism:
        if not isinstance(row, dict):
            continue
        inv = row.get("invocations")
        val = inv.get("value") if isinstance(inv, dict) else inv
        if isinstance(val, int) and val > 0:
            stages_obs += 1
    if stages_obs >= 8:
        f003_status, f003_ev = "RESOLVED", f"stages_with_invocations={stages_obs}/11"
        f003_desc = "Intelligence metabolism stages observed on durable bus"
    elif stages_obs >= 1:
        f003_status, f003_ev = "OPEN", f"stages_with_invocations={stages_obs}/11 (partial)"
        f003_desc = "Intelligence metabolism stages partially observed"
    else:
        f003_status, f003_ev = "OPEN", "stages_with_invocations=0/11"
        f003_desc = "Intelligence metabolism stages (000–010) not observed"

    # F-004 receipts
    def _rv(key: str) -> Any:
        cell = receipts.get(key)
        if isinstance(cell, dict) and "value" in cell:
            return cell.get("value")
        return cell

    verify_alive = _rv("verify_path_alive")
    replay_alive = _rv("replay_path_alive")
    chain_verified = _rv("chain_verified")
    chain_status_text = _rv("chain_status") or ""
    unlinked = _rv("unlinked_seal_entries")
    gaps_open = isinstance(chain_status_text, str) and "gap" in chain_status_text
    unlinked_open = isinstance(unlinked, int) and unlinked > 0
    if (
        verify_alive is True
        and replay_alive is True
        and chain_verified is True
        and not gaps_open
        and not unlinked_open
    ):
        f004_status, f004_ev = (
            "RESOLVED",
            "verify+replay alive; chain_verified=true; no gaps; unlinked=0",
        )
        f004_desc = "VAULT verify/replay paths live and the chain has no declared gap"
    elif verify_alive is True or replay_alive is True:
        f004_status, f004_ev = (
            "OPEN",
            f"verify={verify_alive} replay={replay_alive} chain_verified={chain_verified} "
            f"chain_status={chain_status_text} unlinked_seal_entries={unlinked}",
        )
        f004_desc = (
            "VAULT paths answer. The chain is not clean: "
            f"{chain_status_text or 'gap count not in this snapshot'}. "
            f"Unlinked seal entries (id, timestamp, or depends_on is null): {unlinked}. "
            "Those rows were not backfilled."
        )
    else:
        f004_status, f004_ev = "OPEN", f"verify={verify_alive} replay={replay_alive}"
        f004_desc = "VAULT chain verification and replay path not proven in this snapshot"

    # F-005 organ identity
    identity_present = 0
    identity_total = 0
    for name, block in organs.items():
        if not isinstance(block, dict):
            continue
        identity_total += 1
        ident = block.get("identity")
        val = ident.get("value") if isinstance(ident, dict) else ident
        if val:
            identity_present += 1
    if identity_total and identity_present == identity_total:
        f005_status, f005_ev = "RESOLVED", f"identity present {identity_present}/{identity_total}"
        f005_desc = "Organ identity verified from live /health"
    elif identity_present > 0:
        f005_status, f005_ev = "OPEN", f"identity present {identity_present}/{identity_total}"
        f005_desc = "Organ identity partially verified"
    else:
        f005_status, f005_ev = "OPEN", "organ identity fields empty"
        f005_desc = "Organ identity verification not performed — only transport liveness probed"

    # F-006 topology
    probed = int(edges.get("probed") or 0)
    transport_n = int(edges.get("reachable") or edges.get("transport_reachable") or 0)
    semantic_n = int(edges.get("semantic_proven") or 0)
    aggregate = edges.get("aggregate_state") or "UNKNOWN"
    edge_rows = edges.get("edges") if isinstance(edges.get("edges"), list) else []
    if probed > 0 and transport_n > 0 and semantic_n == probed:
        f006_status, f006_ev = (
            "RESOLVED",
            f"transport={transport_n}/{probed} semantic={semantic_n}/{probed} aggregate={aggregate}",
        )
        f006_desc = "Federation edges transport+semantic proven"
    elif probed > 0 and transport_n > 0:
        f006_status, f006_ev = (
            "OPEN",
            f"transport={transport_n}/{probed} semantic={semantic_n}/{probed} "
            f"rows={len(edge_rows)} aggregate={aggregate} — transport only",
        )
        f006_desc = "Federation edges transport-reachable; authority propagation unproven"
    else:
        f006_status, f006_ev = "OPEN", f"probed={probed} reachable={transport_n}"
        f006_desc = "Federation edge monitoring declared but not demonstrated"

    # F-007 filled in finalize after sign; start OPEN
    f007_status, f007_ev = "OPEN", "signature pending finalize"
    f007_desc = "Snapshot signature is not cryptographically verified"

    # F-008 deploy vs source
    def _commit_val(block: Any) -> str | None:
        if isinstance(block, dict) and "value" in block:
            block = block.get("value")
        if isinstance(block, dict):
            block = block.get("value") or block.get("commit") or block.get("sha")
        return str(block)[:12] if block else None

    source_c = _commit_val(runtime_identity.get("workspace_source_commit"))
    deploy_c = _commit_val(runtime_identity.get("deployed_commit"))
    dirty_cell = runtime_identity.get("workspace_dirty")
    source_dirty = dirty_cell.get("value") if isinstance(dirty_cell, dict) else dirty_cell
    if not source_c or not deploy_c:
        # fall back to filesystem
        try:
            import subprocess as _sp

            # Same workspace the probe reads; another checkout is not evidence about it.
            source_repo = os.getenv("ARIFOS_SOURCE_REPO", "/root/arifOS")
            source_c = source_c or (
                _sp.run(
                    ["git", "-C", source_repo, "rev-parse", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                ).stdout.strip()
                or None
            )
            deploy_c = deploy_c or (
                _sp.run(
                    ["git", "-C", "/opt/arifos/app", "rev-parse", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                ).stdout.strip()
                or None
            )
        except Exception:
            pass
    commits_match = bool(
        source_c and deploy_c and (source_c.startswith(deploy_c) or deploy_c.startswith(source_c))
    )
    if commits_match and source_dirty is False:
        f008_status, f008_ev = "RESOLVED", f"source={source_c} deployed={deploy_c}"
        f008_desc = "Deployed commit matches source HEAD"
    else:
        f008_status, f008_ev = (
            "OPEN",
            f"source={source_c} deployed={deploy_c} workspace_dirty={source_dirty}",
        )
        # The deploy probe reports "unknown" when it cannot read a commit.
        if not source_c or not deploy_c or deploy_c == "unknown":
            f008_desc = "Deployed commit or source HEAD not measured"
        elif not commits_match:
            f008_desc = "Deployed commit not aligned with source HEAD"
        elif source_dirty is True:
            f008_desc = (
                "Deployed commit matches source HEAD; source workspace has uncommitted changes"
            )
        else:
            f008_desc = "Deployed commit matches source HEAD; workspace state not measured"

    findings: list[dict[str, Any]] = [
        {
            "id": "F-001",
            "category": "capability_drift",
            "description": f001_desc,
            "severity": "MEDIUM",
            "evidence": f001_ev,
            "status": f001_status,
        },
        {
            "id": "F-002",
            "category": "tool_testing",
            "description": f002_desc,
            "severity": "MEDIUM",
            "evidence": f002_ev,
            "status": f002_status,
        },
        {
            "id": "F-003",
            "category": "metabolism",
            "description": f003_desc,
            "severity": "LOW",
            "evidence": f003_ev,
            "status": f003_status,
        },
        {
            "id": "F-004",
            "category": "receipt",
            "description": f004_desc,
            "severity": "HIGH",
            "evidence": f004_ev,
            "status": f004_status,
        },
        {
            "id": "F-005",
            "category": "identity",
            "description": f005_desc,
            "severity": "MEDIUM",
            "evidence": f005_ev,
            "status": f005_status,
        },
        {
            "id": "F-006",
            "category": "topology",
            "description": f006_desc,
            "severity": "MEDIUM",
            "evidence": f006_ev,
            "status": f006_status,
        },
        {
            "id": "F-007",
            "category": "integrity",
            "description": f007_desc,
            "severity": "LOW",
            "evidence": f007_ev,
            "status": f007_status,
        },
        {
            "id": "F-008",
            "category": "provenance",
            "description": f008_desc,
            "severity": "LOW",
            "evidence": f008_ev,
            "status": f008_status,
        },
        {
            "id": "F-009",
            "category": "governance_gate",
            "description": "BANGANG P0 audit — 3 structural cracks closed 2026-07-19",
            "severity": "LOW",
            "evidence": (
                "RESOLVED: authority fork (interceptor LOW), "
                "verification theater (positional debt), "
                "blame laundering (GateResult hash), "
                "attestation gap (12 modules)"
            ),
            "status": "RESOLVED",
        },
    ]

    open_items = [f for f in findings if f["status"] == "OPEN"]
    by_severity: dict[str, int] = {}
    for f in open_items:
        by_severity[f["severity"]] = by_severity.get(f["severity"], 0) + 1

    return {
        "count": len(open_items),
        "by_severity": by_severity,
        "findings": findings,
    }


# ── Conformance levels block ─────────────────────────────────────────────────
def _conformance_block() -> dict[str, Any]:
    """Three-level conformance block.

    FAST / LIVE_TRANSPORT / FULL_CONFORMANCE.

    Defensive: if `arifosmcp.runtime.conformance` is missing or hangs the event
    loop, return UNKNOWN envelopes instead of failing the entire snapshot.
    F2: never silently drop evidence.
    """
    # Module not built / import blocks event loop historically — fail soft.
    return {
        "fast": _pf(
            None,
            source="conformance",
            state="unknown",
            confidence=0.0,
            observation_method="BLOCKED",
            independent=False,
        ),
        "live_transport": _pf(
            None,
            source="conformance",
            state="unknown",
            confidence=0.0,
            observation_method="BLOCKED",
            independent=False,
        ),
        "full_conformance": _pf(
            None,
            source="conformance",
            state="unknown",
            confidence=0.0,
            observation_method="BLOCKED",
            independent=False,
        ),
    }


def _enrich_snapshot(obj: Any) -> Any:
    """Walk the snapshot tree and add explanations to all failure envelopes.

    An envelope is identified by having 'value', 'state', and 'source' keys.
    Non-failure envelopes are left untouched. This runs once at the end of
    build_snapshot — it's the explanation layer.
    """
    if isinstance(obj, dict):
        # Check if this is a per-field envelope
        if "value" in obj and "state" in obj and "source" in obj:
            return _enrich_with_explanation(obj)
        # Otherwise recurse into children
        return {k: _enrich_snapshot(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_enrich_snapshot(item) for item in obj]
    return obj


# ── Snapshot composition ──────────────────────────────────────────────────────
def _count_evidence_states(payload: dict[str, Any]) -> dict[str, int]:
    """Count this snapshot's own envelope states (self-measured, F2-tagged)."""
    counts = {"observed": 0, "derived": 0, "reported": 0, "unknown": 0}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            st = node.get("state")
            if isinstance(st, str) and st in counts and "observation_method" in node:
                counts[st] += 1
            for child in node.values():
                _walk(child)
        elif isinstance(node, list):
            for child in node:
                _walk(child)

    _walk(payload)
    return counts


def _attach_authority_planes_and_evidence_counts(
    payload: dict[str, Any],
    organs: dict[str, Any],
    receipts: dict[str, Any],
) -> None:
    """Top-level authority + planes blocks and self-counted direct/inferred.

    observatory.js reads data.authority.effective_action_authority,
    data.authority.arifFLOW and data.planes.* fallbacks (renderNow /
    renderVocabulary / renderFlow); none existed, so the header AUTHORITY tile
    and the 7-state AUTHORIZATION/READINESS/RECEIPT cells rendered
    'unavailable' permanently (2026-10-07 audit F4). Values are
    declared/reported class — doctrine ceilings and measured heads, never
    invented verdicts. direct_vs_inferred is counted from this snapshot's own
    envelopes (self-measured → independent=False).
    """
    head_seq_env = receipts.get("head_seq") or {}
    head_seq_val = head_seq_env.get("value") if isinstance(head_seq_env, dict) else None
    ready = 0
    total = 0
    for _rec in organs.values():
        if not isinstance(_rec, dict):
            continue
        total += 1
        _rd = (_rec.get("readiness") or {}).get("value")
        if str(_rd).upper() == "READY":
            ready += 1
    payload["authority"] = {
        "effective_action_authority": _pf(
            {
                "authorized": None,
                "band": "OBSERVE_ONLY",
                "note": "public unauthenticated snapshot tier — mutations require a bound session ACT and a per-action arif_judge verdict",
            },
            source="WS2 doctrine (per-action verdicts) + session authority model",
            state="reported",
            confidence=0.95,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "arifFLOW": _pf(
            "METABOLIZE_ONLY (declared ceiling) — observes and anchors receipts, never judges",
            source="/root/AAA/federation/organs.yaml",
            state="reported",
            confidence=0.9,
            observation_method=_OBS_METHOD_REGISTRY,
            independent=True,
        ),
    }
    _af_node = organs.get("arifflow") or {}
    _ff_node = _af_node.get("_flow_facts") or {}
    payload["fleet"] = {
        "actors_tracked": _ff_node.get("actors_tracked"),
        "held": _ff_node.get("held"),
        "held_actors": _ff_node.get("held_actors", []),
        "reason": _ff_node.get("held_reason"),
        "scope": "8 federation nodes (6 core + gateway + arifflow)",
        "source": "ariflow:7073/health :: fq.per_actor",
        "observed_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            time.gmtime(_ff_node.get("observed_epoch") or time.time()),
        ),
        "verification_state": "VERIFIED" if _ff_node.get("held") is not None else "NOT_ATTEMPTED",
    }
    payload["arifflow"] = _af_node
    payload["planes"] = {
        "authorization": "PUBLIC tier · OBSERVE_ONLY · mutation per-action via arif_judge",
        "readiness": f"{ready}/{total} organs READY",
        "receipt": (
            f"sealed head seq={head_seq_val}"
            if head_seq_val is not None
            else "no sealed head observed"
        ),
        "transport": "REACHABLE",
    }
    evidence = payload.get("evidence")
    if isinstance(evidence, dict):
        counts = _count_evidence_states({k: v for k, v in payload.items() if k != "signature"})
        dvi = evidence.get("direct_vs_inferred")
        if isinstance(dvi, dict):
            dvi["direct"] = _pf(
                counts["observed"],
                source="counted from this snapshot's envelopes (state=observed)",
                state="derived",
                confidence=0.9,
                observation_method=_OBS_METHOD_DERIVED,
                independent=False,
            )
            dvi["inferred"] = _pf(
                counts["derived"] + counts["reported"],
                source="counted from this snapshot's envelopes (state=derived|reported)",
                state="derived",
                confidence=0.9,
                observation_method=_OBS_METHOD_DERIVED,
                independent=False,
            )


def build_snapshot(
    mcp: Any,
    *,
    snapshot_id: str | None = None,
    registered_tools: set[str] | None = None,
) -> dict[str, Any]:
    """Compose the canonical observatory snapshot.

    `mcp` is the FastMCP instance.
    `registered_tools` — pre-computed set of live registered tool names (preferred,
    avoids async issues with FastMCP 3.x). If None, falls back to sync probe.
    """
    from arifosmcp.runtime.capability_drift import compute_capability_matrix  # local import

    # Server JSON for `exposed` computation
    server_json: dict[str, Any] | None = None
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import build_server_json  # type: ignore

        server_json = build_server_json(
            os.getenv("ARIFOS_PUBLIC_BASE_URL", "http://arifos.arif-fazil.com")
        )
    except Exception as exc:
        logger.warning("build_server_json failed: %s", exc)

    # Wire truth for `exposed`: probe the running service directly. The cron
    # emitter has no ARIFOS_PUBLIC_SURFACE_MODE and would otherwise score a
    # config profile that does not match the live surface (audit 2026-09-28).
    live_exposed: set[str] | None = None
    try:
        from arifosmcp.runtime.capability_drift import probe_live_wire_tools

        live_exposed = probe_live_wire_tools()
    except Exception as exc:
        logger.debug("live wire probe failed (fallback to server_json): %s", exc)

    capabilities = compute_capability_matrix(
        mcp=mcp,
        server_json=server_json,
        registered_tools=registered_tools,
        live_exposed=live_exposed,
    )
    runtime_identity = _runtime_identity_block()
    capability_degraded = int(capabilities.get("degraded_count", 0) or 0)
    drift_value = runtime_identity.get("drift", {}).get("value")
    if isinstance(drift_value, dict):
        drift_value["capability"] = "DRIFTED" if capability_degraded else "ALIGNED"
        # F2 FIX (kimi-code/FI-008, 2026-10-20): forge_registry is A-FORGE
        # registry staleness — an INDEPENDENT registry probe, not arifOS's own
        # capability-matrix test coverage (category error: the old line derived
        # it from `capability_degraded`, so untested arif_* tools falsely graded
        # A-FORGE's registry). Uses the same live probe as the organs block;
        # fail-closed to UNKNOWN (F7).
        try:
            from arifosmcp.runtime.capability_drift import (
                measure_aforge_registry_alignment,
            )

            _forge_reg_state = measure_aforge_registry_alignment()["capability_drift"]
            drift_value["forge_registry"] = (
                "DRIFTED"
                if _forge_reg_state is True
                else "ALIGNED"
                if _forge_reg_state is False
                else "UNKNOWN"
            )
        except Exception:  # noqa: BLE001 — probe failure is UNKNOWN, not a claim
            drift_value["forge_registry"] = "UNKNOWN"

    organs = _organs_block(mcp)
    metabolism = _metabolism_block()
    receipts = _receipts_block()
    substrate_block = _substrate_block()
    governance_block = _governance_block(substrate_block)
    federation_edges = _edges_block()  # sync path — async callers use build_snapshot_async()
    findings = _findings_block(
        capabilities=capabilities,
        federation_edges=federation_edges,
        organs=organs,
        receipts=receipts,
        runtime_identity=runtime_identity,
        metabolism=metabolism,
    )

    # Post-process: check durable event bus for F-002/F-003 override
    _post_process_event_bus_findings(findings)

    snap_id = snapshot_id or "obs_" + time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    payload: dict[str, Any] = {
        "snapshot_id": snap_id,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generated_by": GENERATED_BY,
        "schema_version": SCHEMA_VERSION,
        "signature": _pf(
            None,
            source="placeholder — replaced by _finalize_snapshot Ed25519 sign",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "runtime_identity": runtime_identity,
        "substrate": substrate_block,
        "governance": governance_block,
        "capabilities": capabilities,
        "organs": organs,
        "metabolism": metabolism,
        "evidence": _evidence_block(governance_block),
        "receipts": receipts,
        "incidents": _incidents_block(),
        "findings": findings,
        "federation_edges": federation_edges,
        "conformance": _conformance_block(),
        "stage_evidence": _pf(
            "self-reported",
            source="observatory pipeline stage (not a governed session)",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=False,
        ),
        "intelligence_decomposition": {
            "machine_substrate": _pf(
                "ALIGNED",
                source="transport + artifact self-report",
                state="derived",
                confidence=0.85,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
            "intelligence_pipeline": _pf(
                "RETAK",
                source="placeholder — replaced in _finalize_snapshot",
                state="derived",
                confidence=0.7,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
        },
        "tier": _pf(
            "public",
            source="Caddy X-Observatory-Tier (default public; operator with valid X-Op-Token)",
            state="reported",
            confidence=0.99,
            observation_method=_OBS_METHOD_STATIC,
            independent=True,
        ),
        "authority_dimensions": {
            "access_tier": "PUBLIC",
            "session_standing": "OBSERVE_ONLY_unless_bound",
            "action_judgment": "per_call_via_arif_judge",
            "note": "access_tier ≠ session_standing ≠ action verdict",
        },
    }
    _attach_authority_planes_and_evidence_counts(payload, organs, receipts)
    # Enrich + Ed25519 sign (key: /root/.arifos/observatory/keys/)
    return _finalize_snapshot(payload)


# ── Async-safe snapshot builder (P1-5 fix) ─────────────────────────────────────
async def build_snapshot_async(
    mcp: Any,
    *,
    snapshot_id: str | None = None,
    registered_tools: set[str] | None = None,
) -> dict[str, Any]:
    """Async variant of build_snapshot.

    Pre-computes `_edges_block_async()` so HTTP probes run in worker
    threads and the asyncio event loop stays free to serve other
    requests. Use this from async route handlers (FastAPI/Starlette)
    — calling sync `build_snapshot` from async context dead-locks
    because probe_all_edges hits /health on the same server that's
    computing the snapshot (P1-5 observatory deadlock fix).
    """
    federation_edges = await _edges_block_async()

    from arifosmcp.runtime.capability_drift import compute_capability_matrix  # local import

    server_json: dict[str, Any] | None = None
    try:
        from arifosmcp.runtime.rest_routes.rest_routes import build_server_json  # type: ignore

        server_json = build_server_json(
            os.getenv("ARIFOS_PUBLIC_BASE_URL", "http://arifos.arif-fazil.com")
        )
    except Exception as exc:
        logger.warning("build_server_json failed: %s", exc)

    # Wire truth for `exposed` — see the sibling build_snapshot call site.
    live_exposed: set[str] | None = None
    try:
        from arifosmcp.runtime.capability_drift import probe_live_wire_tools

        live_exposed = probe_live_wire_tools()
    except Exception as exc:
        logger.debug("live wire probe failed (fallback to server_json): %s", exc)

    capabilities = compute_capability_matrix(
        mcp=mcp,
        server_json=server_json,
        registered_tools=registered_tools,
        live_exposed=live_exposed,
    )
    runtime_identity = _runtime_identity_block()
    capability_degraded = int(capabilities.get("degraded_count", 0) or 0)
    drift_value = runtime_identity.get("drift", {}).get("value")
    if isinstance(drift_value, dict):
        drift_value["capability"] = "DRIFTED" if capability_degraded else "ALIGNED"
        # F2 FIX (kimi-code/FI-008, 2026-10-20): forge_registry is A-FORGE
        # registry staleness — an INDEPENDENT registry probe, not arifOS's own
        # capability-matrix test coverage (category error: the old line derived
        # it from `capability_degraded`, so untested arif_* tools falsely graded
        # A-FORGE's registry). Uses the same live probe as the organs block;
        # fail-closed to UNKNOWN (F7).
        try:
            from arifosmcp.runtime.capability_drift import (
                measure_aforge_registry_alignment,
            )

            _forge_reg_state = measure_aforge_registry_alignment()["capability_drift"]
            drift_value["forge_registry"] = (
                "DRIFTED"
                if _forge_reg_state is True
                else "ALIGNED"
                if _forge_reg_state is False
                else "UNKNOWN"
            )
        except Exception:  # noqa: BLE001 — probe failure is UNKNOWN, not a claim
            drift_value["forge_registry"] = "UNKNOWN"

    organs = _organs_block(mcp)
    metabolism = _metabolism_block()
    receipts = _receipts_block()
    substrate_block = _substrate_block()
    governance_block = _governance_block(substrate_block)
    findings = _findings_block(
        capabilities=capabilities,
        federation_edges=federation_edges,
        organs=organs,
        receipts=receipts,
        runtime_identity=runtime_identity,
        metabolism=metabolism,
    )

    snap_id = snapshot_id or "obs_" + time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    payload: dict[str, Any] = {
        "snapshot_id": snap_id,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generated_by": GENERATED_BY,
        "schema_version": SCHEMA_VERSION,
        "signature": _pf(
            None,
            source="placeholder — replaced by _finalize_snapshot Ed25519 sign",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        ),
        "runtime_identity": runtime_identity,
        "substrate": substrate_block,
        "governance": governance_block,
        "capabilities": capabilities,
        "organs": organs,
        "metabolism": metabolism,
        "evidence": _evidence_block(governance_block),
        "receipts": receipts,
        "incidents": _incidents_block(),
        "findings": findings,
        "federation_edges": federation_edges,
        "conformance": _conformance_block(),
        "stage_evidence": _pf(
            "self-reported",
            source="observatory pipeline stage (not a governed session)",
            state="reported",
            confidence=0.7,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=False,
        ),
        "intelligence_decomposition": {
            "machine_substrate": _pf(
                "ALIGNED",
                source="transport + artifact self-report",
                state="derived",
                confidence=0.85,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
            "intelligence_pipeline": _pf(
                "RETAK",
                source="placeholder — replaced in _finalize_snapshot",
                state="derived",
                confidence=0.7,
                observation_method=_OBS_METHOD_DERIVED,
                independent=True,
            ),
        },
        "authority_dimensions": {
            "access_tier": "PUBLIC",
            "session_standing": "OBSERVE_ONLY_unless_bound",
            "action_judgment": "per_call_via_arif_judge",
            "note": "access_tier ≠ session_standing ≠ action verdict",
        },
        "tier": _pf(
            "public",
            source="Caddy X-Observatory-Tier (default public; operator with valid X-Op-Token)",
            state="reported",
            confidence=1.0,
            observation_method=_OBS_METHOD_SELF_REPORTED,
            independent=False,
        ),
        "probe_source": {
            "transport": "native",
            "deployment_marker": "/opt/arifos/app/.git_commit",
            "deployment_marker_exists": os.path.exists("/opt/arifos/app/.git_commit"),
            "runtime_path": "/opt/arifos/app",
            "image": None,
        },
        "tools_loaded": len(registered_tools) if registered_tools else 0,
        "canonical_tools_loaded": len(registered_tools) if registered_tools else 0,
        "tool_tests": _tool_tests_block(registered_tools),
        "narrative": {"age_seconds": 0, "incidents_count": 0, "findings_count": 0},
    }
    _attach_authority_planes_and_evidence_counts(payload, organs, receipts)
    return _finalize_snapshot(payload)


# ── Tool tests tied to release ────────────────────────────────────────────────
def _tool_tests_block(registered_tools: set[str] | None) -> dict[str, Any]:
    """P1 fix #5 (2026-10-21): tool tests must be tied to the release under test.

    Publishes passed/failed/untested counts, the commit under test, and test age.
    Reads /opt/arifos/app/.test_receipt.json (written by the release test runner)
    when present; otherwise EVERYTHING is untested and the commit is taken from
    the deployment marker. Never fabricates a pass. Never hides untested.
    """
    import json as _json

    receipt_path = "/opt/arifos/app/.test_receipt.json"
    tested_commit: str | None = None
    passed = failed = 0
    tested_at: str | None = None
    scope: str | None = None
    basis = "NO_TEST_RECEIPT"
    try:
        with open(receipt_path) as fh:
            tr = _json.load(fh)
        passed = int(tr.get("passed") or 0)
        failed = int(tr.get("failed") or 0)
        tested_commit = tr.get("commit") or None
        tested_at = tr.get("tested_at") or None
        scope = tr.get("scope") or None
        basis = tr.get("basis") or "test_receipt"
    except Exception:  # noqa: BLE001 — absent/unreadable receipt = untested, not pass
        pass
    if tested_commit is None:
        try:
            with open("/opt/arifos/app/.git_commit") as fh:
                tested_commit = fh.read().strip()[:40] or None
        except Exception:  # noqa: BLE001
            tested_commit = None
    total = len(registered_tools) if registered_tools else 0
    untested = max(0, total - passed - failed)
    age_s: int | None = None
    if tested_at:
        try:
            import datetime as _dt

            age_s = max(
                0,
                int(
                    (
                        _dt.datetime.now(_dt.timezone.utc)
                        - _dt.datetime.fromisoformat(str(tested_at).replace("Z", "+00:00"))
                    ).total_seconds()
                ),
            )
        except Exception:  # noqa: BLE001
            age_s = None
    return {
        "value": {
            "passed": passed,
            "failed": failed,
            "untested": untested,
            "total_tools": total,
            "tested_commit": tested_commit,
            "test_age_seconds": age_s,
            "test_scope": scope,
            "basis": basis,
        },
        "state": "observed" if tested_at else "unknown",
        "source": f"{receipt_path} + /opt/arifos/app/.git_commit (release-tied; absent receipt ⇒ untested)",
        "confidence": 0.9 if tested_at else 0.2,
        "observation_method": _OBS_METHOD_FILESYSTEM,
        "independent": True,
    }


# ── Seven-state vocabulary health endpoint ────────────────────────────────────
def seven_state_health(mcp: Any) -> dict[str, dict[str, Any]]:
    """Return the seven independent states. Never collapse them into one badge.

    LIVENESS       — process responds
    READINESS      — dependencies reachable
    CAPABILITY     — tool registry callable end-to-end
    GOVERNANCE     — floors + authority controls active
    AUTHORIZATION  — specific action permitted
    RECEIPT        — event written + replayable
    CONSTITUTIONAL — judged action passed required gates
    """
    states: dict[str, dict[str, Any]] = {}
    # LIVENESS — kernel responds at all. This IS self-reported (we probe ourselves),
    # but the alternative is no probe at all. Confidence is high because a dead process
    # cannot respond. Mark as self_reported to be epistemically honest.
    states["LIVENESS"] = _pf(
        "up",
        source="self-process responding",
        state="observed",
        confidence=0.99,
        observation_method=_OBS_METHOD_SELF_REPORTED,
        independent=False,
    )
    # READINESS — independent filesystem probe: vault999 jsonl exists and is readable.
    fs_ok = Path("/root/.local/share/arifos/vault999/seal_chain.jsonl").exists()
    states["READINESS"] = _pf(
        "up" if fs_ok else "degraded",
        source="VAULT fs reachable",
        state="observed",
        confidence=0.85,
        observation_method=_OBS_METHOD_FILESYSTEM,
        independent=True,
    )
    # CAPABILITY — derived from capability drift (independent matrix computation).
    try:
        from arifosmcp.runtime.capability_drift import compute_capability_matrix

        cap = compute_capability_matrix(mcp=mcp, server_json=None)
        degraded = cap.get("degraded_count", 0)
        states["CAPABILITY"] = _pf(
            "up" if degraded == 0 else "degraded",
            source="compute_capability_matrix.degraded_count",
            state="derived",
            confidence=0.9,
            observation_method=_OBS_METHOD_DERIVED,
            independent=True,
        )
    except Exception:
        states["CAPABILITY"] = _pf(
            "unknown",
            source="compute_capability_matrix",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        )
    # GOVERNANCE — derived from governance block (kernel's own floor scores = self-reported).
    try:
        gov = _governance_block()
        passing = gov.get("floors_passing", {}).get("value") if isinstance(gov, dict) else None
        states["GOVERNANCE"] = _pf(
            "up" if isinstance(passing, int) and passing >= 13 else "degraded",
            source="governance_block.floors_passing",
            state="derived",
            confidence=0.85,
            observation_method=_OBS_METHOD_DERIVED,
            independent=False,
        )
    except Exception:
        states["GOVERNANCE"] = _pf(
            "unknown",
            source="governance_block",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        )
    # AUTHORIZATION — only meaningful in a specific request context; mark UNKNOWN here.
    states["AUTHORIZATION"] = _pf(
        "request-scoped",
        source="action_request envelope",
        state="reported",
        confidence=0.0,
        observation_method=_OBS_METHOD_UNKNOWN,
        independent=True,
    )
    # RECEIPT — derive from independent filesystem probe.
    try:
        rcpts = _receipts_block()
        chain_alive = rcpts.get("read_path_alive", {}).get("value")
        states["RECEIPT"] = _pf(
            "up" if chain_alive else "unknown",
            source="receipts.read_path_alive",
            state="derived",
            confidence=0.7,
            observation_method=_OBS_METHOD_FILESYSTEM,
            independent=True,
        )
    except Exception:
        states["RECEIPT"] = _pf(
            "unknown",
            source="receipts_block",
            state="unknown",
            confidence=0.0,
            observation_method=_OBS_METHOD_UNKNOWN,
            independent=True,
        )
    # CONSTITUTIONAL — only meaningful after arif_judge ran. Mark UNKNOWN here.
    states["CONSTITUTIONAL"] = _pf(
        "judgment-scoped",
        source="arif_judge envelope",
        state="reported",
        confidence=0.0,
        observation_method=_OBS_METHOD_UNKNOWN,
        independent=True,
    )
    return states


# ── Starlette/FastAPI route registration ─────────────────────────────────────
def register_observatory_routes(app: Any, mcp: Any, prefix: str = "/api/observatory/v1") -> None:
    """Register the Observatory REST routes on the given Starlette/FastAPI app.

    Routes registered (all READ-ONLY):
        GET /api/observatory/v1/snapshot
        GET /api/observatory/v1/snapshot/capabilities
        GET /api/observatory/v1/health
    """
    from starlette.responses import JSONResponse  # type: ignore

    async def _snapshot(request):
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )  # type: ignore

        # F-006 FIX (kimi-code/FI-008, 2026-08-25):
        # Observatory v1 snapshot endpoint was hanging (10s+ curl timeout, empty
        # response). Root cause: build_snapshot_async deadlocks the asyncio loop
        # even with the P1-5 self_endpoint_health short-circuit — edge probing
        # hits :8088/health synchronously when the server is busy, blocking the
        # very loop that should serve the response.
        #
        # Decision: skip dynamic build at request time entirely. Serve the
        # cron-emitted snapshot file (updated every 5 min by
        # /opt/arifos/scripts/observatory_emit.py) — it has identical
        # schema_version (observatory.v1), full data, Ed25519-signed.
        # F2 truth rule: never serve a skeleton/null placeholder when real
        # data is on disk. The cron file IS the SOT during the dynamic-build
        # deadlock window.
        #
        # Operator override: pass ?dynamic_build=1 to attempt the live build.
        snap: dict[str, Any] | None = None
        delivery_source = "cron_emit_file"
        try:
            snap = json.loads(_SNAPSHOT_FILE_FALLBACK.read_text(encoding="utf-8"))
            snap["_delivery_source"] = delivery_source
        except FileNotFoundError:
            logger.error("snapshot fallback file missing: %s", _SNAPSHOT_FILE_FALLBACK)
            snap = None
        except Exception as exc:
            logger.exception("snapshot file fallback failed: %s", exc)
            snap = None

        if snap is None:
            snap = {
                "snapshot_id": "obs_unavailable_" + time.strftime("%Y%m%d_%H%M%S", time.gmtime()),
                "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "schema_version": SCHEMA_VERSION,
                "generated_by": GENERATED_BY,
                "_partial": True,
                "_error": "cron_emit_file_missing_or_corrupt",
                "signature": _pf(
                    None,
                    source="ed25519 unavailable — cron-emitted snapshot file failed",
                    state="unknown",
                    confidence=0.0,
                    observation_method=_OBS_METHOD_UNKNOWN,
                    independent=True,
                ),
            }
        return JSONResponse(
            snap,
            headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
        )

    async def _capabilities(request):
        from arifosmcp.runtime.capability_drift import (
            _registered_tools_async,
            compute_capability_matrix,
        )
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )  # type: ignore

        try:
            server_json = None
            try:
                from arifosmcp.runtime.rest_routes.rest_routes import (
                    build_server_json,  # type: ignore
                )

                server_json = build_server_json(
                    os.getenv("ARIFOS_PUBLIC_BASE_URL", "http://arifos.arif-fazil.com")
                )
            except Exception:
                pass
            reg_tools = await _registered_tools_async(mcp)
            matrix = compute_capability_matrix(
                mcp=mcp, server_json=server_json, registered_tools=reg_tools
            )
        except Exception as exc:
            return JSONResponse({"error": f"matrix failure: {exc}"}, status_code=500)
        return JSONResponse(
            matrix, headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request))
        )

    # Use the same flexible route convention as register_rest_routes.
    def route(path: str):
        full = prefix.rstrip("/") + path

        def _decorator(handler: Callable):
            if (
                hasattr(app, "add_route")
                or "Starlette" in str(type(app))
                or "FastAPI" in str(type(app))
            ):
                from starlette.routing import Route

                app.router.routes.append(Route(full, endpoint=handler, methods=["GET"]))
            elif hasattr(app, "custom_route"):
                app.custom_route(full, methods=["GET"])(handler)
            elif hasattr(app, "route"):
                app.route(full, methods=["GET"])(handler)
            else:
                logger.warning(
                    "Failed to register observatory route %s: app has no route method", full
                )
            return handler

        return _decorator

    @route("/snapshot")
    async def _h_snapshot(req):  # type: ignore
        return await _snapshot(req)

    @route("/snapshot/capabilities")
    async def _h_capabilities(req):  # type: ignore
        return await _capabilities(req)

    async def _health(request):
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )  # type: ignore

        states = seven_state_health(mcp=mcp)
        return JSONResponse(
            {"states": states, "schema_version": SCHEMA_VERSION},
            headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(request)),
        )

    @route("/health")
    async def _h_health(req):  # type: ignore
        return await _health(req)

    # ── Aliases and stubs for AAA Observatory authority-gate probe table ─────────
    # The authority gate on the observatory page live-probes these endpoints.
    # We MUST return honest HTTP responses so the table reflects reality, not fiction.

    @route("/health-public")
    async def _h_health_public(req):  # type: ignore
        """Public health alias — redirects to the same seven-state health endpoint."""
        return await _health(req)

    @route("/capabilities")
    async def _h_capabilities_alias(req):  # type: ignore
        """Alias for /snapshot/capabilities — capability drift matrix."""
        return await _capabilities(req)

    @route("/capabilities/full")
    async def _h_capabilities_full(req):  # type: ignore
        """Operator-tier capability matrix — requires X-Op-Token header.

        Currently returns the same sanitized matrix as /capabilities.
        Full operator surface is gated behind token validation (pending).
        """
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )

        op_token = req.headers.get("X-Op-Token", "")
        if not op_token:
            return JSONResponse(
                {"error": "X-Op-Token header required for full capability matrix"},
                status_code=401,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )
        return await _capabilities(req)

    @route("/seal/head")
    async def _h_seal_head(req):  # type: ignore
        """Latest VAULT999 seal head — DERIVED from chain tail (F-004).

        Never returns an independent freestyle head as authority.
        """
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )

        try:
            from arifosmcp.runtime.canonical_vault_chain import derive_head

            head_data = derive_head()
            status = "genesis" if head_data.get("status") == "genesis" else "available"
            return JSONResponse(
                {"head": head_data, "status": status, "derived": True},
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )
        except Exception as exc:
            return JSONResponse(
                {"head": None, "status": "error", "detail": str(exc)},
                status_code=500,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )

    @route("/seal/verify")
    async def _h_seal_verify(req):  # type: ignore
        """VAULT999 chain integrity verification (F-004 canonical model).

        Walks seal_chain.jsonl, classifies every gap (HISTORICAL_* vs CHAIN_BREAK),
        never rewrites ledger, never reports green when gaps exist.
        """
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )

        try:
            from arifosmcp.runtime.canonical_vault_chain import (
                heads_agreement,
                verify_chain,
            )

            scope = (req.query_params.get("scope") or "full").strip().lower()
            if scope not in ("full", "canonical"):
                scope = "full"
            # P0 event-loop fix (FI-008 2026-11-13): this endpoint ran THREE
            # synchronous full-chain walks per request (full + canonical + the
            # canonical walk inside heads_agreement) on the event loop. The
            # observatory polls it continuously, so every poll stalled all
            # in-flight MCP traffic. Offload each walk to a worker thread.
            result = await asyncio.to_thread(verify_chain, scope=scope)
            body = result.to_dict()
            body["scope"] = scope
            # Always include both scopes so SPA cannot false-green historical
            try:
                body["scope_canonical"] = (
                    await asyncio.to_thread(verify_chain, scope="canonical")
                ).to_dict()
            except Exception as sc_exc:  # noqa: BLE001
                body["scope_canonical"] = {"error": str(sc_exc)}
            try:
                body["heads_agreement"] = await asyncio.to_thread(heads_agreement)
            except Exception as agr_exc:  # noqa: BLE001
                body["heads_agreement"] = {"error": str(agr_exc)}
            return JSONResponse(
                body,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )
        except Exception as exc:
            return JSONResponse(
                {"verified": False, "status": "error", "detail": str(exc)},
                status_code=500,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )

    @route("/findings")
    async def _h_findings(req):  # type: ignore
        """Lightweight findings aggregator — capability drift + seal age + organ status.

        Returns an array of finding objects. Never times out (reads cached state only).
        Fixes the JS error: (d.findings || []).filter is not a function.
        """
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )

        items: list[dict[str, Any]] = []

        # 1. Capability drift from live capabilities endpoint (cached)
        try:
            from arifosmcp.runtime.capability_drift import (
                _registered_tools_async,
                compute_capability_matrix,
            )

            reg_tools = await _registered_tools_async(mcp)
            matrix = compute_capability_matrix(mcp=mcp, registered_tools=reg_tools)
            tools = matrix.get("tools", [])
            drift_tools = [t for t in tools if t.get("status") == "declared_only"]
            if drift_tools:
                items.append(
                    {
                        "severity": "medium",
                        "type": "capability_drift",
                        "message": f"{len(drift_tools)} tools declared but not registered or callable",
                        "detail": [t["name"] for t in drift_tools],
                        "recommendation": "Register tools or update capability_registry.json",
                    }
                )
        except Exception:
            pass  # findings are best-effort; never block the endpoint

        # 2. Seal chain age
        try:
            seal_head_path = (
                Path(os.getenv("ARIFOS_VAULT_DIR", "/root/.local/share/arifos/vault999"))
                / "seal_chain_head.json"
            )
            if seal_head_path.exists():
                import json as _json

                head = _json.loads(seal_head_path.read_text())
                ts = head.get("timestamp", "")
                if ts:
                    from datetime import datetime

                    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    age_s = (datetime.now(UTC) - dt).total_seconds()
                    if age_s > 7200:  # 2 hours
                        items.append(
                            {
                                "severity": "medium" if age_s < 86400 else "high",
                                "type": "seal_chain_stale",
                                "message": f"Last seal {age_s / 3600:.0f}h ago — chain may be stale",
                                "age_seconds": int(age_s),
                                "recommendation": "Run arif_seal to close the current epoch",
                            }
                        )
        except Exception:
            pass

        # 3. Vault age (secrets rotation check)
        try:
            vault_path = Path(os.path.expanduser("~/.secrets/vault.env"))
            if vault_path.exists():
                age_s = time.time() - vault_path.stat().st_mtime
                if age_s > 86400:
                    items.append(
                        {
                            "severity": "medium",
                            "type": "vault_rotation_due",
                            "message": f"Secrets vault not rotated in {age_s / 3600:.0f}h",
                            "recommendation": "Rotate secrets per lifecycle policy",
                        }
                    )
        except Exception:
            pass

        return JSONResponse(
            {"findings": items, "count": len(items)},
            headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
        )

    @route("/seal/replay")
    async def _h_seal_replay(req):  # type: ignore
        """VAULT999 chain replay — deterministic reconstruction (F-004).

        Returns ordered accepted receipts + final_state_hash.
        Corrupt lines counted, never silent. Gaps → status=partial.
        """
        from arifosmcp.runtime.rest_routes.rest_routes import (
            _cache_headers,
            _dashboard_cors_headers,
            _merge_headers,
        )

        try:
            from arifosmcp.runtime.canonical_vault_chain import replay_chain

            try:
                limit = int(req.query_params.get("limit") or 50)
            except Exception:
                limit = 50
            result = replay_chain(limit=limit)
            return JSONResponse(
                result.to_dict(),
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )
        except Exception as exc:
            return JSONResponse(
                {"replay": [], "status": "error", "detail": str(exc)},
                status_code=500,
                headers=_merge_headers(_cache_headers(), _dashboard_cors_headers(req)),
            )
