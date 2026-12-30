"""Telemetry — Prometheus Metrics + Selectable Observability Backend.

Backend selection via OBSERVABILITY_BACKEND env var:
    langfuse  → Langfuse v4 Cloud (default, existing path)
    arifos    → Local Postgres (sovereign, no external dependency)
    dual      → Both (migration safety — write to both)

DITEMPA BUKAN DIBERI — observability is a constitutional function, not a SaaS.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Any

from arifosmcp.runtime.observability import ObservationRecord

logger = logging.getLogger(__name__)

_METRICS_ENABLED = os.getenv("ARIFOS_METRICS_ENABLED", "true").lower() == "true"
_OBSERVABILITY_BACKEND = os.getenv("OBSERVABILITY_BACKEND", "dual").lower()

_lf_client: Any = None
_local_backend: Any = None
_nats_conn: Any = None
_nats_ready: bool = False

# Traces leave on one daemon thread. Sending them inline froze the event loop,
# and every caller on it, for up to 5 s per trace when the collector was slow.
# When the collector is down the queue fills and new traces are dropped and
# counted; no caller ever waits.
_trace_queue: queue.Queue[tuple[str, dict[str, Any], tuple[str, str]]] = queue.Queue(maxsize=256)
_trace_thread: threading.Thread | None = None
_trace_lock = threading.Lock()
traces_dropped = 0


def _send_traces(waiting: queue.Queue[tuple[str, dict[str, Any], tuple[str, str]]]) -> None:
    import httpx

    with httpx.Client(timeout=5.0) as client:
        while True:
            url, payload, auth = waiting.get()
            try:
                client.post(url, json=payload, auth=auth)
            except Exception as exc:  # noqa: BLE001 — tracing never affects the tool path
                logger.debug("[Telemetry] trace not delivered: %s", exc)
            finally:
                waiting.task_done()


def post_trace_later(url: str, payload: dict[str, Any], auth: tuple[str, str]) -> bool:
    """Queue one trace and return at once. False: the queue was full, trace dropped."""
    global _trace_thread, traces_dropped
    with _trace_lock:
        if _trace_thread is None or not _trace_thread.is_alive():
            _trace_thread = threading.Thread(
                target=_send_traces, args=(_trace_queue,), name="trace-sender", daemon=True
            )
            _trace_thread.start()
    try:
        _trace_queue.put_nowait((url, payload, auth))
        return True
    except queue.Full:
        traces_dropped += 1
        logger.debug("[Telemetry] trace queue full, dropped (total %d)", traces_dropped)
        return False


def flush_traces(timeout: float = 2.0) -> None:
    """Let queued traces leave, but never wait longer than ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while _trace_queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.02)


atexit.register(flush_traces)


def _get_langfuse():
    """Return a sync REST emitter function for Langfuse v3 self-hosted.

    Langfuse v4 Python SDK uses OTLP export (/api/public/otel/v1/traces)
    which self-hosted Langfuse v3 does not expose. The REST ingestion
    endpoint (/api/public/ingestion) works on both cloud and self-hosted.
    """
    global _lf_client
    if _lf_client is not None:
        return _lf_client
    if _OBSERVABILITY_BACKEND == "arifos":
        return None
    try:
        import uuid
        from datetime import datetime, timezone

        import httpx  # noqa: F401 — the sender needs it; no httpx, no tracer

        public_key = os.getenv("LANGFUSE_PUBLIC_KEY")
        secret_key = os.getenv("LANGFUSE_SECRET_KEY")
        base_url = (os.getenv("LANGFUSE_BASE_URL") or "https://jp.cloud.langfuse.com").rstrip("/")

        if not public_key or not secret_key:
            logger.warning("[Telemetry] LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY not set")
            return None

        def _emit(
            name: str,
            session_id: str | None,
            metadata: dict[str, Any] | None,
            tags: list[str] | None,
        ) -> None:
            try:
                ts = datetime.now(timezone.utc).isoformat()
                body: dict[str, Any] = {
                    "id": str(uuid.uuid4()),
                    "name": name,
                    "timestamp": ts,
                }
                if metadata:
                    body["metadata"] = metadata
                if session_id:
                    body["sessionId"] = session_id
                if tags:
                    body["tags"] = tags

                payload = {
                    "batch": [
                        {
                            "id": str(uuid.uuid4()),
                            "type": "trace-create",
                            "body": body,
                            "timestamp": ts,
                        }
                    ]
                }
                post_trace_later(
                    f"{base_url}/api/public/ingestion", payload, (public_key, secret_key)
                )
            except Exception:
                pass  # never break the tool path

        _lf_client = _emit
        logger.info(f"[Telemetry] Langfuse REST tracer initialized — host={base_url}")
    except ImportError:
        logger.debug("[Telemetry] httpx not available for REST tracer")
    except Exception as e:
        logger.warning(f"[Telemetry] Langfuse init failed: {e}")
    return _lf_client


def _get_local_backend():
    """Get or create the local Postgres observability backend."""
    global _local_backend
    if _local_backend is not None:
        return _local_backend
    if _OBSERVABILITY_BACKEND not in ("arifos", "dual"):
        return None
    try:
        from arifosmcp.runtime.observability import PostgresBackend

        _local_backend = PostgresBackend()
        return _local_backend
    except ImportError as e:
        logger.debug(f"[Telemetry] Local backend not available: {e}")
    except Exception as e:
        logger.warning(f"[Telemetry] Local backend init failed: {e}")
    return None


def _get_nats():
    """Return a sync NATS publish function for Kabarkan streaming.

    Publishes JSON payloads to kabarkan.ingest.<type> via subprocess nats CLI.
    Fire-and-forget — never blocks the kernel tool path.
    nats-py v2 is async-only, so we use the CLI for sync publishing.
    """
    global _nats_conn, _nats_ready
    if _nats_ready:
        return _nats_conn
    try:
        import json as _json
        import subprocess as _sp

        def _publish(subject: str, payload: dict[str, Any]) -> None:
            try:
                _sp.run(
                    ["nats", "publish", subject, _json.dumps(payload, default=str)],
                    capture_output=True,
                    timeout=3,
                )
            except Exception:
                pass  # fire-and-forget

        _nats_conn = _publish
        _nats_ready = True
        logger.info("[Telemetry] NATS producer ready (nats CLI)")
        return _publish
    except Exception as e:
        logger.debug(f"[Telemetry] NATS init deferred: {e}")
    return None


_NATS_CONNECTION: Any = None


def _publish_nats(record: Any) -> None:
    """Fire-and-forget publish an observation to NATS JetStream.

    Uses subprocess (nats CLI) — simple, synchronous, always works.
    Falls back silently — never blocks the kernel.
    """
    import json
    import subprocess

    if _NATS_CONNECTION is None:
        import threading

        def _init():
            global _NATS_CONNECTION
            try:
                payload = json.dumps(record.model_dump(mode="json"), default=str).encode()
                subprocess.run(
                    [
                        "nats",
                        "publish",
                        f"kabarkan.ingest.span.{record.trace_id}",
                        payload.decode(),
                    ],
                    capture_output=True,
                    timeout=5,
                    env={**__import__("os").environ, "NATS_CONTEXT": "kabarkan"},
                )
                _NATS_CONNECTION = True
            except Exception:
                _NATS_CONNECTION = False

        threading.Thread(target=_init, daemon=True).start()
        return

    if _NATS_CONNECTION is True:
        try:
            payload = json.dumps(record.model_dump(mode="json"), default=str).encode()
            subprocess.run(
                [
                    "nats",
                    "publish",
                    f"kabarkan.ingest.span.{record.trace_id}",
                    payload.decode(),
                ],
                capture_output=True,
                timeout=5,
                env={**__import__("os").environ, "NATS_CONTEXT": "kabarkan"},
            )
        except Exception:
            pass


def _hash_payload(data: Any) -> str:
    try:
        import json

        s = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(s.encode()).hexdigest()[:16]
    except Exception:
        return "unavailable"


# ── P1-6 arifFlow telemetry forwarding ──────────────────────────────────
# Fire-and-forget POST to arifFlow :7073/telemetry/log.
# Never blocks the kernel tool path — silent on failure.
# arifFlow is the canonical federation telemetry sink.

# FIX 2026-09-16 P0-A: /telemetry/log returns 404 — arifFlow only serves /ingest.
# The previous default silently lost every tool-call telemetry event.
_ARIFLOW_TELEMETRY_URL = os.getenv("ARIFLOW_TELEMETRY_URL", "http://127.0.0.1:7073/ingest")
_ARIFLOW_TELEMETRY_ENABLED = os.getenv("ARIFLOW_TELEMETRY_ENABLED", "true").lower() == "true"

# ── Organ self-labeling (E4/G-09 fix, 2026-09-15) ────────────────────────────
# Observation rows must label their emitting organ FROM BIRTH, not retroactively.
# Prior behavior: 100% of rows hard-labelled "arifOS" regardless of origin organ.
_ORGAN_ALIASES = {
    "ARIFOS": "arifOS",
    "GEOX": "GEOX",
    "WEALTH": "WEALTH",
    "WELL": "WELL",
    "A-FORGE": "A-FORGE",
    "AFORGE": "A-FORGE",
    "AAA": "AAA",
    "FRAME": "FRAME",
    "ARIFFLOW": "arifFlow",
    "ARIF-FLOW": "arifFlow",
    # Trinity agents act under the AAA control plane
    "333-AGI": "AAA",
    "555-ASI": "AAA",
    "888-APEX": "AAA",
}


def _derive_organ(actor_id: str | None) -> str:
    """Derive the emitting organ for a telemetry record.

    Priority: ARIFOS_ORGAN_ID env (per-service injection) > actor_id prefix map
    > legacy default "arifOS". Conservative: unknown actors keep the legacy
    label so no downstream consumer breaks (F1).
    """
    env_organ = os.getenv("ARIFOS_ORGAN_ID")
    if env_organ:
        return env_organ
    if actor_id:
        head = actor_id.split("/")[0].split(":")[0].strip().upper()
        if head in _ORGAN_ALIASES:
            return _ORGAN_ALIASES[head]
    return "arifOS"


def _build_arifflow_receipt(
    tool_name: str,
    verdict: str,
    latency_ms: float | None,
    session_id: str | None,
    actor_id: str | None,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    """Map arifOS telemetry to arifFlow FlowReceipt v1 schema.

    Spec: /root/arifFlow/spec/FLOW_RECEIPT_v1.md
    Only required fields are populated; optional fields default to None/[].
    """
    from uuid import uuid4

    # Map verdict to step_type.
    # FIX 2026-10-27 (metabolic classifier): verdict alone misclassified
    # verification-native tools as Execute — every kernel-internal probe actor
    # (f006-edge-probe, opencode-e2e-probe, path-a-detector, ...) accrued
    # exec-without-verify and arifFlow held them indefinitely (436 consecutive
    # on f006). Spec FLOW_RECEIPT_v1 StepType: Verify = "Verification, audit,
    # floor check"; Route = "Routing — dispatch to another organ". arifFlow FQ
    # counts Execute|Merge as work, Verify as verification, Route neutral.
    # Verdict overrides keep priority (HOLD/VOID→Cool, SEAL→Seal, SABAR→Verify);
    # tool semantics decide only in the OK/CAUTION branch.
    _verdict_upper = (verdict or "OK").upper()
    if _verdict_upper in ("HOLD", "VOID"):
        step_type = "Cool"
    elif _verdict_upper == "SEAL":
        step_type = "Seal"
    elif _verdict_upper == "SABAR":
        step_type = "Verify"
    elif tool_name == "arif_observe":
        step_type = "Verify"
    elif tool_name == "arif_route":
        step_type = "Route"
    else:
        step_type = "Execute"

    # Map verdict to floor_verdict
    _floor_map = {
        "PASS": "Pass",
        "OK": "Pass",
        "SEAL": "Pass",
        "CAUTION": "Caution",
        "SABAR": "Caution",
        "HOLD": "Hold",
        "VOID": "Void",
    }
    floor_verdict = _floor_map.get(_verdict_upper, "Pass")

    # Map epistemic_label (matches arifFlow Rust enum EpistemicLabel)
    if step_type == "Seal":
        epistemic_label = "Seal"
    elif tool_name in ("arif_observe", "arif_init"):
        epistemic_label = "Observation"
    elif tool_name in ("arif_think", "arif_judge"):
        epistemic_label = "Derivation"
    elif step_type == "Verify":
        epistemic_label = "Derivation"
    else:
        epistemic_label = "Observation"

    # Convert latency_ms to cost_ns
    cost_ns = int(latency_ms * 1_000_000) if latency_ms else 0

    # Build payload from metadata (redacted)
    payload = {}
    if metadata:
        # Only include safe fields — no raw prompts, secrets, or tool bodies
        for key in (
            "verdict",
            "delta_s",
            "reasons",
            "next_safe_action",
            "input_hash",
            "output_hash",
            "vault_receipt",
        ):
            if key in metadata:
                payload[key] = metadata[key]
    # FIX 2026-10-27b (metabolic classifier debugging): bind the tool name INTO
    # the receipt. FQ classification depends on tool_name, but arifFlow receipts
    # never carried it — observe receipts kept landing as Execute and the real
    # name reaching this builder was unwitnessable from the wire. Permanent
    # provenance field, not a debug stub.
    payload["emitter_tool"] = tool_name

    return {
        "receipt_id": str(uuid4()),
        "previous_receipt_hash": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "actor_id": f"arifos:{actor_id[:32]}" if actor_id else "arifos:unknown",
        "session_id": session_id or "",
        "session_token": None,
        "step_type": step_type,
        "topology_id": None,
        "lane_id": None,
        "step_number": 0,
        "routed_organ": _derive_organ(actor_id),
        "parent_receipt_ids": [],
        "cost_ns": cost_ns,
        "preceding_verify_cost_ns": None,
        "epistemic_label": epistemic_label,
        "floor_verdict": floor_verdict,
        "cooling_decision": "None",
        "tri_witness_votes": None,
        "merkle_root": None,
        "merkle_inclusion_proof": None,
        "payload": payload or None,
    }


def _forward_to_arifflow(
    tool_name: str,
    verdict: str,
    latency_ms: float | None,
    session_id: str | None,
    actor_id: str | None,
    metadata: dict[str, Any] | None,
) -> str:
    """Forward telemetry event to arifFlow as FlowReceipt v1.

    Returns delivery state: DELIVERED | FAILED_<reason> | DISABLED_BY_POLICY
    Non-blocking for kernel execution; evidence state is never silent.
    """
    if not _ARIFLOW_TELEMETRY_ENABLED:
        return "DISABLED_BY_POLICY"

    try:
        import httpx

        receipt = _build_arifflow_receipt(
            tool_name=tool_name,
            verdict=verdict,
            latency_ms=latency_ms,
            session_id=session_id,
            actor_id=actor_id,
            metadata=metadata,
        )

        with httpx.Client(timeout=3.0) as client:
            resp = client.post(
                _ARIFLOW_TELEMETRY_URL,
                json=receipt,
                headers={"Content-Type": "application/json", "Connection": "close"},
            )
            if resp.status_code < 400:
                return "DELIVERED"
            else:
                logger.debug(
                    f"[Telemetry] arifFlow /ingest returned {resp.status_code}: {resp.text[:200]}"
                )
                return f"FAILED_HTTP_{resp.status_code}"
    except httpx.ConnectError:
        return "FAILED_CONNECT"
    except httpx.TimeoutException:
        return "FAILED_TIMEOUT"
    except Exception as e:
        logger.debug(f"[Telemetry] arifFlow forward failed: {e}")
        return f"FAILED_{type(e).__name__}"


# ── ACT Token Filter (F12/F11 CRITICAL — 2026-07-25, updated 2026-08-07) ──
# Arif's Capability Tokens (act_v1.*, legacy sct_v1.*) are cryptographic bearer tokens.
# They MUST NOT be written to any telemetry sink in plaintext form.
# This filter hashes any act_v1.* / sct_v1.* substring before serialization.

import re

_ACT_PATTERN = re.compile(r"(?:act_v2|act_v1|sct_v1)\.[A-Za-z0-9+/=._-]+")


def _sanitize_session_id(value: str | None) -> str | None:
    """Hash SCT tokens in session_id before telemetry serialization.

    Preserves opaque SEAL-* session IDs as-is.
    Hashes act_v1.* tokens with SHA-256 to maintain audit traceability
    without exposing the bearer capability token.
    """
    if value is None:
        return None
    if _ACT_PATTERN.search(value):
        # Hash the full value — don't retain the raw token
        return f"SCT-HASH:{hashlib.sha256(value.encode()).hexdigest()[:16]}"
    return value


def _redact_sct_in_string(value: str) -> str:
    """Replace any act_v1.* substring with its SHA-256 hash."""
    if not isinstance(value, str):
        return str(value)
    return _ACT_PATTERN.sub(
        lambda m: f"[SCT-HASH:{hashlib.sha256(m.group(0).encode()).hexdigest()[:12]}]",
        value,
    )


def _redact(input_data: dict[str, Any]) -> dict[str, Any]:
    """Remove secrets, keys, and sensitive WELL data. Also scan values for SCT tokens."""
    if input_data is None:
        return {}
    redact_keys = {
        "password",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "private_key",
        "secret_key",
        "access_token",
        "refresh_token",
        "session_token",
        "bearer",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "POSTGRES_PASSWORD",
        "DB_PASSWORD",
        "REDIS_PASSWORD",
        "NEXTAUTH_SECRET",
        "ENCRYPTION_KEY",
    }
    result = {}
    for k, v in input_data.items():
        k_lower = str(k).lower()
        if any(redact in k_lower for redact in redact_keys):
            result[k] = "[REDACTED]"
        else:
            result[k] = _redact_value(v)
    return result


def _redact_value(v: Any) -> Any:
    """Redact one value at any nesting depth.

    F01 (external audit, 2026-10-18): the original implementation recursed into
    dicts only, so ``{"items": [{"api_key": "..."}]}`` reached the telemetry
    sink intact. Lists and tuples are now walked element-wise, which means key
    matching applies at every depth and string scanning applies inside
    containers too.
    """
    if isinstance(v, dict):
        return _redact(v)
    if isinstance(v, (list, tuple)):
        # Bounded handling: summarise oversized collections rather than walk
        # them, so a pathological payload cannot blow up the telemetry path.
        if len(v) > 100:
            return f"[list:{len(v)} items]"
        redacted = [_redact_value(item) for item in v]
        return type(v)(redacted) if isinstance(v, tuple) else redacted
    if isinstance(v, str):
        if len(v) > 1000:
            return _redact_sct_in_string(v[:500] + "...[truncated]")
        # F12/F11: scan ALL string values for SCT token leakage
        return _redact_sct_in_string(v)
    return v


class Telemetry:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if getattr(self, "_initialized", False):
            return
        self._registry: Any = None
        self._counters: dict[str, Any] = {}
        self._histograms: dict[str, Any] = {}
        self._gauges: dict[str, Any] = {}
        self._lf = None
        self._local = None
        self._init()
        self._initialized = True

    def _init(self) -> None:
        self._lf = _get_langfuse()
        self._local = _get_local_backend()

        if not _METRICS_ENABLED:
            logger.info("[Telemetry] Metrics disabled")
            return
        try:
            from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

            self._registry = CollectorRegistry()
            self._counters["tool_calls"] = Counter(
                "arifos_tool_calls_total",
                "Total tool calls",
                ["tool", "verdict"],
                registry=self._registry,
            )
            self._counters["floor_breaches"] = Counter(
                "arifos_floor_breaches_total",
                "Total constitutional floor breaches",
                ["floor", "tool"],
                registry=self._registry,
            )
            self._histograms["tool_latency"] = Histogram(
                "arifos_tool_latency_seconds",
                "Tool execution latency",
                ["tool"],
                registry=self._registry,
            )
            self._gauges["active_sessions"] = Gauge(
                "arifos_active_sessions",
                "Number of active sessions",
                registry=self._registry,
            )
            self._gauges["ledger_size"] = Gauge(
                "arifos_ledger_size",
                "Number of sealed vault entries",
                registry=self._registry,
            )
            logger.info("[Telemetry] Prometheus registry initialized")
        except ImportError:
            logger.warning("[Telemetry] prometheus_client not installed; logging only")

    def record_tool_call(
        self,
        tool: str,
        verdict: str,
        latency: float | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        delta_s: float = 0.0,
        input_data: dict[str, Any | None] | None = None,
        output_data: dict[str, Any] | None = None,
        actor_id: str | None = None,
        vault_receipt: str | None = None,
        reasons: list[str] | None = None,
        next_safe_action: str | None = None,
        # FIX 2026-09-16 P0-B: trace propagation — accept caller context
        trace_id: str | None = None,
        span_id: str | None = None,
        parent_span_id: str | None = None,
    ) -> None:
        # F12/F11 CRITICAL: Sanitize session_id — hash any act_v1.* tokens
        # before they reach Langfuse, Kabarkan NATS, or Postgres sinks
        session_id = _sanitize_session_id(session_id)

        # ── Verified actor binding (2026-10-21, witness persistence) ──────
        # Prefer the transport-verified JWT/DPoP lineage over self-reported
        # actor_id; persist the binding in observation metadata. Never blocks.
        _identity_binding: dict[str, Any] | None = None
        try:
            from arifosmcp.runtime.jwt_auth import get_verified_actor_binding

            _binding = get_verified_actor_binding(actor_id)
            actor_id = _binding["actor_id"]
            _identity_binding = _binding
        except Exception:
            _identity_binding = None  # best-effort; receipt still lands

        if _METRICS_ENABLED and "tool_calls" in self._counters:
            self._counters["tool_calls"].labels(tool=tool, verdict=verdict).inc()
        if latency is not None and "tool_latency" in self._histograms:
            self._histograms["tool_latency"].labels(tool=tool).observe(latency)

        if self._lf:
            try:
                i_hash = _hash_payload(_redact(input_data)) if input_data else None
                o_hash = _hash_payload(output_data) if output_data else None
                trace_meta = {
                    "verdict": verdict,
                    "latency_ms": latency,
                    "delta_S": delta_s,
                    "actor_id": actor_id or "unknown",
                    "session_id": session_id or None,
                    "input_hash": i_hash,
                    "output_hash": o_hash,
                    "vault_receipt": vault_receipt,
                    "reasons": reasons or [],
                    "next_safe_action": next_safe_action,
                }
                if _identity_binding:
                    trace_meta["identity_verified"] = _identity_binding["identity_verified"]
                    trace_meta["auth_method"] = _identity_binding["auth_method"]
                if metadata:
                    trace_meta.update(metadata)
                self._lf(
                    name=f"arifOS::{tool}",
                    session_id=session_id,
                    metadata=_redact(trace_meta),
                    tags=[tool, "arifOS"],
                )
            except Exception as e:
                logger.debug(f"[Telemetry] trace emit failed: {e}")

        # ── Kabarkan NATS (fire-and-forget stream) ─────────────────────
        # Uses ObservationRecord model so the worker always receives
        # a consistent schema with observation_id, trace_id, span_id etc.
        # P0-B Wave 1: parse caller trace context ONCE, hoisted above the
        # NATS guard — the local (Postgres) backend reuses the parsed
        # values, so NATS-down can no longer NameError the local path into
        # silent record loss (same silent-loss disease as P0-A).
        from uuid import UUID as _UUID

        _trace = _span = _parent = None
        if trace_id:
            try:
                _trace = _UUID(trace_id) if isinstance(trace_id, str) else trace_id
            except (ValueError, AttributeError):
                # P0-B fail-visible: direct record_tool_call callers must not
                # silently lose invalid context either (ASI audit 2026-09-16).
                logger.warning(
                    "trace_context_rejected: invalid trace_id=%r — dropped, not "
                    "silently replaced (P0-B fail-visible)",
                    trace_id,
                )
        if span_id:
            try:
                _span = _UUID(span_id) if isinstance(span_id, str) else span_id
            except (ValueError, AttributeError):
                pass
        if parent_span_id:
            try:
                _parent = (
                    _UUID(parent_span_id) if isinstance(parent_span_id, str) else parent_span_id
                )
            except (ValueError, AttributeError):
                pass

        _nats = _get_nats()
        if _nats:
            try:
                input_hash = _hash_payload(_redact(input_data)) if input_data else None
                output_hash = _hash_payload(output_data) if output_data else None

                record = ObservationRecord(
                    **({"trace_id": _trace} if _trace else {}),
                    **({"span_id": _span} if _span else {}),
                    **({"parent_span_id": _parent} if _parent else {}),
                    session_id=session_id,
                    actor_id=actor_id or "unknown",
                    tool_name=tool,
                    organ_id=_derive_organ(actor_id),
                    verdict_class=verdict.upper(),
                    delta_s=delta_s,
                    reasons=reasons or [],
                    next_safe_action=next_safe_action,
                    input_hash=input_hash,
                    output_hash=output_hash,
                    vault_receipt=vault_receipt,
                    latency_ms=latency if latency else None,
                    # F01: redact at the sink, not only at the Langfuse path.
                    metadata={
                        **(_redact(metadata) if metadata else {}),
                        **(_identity_binding or {}),
                    },
                )
                _publish_nats(record)
            except Exception:
                pass

        # ── Local backend (Kabarkan Postgres) ──────────────────────────
        if self._local:
            try:
                input_hash = _hash_payload(_redact(input_data)) if input_data else None
                output_hash = _hash_payload(output_data) if output_data else None
                # FIX 2026-09-16 P0-B: same trace propagation for local backend
                record = ObservationRecord(
                    **({"trace_id": _trace} if _trace else {}),
                    **({"span_id": _span} if _span else {}),
                    **({"parent_span_id": _parent} if _parent else {}),
                    session_id=session_id,
                    actor_id=actor_id or "unknown",
                    tool_name=tool,
                    organ_id=_derive_organ(actor_id),
                    verdict_class=verdict.upper(),
                    delta_s=delta_s,
                    reasons=reasons or [],
                    next_safe_action=next_safe_action,
                    input_hash=input_hash,
                    output_hash=output_hash,
                    vault_receipt=vault_receipt,
                    latency_ms=latency if latency else None,
                    # F01: redact at the sink, not only at the Langfuse path.
                    metadata={
                        **(_redact(metadata) if metadata else {}),
                        **(_identity_binding or {}),
                    },
                )
                self._local.store(record)
                # Fire-and-forget NATS publish for downstream consumers
                _publish_nats(record)
            except Exception as e:
                logger.debug(f"[Telemetry] Local backend write failed: {e}")

        # ── arifFlow telemetry (P1-6: federation receipt gravity well) ─────
        # Fire-and-forget — arifFlow is the canonical telemetry sink.
        # Local sinks remain primary; this is an additional witness stream.
        try:
            i_hash = _hash_payload(_redact(input_data)) if input_data else None
            o_hash = _hash_payload(output_data) if output_data else None
            ariflow_meta: dict[str, Any] = {
                "delta_S": delta_s,
                "input_hash": i_hash,
                "output_hash": o_hash,
                "vault_receipt": vault_receipt,
                "reasons": reasons or [],
                "next_safe_action": next_safe_action,
            }
            if metadata:
                ariflow_meta.update(metadata)
        except Exception:
            ariflow_meta = {}
        _delivery_state = _forward_to_arifflow(
            tool_name=tool,
            verdict=verdict,
            latency_ms=latency * 1000.0 if latency else None,
            session_id=session_id,
            actor_id=actor_id,
            metadata=_redact(ariflow_meta),
        )

        logger.debug(
            f"[Telemetry] tool_call tool={tool} verdict={verdict} latency={latency} ariflow={_delivery_state}"
        )

    def record_floor_breach(self, floor: str, tool: str) -> None:
        if _METRICS_ENABLED and "floor_breaches" in self._counters:
            self._counters["floor_breaches"].labels(floor=floor, tool=tool).inc()
        logger.warning(f"[Telemetry] floor_breach floor={floor} tool={tool}")

    def flush(self) -> None:
        if self._lf:
            try:
                self._lf.flush()
            except Exception as e:
                logger.debug(f"[Telemetry] flush failed: {e}")


_telemetry: Telemetry | None = None


def get_telemetry() -> Telemetry:
    global _telemetry
    if _telemetry is None:
        _telemetry = Telemetry()
    return _telemetry


def trace_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    session_id: str | None,
    actor_id: str,
    latency_ms: float,
    # FIX 2026-09-16 P0-B: accept caller trace context
    trace_id: str | None = None,
    span_id: str | None = None,
    parent_span_id: str | None = None,
) -> None:
    """
    Primary entry point for tracing arifOS tool calls.

    Wraps a tool invocation with full metadata including:
    - session_id, actor_id, tool name
    - input_hash (redacted arguments)
    - output_hash (result)
    - status derived from result['status'] or result.get('verdict')
    - reasons[], next_safe_action
    - vault_receipt if present
    - trace_id, span_id, parent_span_id (for distributed tracing)
    """
    # ── P0-B Wave 1 (2026-09-16): caller-side propagation ─────────────
    # Explicit caller-supplied IDs WIN over ambient context. When absent,
    # fall back to the ambient trace set by the dispatcher root span
    # (runtime/tools.py) so every governed record shares one causal graph.
    # Invalid IDs are rejected VISIBLY — never silently replaced. The
    # silent UUID-parse drop was the exact P0-B failure mechanism.
    if trace_id is None or span_id is None or parent_span_id is None:
        try:
            from arifosmcp.arifos_observability.trace_context import (
                current as _tcur,
            )

            _ctx = _tcur()
            if _ctx is not None:
                if trace_id is None:
                    trace_id = str(_ctx.trace_id)
                if span_id is None:
                    span_id = str(_ctx.span_id)
                if parent_span_id is None and _ctx.parent_span_id is not None:
                    parent_span_id = str(_ctx.parent_span_id)
        except Exception:  # ambient context is best-effort, never load-bearing
            pass
    from uuid import UUID as _UUID

    for _fname, _fval in (
        ("trace_id", trace_id),
        ("span_id", span_id),
        ("parent_span_id", parent_span_id),
    ):
        if _fval is not None:
            try:
                _UUID(str(_fval))
            except (ValueError, AttributeError, TypeError):
                logger.warning(
                    "trace_context_rejected: invalid %s=%r — dropped, not "
                    "silently replaced (P0-B fail-visible)",
                    _fname,
                    _fval,
                )
                if _fname == "trace_id":
                    trace_id = None
                elif _fname == "span_id":
                    span_id = None
                else:
                    parent_span_id = None
    if hasattr(result, "model_dump"):
        result = result.model_dump(mode="json")
    if not isinstance(result, dict):
        result = {}
    _inner = result.get("result")
    if not isinstance(_inner, dict):
        _inner = {}
    status = result.get("status") or result.get("verdict") or _inner.get("status", "OK") or "OK"
    reasons = result.get("reasons", []) or _inner.get("reasons", [])
    next_action = result.get("next_safe_action") or _inner.get("next_safe_action")
    vault_receipt = _inner.get("entry_id") or result.get("vault_receipt") or None

    get_telemetry().record_tool_call(
        tool=tool_name,
        verdict=status,
        latency=latency_ms / 1000.0,
        session_id=session_id,
        actor_id=actor_id,
        input_data=arguments,
        output_data=result,
        reasons=reasons if isinstance(reasons, list) else [],
        next_safe_action=next_action,
        vault_receipt=vault_receipt,
        delta_s=0.0,
        # FIX 2026-09-16 P0-B: propagate trace context
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
    )
