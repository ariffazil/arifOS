"""MCP output-envelope contract completion (P0 · 2026-12-07 · FI-008).

Every arifOS MCP tool publishes an ``outputSchema`` that REQUIRES top-level
``status, tool, result, meta, timestamp, nine_signal, reasons``
(``arifosmcp/runtime/public_registry.py::_tool_output_schema``). Two producer
paths did not honour that contract:

1. the ``arif_init`` compact payload (``verbosity=minimal``) — omitted
   ``result``/``meta``/``timestamp``/``nine_signal``/``reasons``;
2. the ingress ``UNKNOWN_PARAMETER`` rejection envelope — omitted the same keys.

Measured consequence (2026-12-07, live ``:8088``): every schema-strict MCP
client rejected EVERY ``arif_init`` response with
``-32602: data must have required property 'result'`` — including the
empty-argument call and the ingress rejection.

FIX (producer-side, one mechanism for every envelope): ``complete_envelope``
fills ONLY the ABSENT contract keys (``setdefault`` semantics). It never
alters, reorders or removes a field the producer emitted, never changes a
verdict, never weakens a gate, and asserts nothing the producer did not
already say — the filled keys restate what the envelope already carried.

Why producer-side and not a looser schema: the published schema is the
federation-wide contract that clients already code against (Law 8 — one road).
Loosening it for one tool would create a second contract and quietly retire
the audit anchors clients rely on.

This module is the single home for envelope completion. The earlier
``lane/kimi-code/seal-envelope-fix`` work (2026-11-23, uncommitted) targeted
``arif_seal`` early returns; that lane is superseded by this file and its
application to the ``arif_seal`` early-return paths remains open work.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

#: The keys every published MCP outputSchema requires on top of status/tool.
CONTRACT_KEYS: tuple[str, ...] = ("result", "meta", "timestamp", "nine_signal", "reasons")

#: Tokens ``_nine_signal_from_status`` understands.
_SIGNAL_TOKENS = frozenset(
    {
        "OK",
        "SEAL",
        "HOLD",
        "VOID",
        "SABAR",
        "DEGRADED",
        "OBSERVE_ONLY",
        "UNBOUND_SESSION",
        "RETAK",
        "ROSAK",
    }
)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _signal_token(payload: dict) -> str:
    """The honest signal token for this envelope — verdict first, status last."""
    for key in ("effective_verdict", "verdict", "status"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip().upper()
            if token in _SIGNAL_TOKENS:
                return token
    return "HOLD"


def _nine_signal(payload: dict) -> dict:
    """Nine-Signal block derived by the kernel's own derivation function."""
    try:
        from arifosmcp.runtime.tools import _nine_signal_from_status

        return _nine_signal_from_status(_signal_token(payload))
    except Exception:
        return {"overall": {"state": "TIDAK_PASTI", "en": "UNMEASURED"}}


def complete_envelope(payload: Any, *, mode: str = "") -> Any:
    """Ensure the published MCP contract keys exist. In-place, idempotent.

    Returns the same mapping (for chaining). A non-dict is returned
    untouched — this helper never retypes data.
    """
    if not isinstance(payload, dict):
        return payload

    status = str(payload.get("status") or "HOLD")
    tool = str(payload.get("tool") or "unknown")
    filled: list[str] = []

    if "result" not in payload:
        # Only fields the envelope actually carries. A None is NOT restated:
        # some published result schemas type these fields as plain strings, and
        # asserting a null there would be a claim the envelope never made.
        _result = {
            "status": status,
            "tool": tool,
        }
        _mode = mode or payload.get("mode")
        if _mode:
            _result["mode"] = str(_mode)
        for _key in (
            "verdict",
            "effective_verdict",
            "reason_code",
            "session_id",
            "actor_id",
        ):
            _value = payload.get(_key)
            if _value is not None:
                _result[_key] = _value
        payload["result"] = _result
        filled.append("result")

    if "meta" not in payload:
        payload["meta"] = {
            "envelope_compat": "producer_completion",
            "mode": mode,
            "note": "contract keys filled from the envelope's own fields; no new claim",
        }
        filled.append("meta")

    if "timestamp" not in payload:
        payload["timestamp"] = _now_iso()
        filled.append("timestamp")

    if "nine_signal" not in payload:
        payload["nine_signal"] = _nine_signal(payload)
        filled.append("nine_signal")

    if "reasons" not in payload:
        payload["reasons"] = []
        filled.append("reasons")

    if filled and isinstance(payload.get("meta"), dict):
        payload["meta"]["completed_keys"] = filled

    return payload


__all__ = ["complete_envelope", "CONTRACT_KEYS"]
