"""
arifosmcp/runtime/mcp_transport_bridge.py
════════════════════════════════════════
MCP Transport → arifOS Kernel Bridge

Bridges dual-era MCP Streamable HTTP into the arifOS constitutional kernel:

  • 2025-11-25 — stateful Streamable HTTP (initialize + Mcp-Session-Id)
  • 2026-07-28 — stateless MCP (SEP-2567/2575): no transport sessions,
    per-request _meta, server/discover, Mcp-Method/Mcp-Name headers

Refs:
  https://modelcontextprotocol.io/specification/2026-07-28/changelog
  https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http
  https://gofastmcp.com/getting-started/whats-new (FastMCP 4 dual-era)

F1 AMANAH: Additive, never mutates kernel state.
F2 TRUTH: Session ID sourced from verified MCP header, never fabricated.
F11 AUTH: Missing MCP-Session-Id → HOLD for governed tools (legacy era only).
F13 SOVEREIGN: Human sessions require explicit actor binding.

DITEMPA BUKAN DIBERI — Forged 2026-06-12 by Omega (Ω); dual-era 2026-08-09
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
from typing import Any

from mcp.shared.inbound import encode_header_value
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger("arifosmcp.transport_bridge")

# ── Context variable for threading MCP session ID through async call chains ──
# Set by MCPSessionBridgeMiddleware, read by ingress middleware and tool handlers.
_current_mcp_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_mcp_session_id", default=None
)

# ═══════════════════════════════════════════════════════════════
# SUPPORTED PROTOCOL VERSIONS
# ═══════════════════════════════════════════════════════════════

SUPPORTED_PROTOCOL_VERSIONS: frozenset[str] = frozenset(
    {
        "2026-07-28",  # P1 STATELESS (2026-08-01): Stateless MCP 2.0 — SEP-2243 header routing
        "2025-11-25",
        "2025-06-18",  # BUGFIX (2026-08-11): missing real spec version — every client that
                       # sends MCP-Protocol-Version: 2025-06-18 (Claude Desktop's connector
                       # included) hard-rejected with -32022 before reaching any other logic.
        "2025-03-26",
        "2024-11-05",
    }
)

LATEST_PROTOCOL_VERSION = "2026-07-28"
# Keep legacy initialize clients on a version supported by the public SDKs.
INTEROP_PROTOCOL_VERSION = "2025-11-25"


def negotiate_initialize_protocol(client_version: Any) -> str | None:
    """Choose a protocol version that the client can consume.

    The modern stateless dialect does not require initialize, but clients that
    still perform the handshake must receive a version from the intersection
    of the client and server capabilities. Never advertise the 2026 dialect to
    a legacy client that requested an older version.
    """
    if not isinstance(client_version, str) or not client_version.strip():
        return None
    requested = client_version.strip()
    if requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return INTEROP_PROTOCOL_VERSION


def _rewrite_initialize_protocol(response: Response, protocol_version: str) -> Response:
    """Rewrite a JSON initialize response while preserving transport headers."""
    body = getattr(response, "body", None)
    if not body:
        return response
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return response

    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        return response
    result["protocolVersion"] = protocol_version

    headers = {
        key: value
        for key, value in response.headers.items()
        if key.lower() != "content-length"
    }
    return JSONResponse(
        payload,
        status_code=response.status_code,
        headers=headers,
        media_type=response.media_type,
    )

# ── G14: MCP 2026-07-28 JSON-RPC error codes ──
# SEP-2243/2575: standard error codes for stateless MCP
ERR_HEADER_MISMATCH = -32020       # Mcp-Method header != body method
ERR_MISSING_CLIENT_CAP = -32021   # MissingRequiredClientCapability
ERR_UNSUPPORTED_VERSION = -32022  # UnsupportedProtocolVersion

# ═══════════════════════════════════════════════════════════════
# MCP PROTOCOL VERSION MIDDLEWARE
# ═══════════════════════════════════════════════════════════════


def _server_version() -> str:
    """The ONE build identity, from the ONE source.

    Every MCP surface (discover, initialize, /health) must report this. Fail-open
    to an honest "kanon-unknown" — never to a hardcoded date, which is a lie that
    survives every deploy (F2 TRUTH / F7 HUMILITY).
    """
    try:
        from arifosmcp.runtime.deployment_identity import canonical_identity

        return canonical_identity().get("version") or "kanon-unknown"
    except Exception:
        return "kanon-unknown"


# ═════════════════════════════════════════════════════════════
# Pure ASGI HTTP middleware base
# ══════════════════════════════════════════════════════════════
class PureASGIHTTPMiddleware:
    """Drop-in base replacing ``starlette.middleware.base.BaseHTTPMiddleware``.

    ``dispatch()`` keeps its exact signature and return contract: return a
    ``Response`` to short-circuit, or ``return await call_next(request)`` to
    pass through. The behaviour of the middleware below is UNCHANGED.

    WHY NOT BaseHTTPMiddleware
    --------------------------
    ``_CachedRequest.wrapped_receive()`` (starlette/middleware/base.py:57)
    sets ``_wrapped_rcv_consumed = True`` once the body is consumed and
    thereafter awaits ONLY ``http.disconnect``. Any further ``http.request``
    raises::

        RuntimeError: Unexpected message received: http.request

    Measured on KVM8 2026-12-18: 1,714 tracebacks in 3 hours. The trigger is
    our own ``dispatch()`` calling ``await request.body()`` and then
    ``call_next`` replaying it, so the downstream transport (FastMCP
    streamable-http, SSE ``GET /mcp``, ``/metrics``) can drive the guard again.

    This base passes ``receive``/``send`` straight through, so
    ``_CachedRequest`` never exists and streaming responses are never wrapped.

    Red/green proof (reproduces the exact production string):
        /root/forge_work/proposals/HERMES/mcp-transport-streaming-safety/
    """

    def __init__(self, app):
        self.app = app

    async def dispatch(self, request: Request, call_next) -> Response | None:
        raise NotImplementedError

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        request = Request(scope, receive)
        body_replayed = False

        async def call_next(_request: Request | None = None):
            nonlocal body_replayed

            async def replay_receive():
                nonlocal body_replayed
                # If dispatch() never read the body we never consumed
                # `receive`, so pass it through untouched. If it did, replay
                # the cached bytes exactly once, then forward the real channel
                # (http.disconnect) downstream.
                if not body_replayed:
                    cached = getattr(request, "_body", None)
                    if cached is not None:
                        body_replayed = True
                        return {"type": "http.request", "body": cached, "more_body": False}
                return await receive()

            return await self.app(scope, replay_receive, send)

        result = await self.dispatch(request, call_next)
        if isinstance(result, Response):
            await result(scope, receive, send)
        return None


class MCPProtocolVersionMiddleware(PureASGIHTTPMiddleware):
    """
    Dual-era protocol gate (2025-11-25 + 2026-07-28).

    - Validate MCP-Protocol-Version when present
    - On 2026-07-28: serve server/discover, enforce Mcp-Method header match
      (HeaderMismatch -32020 per SEP-2243), skip session requirements
    - On 2025-11-25: legacy initialize handshake continues via FastMCP
    """

    async def dispatch(self, request: Request, call_next):
        # Only guard /mcp endpoints
        if not request.url.path.startswith("/mcp"):
            return await call_next(request)

        # Skip validation for DELETE (legacy session teardown — ignored in 2026-07-28)
        if request.method == "DELETE":
            return await call_next(request)

        version = (
            request.headers.get("MCP-Protocol-Version", "")
            or request.headers.get("mcp-protocol-version", "")
        ).strip()

        if version and version not in SUPPORTED_PROTOCOL_VERSIONS:
            # Spec 2026-07-28: UnsupportedProtocolVersionError → -32022
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": ERR_UNSUPPORTED_VERSION,
                        "message": f"UnsupportedProtocolVersion: {version}",
                        "data": {
                            "supported": sorted(SUPPORTED_PROTOCOL_VERSIONS, reverse=True),
                            "latest": LATEST_PROTOCOL_VERSION,
                        },
                    },
                },
                status_code=400,
            )

        # ── server/discover — version-independent (auto-mode clients probe first) ──
        # SEP-2575: server/discover MUST work without prior version negotiation.
        # Clients in "auto" mode probe server/discover to discover supported versions
        # BEFORE sending MCP-Protocol-Version. This intercept handles that case.
        # Initialize for ALL methods — the post-dispatch initialize check below
        # reads method/body unconditionally; without this, GET /mcp (SSE listen
        # stream) crashed with UnboundLocalError (96 tracebacks/24h, E9 audit).
        method: str | None = None
        body: dict[str, Any] = {}
        req_id: Any = None
        if request.method == "POST":
            body_bytes = await request.body()
            try:
                body = json.loads(body_bytes.decode("utf-8") or "{}")
            except Exception:
                body = {}

            method = body.get("method") if isinstance(body, dict) else None
            req_id = body.get("id") if isinstance(body, dict) else None

            if method == "server/discover":
                return JSONResponse(self._discover_result(req_id))

            # ── Envelope completion for header-only 2026-07-28 clients ──────────
            # 2026-10-08 (Glama connector fix): some stateless clients send the
            # MCP-Protocol-Version header but omit the per-request `params._meta`
            # envelope AND the Mcp-Method/Mcp-Name routing headers. The kernel
            # gate passes them (G0.7 lenient), but the mcp SDK's
            # classify_inbound_request then rejects: rung 1 wants params._meta
            # carrying protocolVersion + clientCapabilities, rung 2 wants
            # Mcp-Method == body.method. We complete the envelope server-side
            # from values the request itself already declared (header version),
            # so the SDK ladder sees a coherent modern request. Header injection
            # only fills ABSENT headers — a mismatching client header still hits
            # the kernel coherence checks below and is rejected as before.
            # Every injection is logged for measured-traffic re-ratcheting.
            if version == "2026-07-28" and isinstance(body, dict) and method:
                _envelope_injected: list[str] = []
                _p = body.get("params")
                if not isinstance(_p, dict):
                    _p = {}
                    body["params"] = _p
                    _envelope_injected.append("params")
                _m = _p.get("_meta")
                if not isinstance(_m, dict):
                    _m = {}
                    _p["_meta"] = _m
                    _envelope_injected.append("_meta")
                if not isinstance(_m.get("io.modelcontextprotocol/protocolVersion"), str):
                    _m["io.modelcontextprotocol/protocolVersion"] = version
                    _envelope_injected.append("_meta.protocolVersion")
                if "io.modelcontextprotocol/clientCapabilities" not in _m:
                    _m["io.modelcontextprotocol/clientCapabilities"] = {}
                    _envelope_injected.append("_meta.clientCapabilities")
                if _envelope_injected:
                    body_bytes = json.dumps(body).encode("utf-8")
                    # Starlette's BaseHTTPMiddleware.call_next replays the
                    # _CachedRequest._body captured in __call__, NOT the
                    # re-injected `_receive` below — the historical body
                    # re-injection silently no-oped. Writing the mutated bytes
                    # back into the cache is what actually reaches downstream.
                    request._body = body_bytes  # type: ignore[attr-defined]
                    _mh = MutableHeaders(scope=request.scope)
                    if not (
                        request.headers.get("Mcp-Method") or request.headers.get("mcp-method")
                    ):
                        _mh["mcp-method"] = str(method)
                        _envelope_injected.append("Mcp-Method")
                    _name_key = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}.get(
                        str(method)
                    )
                    if _name_key is not None and not (
                        request.headers.get("Mcp-Name") or request.headers.get("mcp-name")
                    ):
                        _name_val = _p.get(_name_key)
                        if isinstance(_name_val, str):
                            # HTTP field values are latin-1. Emoji prompt names
                            # raise UnicodeEncodeError here and the panic
                            # middleware reports a fake HALT. encode_header_value
                            # emits =?base64?...?= (decoded below, and by the
                            # SDK inbound ladder). ASCII names stay literal.
                            _mh["mcp-name"] = encode_header_value(_name_val)
                            _envelope_injected.append("Mcp-Name")
                    # logger.warning, not .info: uvicorn's journald wiring drops
                    # INFO from this logger (the lenient-mode pass line uses
                    # warning and IS captured). Re-ratcheting G0.7 needs this
                    # count to be measurable, not absent.
                    logger.warning(
                        "MCP 2026-07-28: completed envelope for header-only client "
                        "(method=%s, injected=%s)",
                        method,
                        ",".join(_envelope_injected),
                    )

            # Re-inject body for downstream (Starlette consumes receive once)
            async def _receive() -> dict[str, Any]:
                return {"type": "http.request", "body": body_bytes, "more_body": False}

            request = Request(request.scope, _receive)

            # ── G10: reject requests that declare no protocol era ────────────────
            # The 2026-07-28 revision removed the initialize handshake, so the
            # request's own _meta.io.modelcontextprotocol/protocolVersion IS its
            # identity. Era used to be read from the MCP-Protocol-Version header
            # alone, so a POST declaring nothing was still served — measured on
            # KVM8: a full tools/list returned to an anonymous, versionless request.
            # Serving it means the kernel cannot state which dialect it answered,
            # and two clients can then be correct against different semantics on the
            # same endpoint.
            # ARIFOS_MCP_REQUIRE_VERSION=0 restores accept-any behavior for
            # emergency compatibility only (same convention as ENVELOPE_STRICT).
            meta_version = ""
            _params = body.get("params") if isinstance(body, dict) else None
            _meta_probe = _params.get("_meta") if isinstance(_params, dict) else None
            if isinstance(_meta_probe, dict):
                _mv = _meta_probe.get("io.modelcontextprotocol/protocolVersion")
                if isinstance(_mv, str):
                    meta_version = _mv.strip()
            # Who to annotate, once the floor drops. The versionless population is
            # only actionable if it is attributable, and clientInfo/User-Agent are
            # the two identifiers a request carries without trusting a session.
            _ci = _meta_probe.get("io.modelcontextprotocol/clientInfo") if isinstance(_meta_probe, dict) else None
            caller_name = _ci.get("name") if isinstance(_ci, dict) else None
            caller_id = caller_name or request.headers.get("user-agent") or "unknown"

            if meta_version and version and version != meta_version:
                if version != LATEST_PROTOCOL_VERSION:
                    # The 2026-07-28 branch below already answers this case with
                    # HeaderMismatch; this covers a legacy header paired with a
                    # modern body claim, which no dialect can interpret coherently.
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": ERR_UNSUPPORTED_VERSION,
                                "message": (
                                    f"UnsupportedProtocolVersion: header '{version}' "
                                    f"conflicts with _meta '{meta_version}'"
                                ),
                                "data": {
                                    "supported": sorted(
                                        SUPPORTED_PROTOCOL_VERSIONS, reverse=True
                                    ),
                                    "latest": LATEST_PROTOCOL_VERSION,
                                },
                            },
                        },
                        status_code=400,
                    )

            if (
                not version
                and not meta_version
                and method not in ("initialize", "notifications/initialized")
                and not request.headers.get("Mcp-Session-Id", "").strip()
            ):
                if os.getenv("ARIFOS_MCP_REQUIRE_VERSION", "1") != "0":
                    logger.warning(
                        "G10: rejecting versionless POST (method=%s path=%s caller=%s) — no "
                        "MCP-Protocol-Version header, no _meta protocolVersion, no session",
                        method,
                        request.url.path,
                        caller_id,
                    )
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": ERR_UNSUPPORTED_VERSION,
                                "message": (
                                    "UnsupportedProtocolVersion: request declares no "
                                    "protocol era. Send the MCP-Protocol-Version header "
                                    "or params._meta['io.modelcontextprotocol/"
                                    "protocolVersion']."
                                ),
                                "data": {
                                    "supported": sorted(
                                        SUPPORTED_PROTOCOL_VERSIONS, reverse=True
                                    ),
                                    "latest": LATEST_PROTOCOL_VERSION,
                                },
                            },
                        },
                        status_code=400,
                    )
                logger.warning(
                    "G10: versionless POST (method=%s path=%s caller=%s) accepted under "
                    "ARIFOS_MCP_REQUIRE_VERSION=0 — annotate this caller before re-tightening",
                    method,
                    request.url.path,
                    caller_id,
                )

            # ── 2026-07-28 stateless intercepts ──
            if version == "2026-07-28":
                mcp_method = (
                    request.headers.get("Mcp-Method") or request.headers.get("mcp-method") or ""
                ).strip()
                mcp_name = (
                    request.headers.get("Mcp-Name") or request.headers.get("mcp-name") or ""
                ).strip()
                if mcp_name.startswith("=?base64?") and mcp_name.endswith("?="):
                    try:
                        import base64
                        mcp_name = base64.b64decode(mcp_name[9:-2]).decode("utf-8")
                    except Exception:
                        pass

                # ── G0.7 version coherence ──
                # MCP-Protocol-Version header MUST equal _meta protocolVersion
                # when both present (SEP-2243: one request, one interpretation —
                # header and body must never claim different dialects).
                _params = body.get("params") if isinstance(body, dict) else None
                _meta = _params.get("_meta") if isinstance(_params, dict) else None
                _meta_ver = (
                    _meta.get("io.modelcontextprotocol/protocolVersion")
                    if isinstance(_meta, dict)
                    else None
                )
                if _meta_ver and _meta_ver != version:
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": ERR_HEADER_MISMATCH,
                                "message": (
                                    f"HeaderMismatch: MCP-Protocol-Version '{version}' "
                                    f"!= _meta protocolVersion '{_meta_ver}'"
                                ),
                            },
                        },
                        status_code=400,
                    )

                # ── G0.7 Mcp-Param-* mirror equality (tools/call) ──
                # Annotated argument mirrors (x-mcp-header) must agree with body
                # arguments — gateway routing one value while the body executes
                # another is the confused-deputy class.
                if method == "tools/call" and isinstance(body, dict):
                    _args = (_params or {}).get("arguments")
                    _args = _args if isinstance(_args, dict) else {}
                    for _h_name, _h_val in request.headers.items():
                        if not _h_name.lower().startswith("mcp-param-"):
                            continue
                        _arg_name = _h_name.lower()[len("mcp-param-"):]
                        _body_val = _args.get(_arg_name)
                        if _body_val is None or str(_body_val) != _h_val:
                            return JSONResponse(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_id,
                                    "error": {
                                        "code": ERR_HEADER_MISMATCH,
                                        "message": (
                                            f"HeaderMismatch: Mcp-Param-{_arg_name} "
                                            f"'{_h_val}' does not match body "
                                            f"arguments.{_arg_name}={_body_val!r}"
                                        ),
                                    },
                                },
                                status_code=400,
                            )

                # HeaderMismatch: Mcp-Method MUST match body method when both present
                if mcp_method and method and mcp_method != method:
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": ERR_HEADER_MISMATCH,
                                "message": (
                                    f"HeaderMismatch: Mcp-Method '{mcp_method}' "
                                    f"does not match body method '{method}'"
                                ),
                            },
                        },
                        status_code=400,
                    )

                # HeaderMismatch: Mcp-Name MUST match body params.name when both present
                # (confused-deputy guard: gateway must not route one tool while the
                # body executes another — SEP-2243 header/body equality.)
                if mcp_name and isinstance(body, dict):
                    params = body.get("params")
                    body_name = params.get("name") if isinstance(params, dict) else None
                    if isinstance(body_name, str) and mcp_name != body_name:
                        return JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": ERR_HEADER_MISMATCH,
                                    "message": (
                                        f"HeaderMismatch: Mcp-Name '{mcp_name}' "
                                        f"does not match body params.name '{body_name}'"
                                    ),
                                },
                            },
                            status_code=400,
                        )

                # ── Fail-closed modern envelope (2026-09-17) + G0.7 ratchet ──
                # SCAR: the prior check fired only when header AND body method were
                # both present, so omitting Mcp-Method/Mcp-Name bypassed validation
                # entirely — gateway and kernel could interpret one request two
                # ways (external AGI-substrate audit + live probe, confirmed at
                # mcp_transport_bridge.py:203). Interpretation must be singular.
                # G0.7 RATCHET: Mcp-Method is now required for ALL routed methods
                # on the 2026-07-28 path (notifications/* exempt; server/discover
                # early-returns above). Justified by measured production traffic:
                # zero transition-window warnings between the 03:03 deploy and
                # the ratchet — no legitimate federation client omits it.
                # ARIFOS_MCP_ENVELOPE_STRICT=0 restores lenient mode (emergency
                # compatibility only — mismatch checks above stay on).
                strict_envelope = os.getenv("ARIFOS_MCP_ENVELOPE_STRICT", "1") != "0"
                if strict_envelope and method and not str(method).startswith("notifications/"):
                    if not mcp_method:
                        return JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": ERR_HEADER_MISMATCH,
                                    "message": (
                                        "HeaderMismatch: Mcp-Method header is required "
                                        "on MCP 2026-07-28 requests (G0.7 ratchet, "
                                        "fail-closed)"
                                    ),
                                },
                            },
                            status_code=400,
                        )
                    if method == "tools/call" and not mcp_name:
                        return JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": ERR_HEADER_MISMATCH,
                                    "message": (
                                        "HeaderMismatch: Mcp-Name header is required "
                                        "for tools/call on MCP 2026-07-28 (fail-closed)"
                                    ),
                                },
                            },
                            status_code=400,
                        )
                elif not strict_envelope and not mcp_method and method and not str(method).startswith("notifications/"):
                    # Lenient mode (kill-switch): log omissions so re-ratcheting
                    # is driven by measured traffic, not guesswork.
                    logger.warning(
                        "MCP 2026-07-28: request without Mcp-Method header "
                        "(method=%s, path=%s) — lenient-mode pass",
                        method,
                        request.url.path,
                    )

                # ── G7: Skip initialize handshake for 2026-07-28 stateless clients ──
                # MCP 2026-07-28: initialize is unnecessary. server/discover already
                # returned capabilities. Return InitializeResult directly, skipping
                # FastMCP's session-creating initialize flow entirely.
                if method == "initialize":
                    logger.info(
                        "G7: Intercepting initialize for 2026-07-28 stateless client "
                        "(req_id=%s) — returning capabilities directly", req_id
                    )
                    return JSONResponse(self._initialize_result_2026(req_id))

                # ── G7: No-op notifications/initialized for 2026-07-28 ──
                # This notification is meaningless in stateless mode (no session to activate).
                # Return 202 Accepted per JSON-RPC notification convention.
                if method == "notifications/initialized":
                    logger.debug("G7: No-op notifications/initialized for 2026-07-28")
                    return Response(status_code=202)

                # ── G8: ping is REMOVED in 2026-07-28 (changelog major change 5, SEP-2575) ──
                # A removed method must not answer as a normal success. Reject it the
                # same way G9 rejects logging/setLevel, so both removed methods behave
                # consistently. FastMCP hardcodes a ping handler; intercept before it.
                # Legacy (2025-11-25) clients never reach this branch and keep ping.
                if method == "ping":
                    logger.info("G8: Rejecting removed ping for 2026-07-28")
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": (
                                    "MethodRemoved: ping was removed in MCP 2026-07-28. "
                                    "Stateless requests need no keep-alive; use server/discover "
                                    "to probe liveness."
                                ),
                            },
                        },
                        status_code=200,
                    )

                # ── G9: Reject logging/setLevel for 2026-07-28 ──
                # The method-level logging/setLevel is deprecated in 2026-07-28.
                # Clients should use per-request _meta.io.modelcontextprotocol/logLevel instead.
                if method == "logging/setLevel":
                    logger.info("G9: Rejecting deprecated logging/setLevel for 2026-07-28")
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": (
                                    "MethodDeprecated: logging/setLevel is deprecated in MCP 2026-07-28. "
                                    "Use per-request _meta.io.modelcontextprotocol/logLevel instead."
                                ),
                            },
                        },
                        status_code=200,
                    )

                # ── G6: Per-request logLevel from _meta (replaces deprecated logging/setLevel) ──
                # MCP 2026-07-28: client sends io.modelcontextprotocol/logLevel in
                # request _meta. Extract and set as request-scoped attribute.
                _meta = (
                    body.get("params", {}).get("_meta")
                    if isinstance(body.get("params"), dict)
                    else None
                )
                if isinstance(_meta, dict):
                    _log_level = _meta.get("io.modelcontextprotocol/logLevel")
                    if isinstance(_log_level, str):
                        request.state.mcp_log_level = _log_level.upper()
                        logger.debug("Per-request logLevel=%s from _meta", _log_level)

                # Cache for airlock / tools
                request.state.mcp_protocol_version = "2026-07-28"
                request.state.mcp_stateless = True
            elif version:
                request.state.mcp_protocol_version = version
                request.state.mcp_stateless = False

        response = await call_next(request)
        if method == "initialize" and version != LATEST_PROTOCOL_VERSION:
            params = body.get("params") if isinstance(body, dict) else None
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            negotiated = negotiate_initialize_protocol(requested)
            if negotiated:
                response = _rewrite_initialize_protocol(response, negotiated)
        return response

    @staticmethod
    def _discover_result(req_id: Any) -> dict[str, Any]:
        """Build server/discover result per 2026-07-28 Discovery spec."""
        try:
            from arifosmcp.runtime.public_surface import public_tool_names

            tools_cap: dict[str, Any] = {"listChanged": True}
            _ = public_tool_names  # surface exists
        except Exception:
            tools_cap = {"listChanged": True}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resultType": "complete",
                "supportedVersions": sorted(SUPPORTED_PROTOCOL_VERSIONS, reverse=True),
                "capabilities": {
                    "tools": tools_cap,
                    "resources": {"listChanged": True, "subscribe": False},
                    "prompts": {"listChanged": True},
                    "extensions": {"io.modelcontextprotocol/ui": {}},
                },
                "instructions": (
                    "arifOS constitutional kernel. Dual-era MCP: "
                    "2026-07-28 (stateless, preferred) and 2025-11-25 (stateful). "
                    "Boot: server/discover → tools/list → arif_init (app session/SCT). "
                    "Governance session is independent of transport session."
                ),
                "ttlMs": 3_600_000,
                "cacheScope": "public",
                "_meta": {
                    "io.modelcontextprotocol/serverInfo": {
                        "name": "ARIFOS MCP",
                        "version": _server_version(),
                        "websiteUrl": "https://mcp.arif-fazil.com",
                    },
                    "io.modelcontextprotocol/protocolVersion": LATEST_PROTOCOL_VERSION,
                },
            },
        }


    @staticmethod
    def _initialize_result_2026(req_id: Any) -> dict[str, Any]:
        """Build InitializeResult for 2026-07-28 stateless clients.

        MCP 2026-07-28: initialize is unnecessary when server/discover is
        available, but some clients (e.g. OpenAI MCP connector) still send
        initialize. Return the same capabilities as server/discover, shaped
        as a standard InitializeResult with resultType + caching metadata.
        """
        try:
            from arifosmcp.runtime.public_surface import public_tool_names

            tools_cap: dict[str, Any] = {"listChanged": True}
            _ = public_tool_names  # surface exists
        except Exception:
            tools_cap = {"listChanged": True}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resultType": "complete",
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": tools_cap,
                    "resources": {"listChanged": True, "subscribe": False},
                    "prompts": {"listChanged": True},
                    "extensions": {"io.modelcontextprotocol/ui": {}},
                },
                "serverInfo": {
                    "name": "ARIFOS MCP",
                    "version": _server_version(),
                    "websiteUrl": "https://mcp.arif-fazil.com",
                },
                "instructions": (
                    "arifOS constitutional kernel. Stateless MCP 2026-07-28. "
                    "No initialize handshake required. "
                    "Boot: server/discover → tools/list → arif_init (app session/SCT). "
                    "Governance session is independent of transport session."
                ),
                "ttlMs": 3_600_000,
                "cacheScope": "public",
                "_meta": {
                    "io.modelcontextprotocol/serverInfo": {
                        "name": "ARIFOS MCP",
                        "version": _server_version(),
                        "websiteUrl": "https://mcp.arif-fazil.com",
                    },
                    "io.modelcontextprotocol/protocolVersion": LATEST_PROTOCOL_VERSION,
                },
            },
        }


# ═══════════════════════════════════════════════════════════════
# MCP SESSION BRIDGE MIDDLEWARE
# ═══════════════════════════════════════════════════════════════


class MCPSessionBridgeMiddleware(PureASGIHTTPMiddleware):
    """
    Extract MCP-Session-Id from HTTP headers and inject into request state.

    This bridges the FastMCP transport-layer session (MCP-Session-Id header)
    into the Starlette request state so that tool handlers and the governance
    pipeline can access the verified session identity.

    Per MCP 2025-11-25 spec § Session Management:
    - Server assigns session ID in InitializeResult via MCP-Session-Id header
    - Client MUST include it in all subsequent requests
    - Server MAY terminate session → respond 404

    The session_id is stored in request.state.mcp_session_id and can be
    accessed by downstream middleware and tool handlers.
    """

    async def dispatch(self, request: Request, call_next):
        # Extract MCP-Session-Id from header
        mcp_session_id = request.headers.get("MCP-Session-Id", "").strip()
        mcp_session_id = request.headers.get("mcp-session-id", mcp_session_id).strip()

        if mcp_session_id:
            request.state.mcp_session_id = mcp_session_id
            # Also set as a request-scoped attribute for non-Starlette consumers
            request.scope["mcp_session_id"] = mcp_session_id
            # Thread through async context for FastMCP middleware access
            _current_mcp_session_id.set(mcp_session_id)

        # PLATFORM HOST TAGGING — autonomous sensing of the pipe
        ua = request.headers.get("user-agent", "") or request.headers.get("User-Agent", "")
        host_platform = "unknown"
        if "chatgpt" in ua.lower() or "openai" in ua.lower():
            host_platform = "openai-chatgpt-mcp"
        elif "claude" in ua.lower():
            host_platform = "anthropic-claude-desktop"
        elif "grok" in ua.lower() or "xai" in ua.lower():
            host_platform = "xai-grok"
        elif request.headers.get("x-mcp-host") or request.headers.get("X-MCP-Host"):
            host_platform = request.headers.get("x-mcp-host") or request.headers.get("X-MCP-Host")

        request.state.host_platform = host_platform
        request.scope["host_platform"] = host_platform

        return await call_next(request)


# ═══════════════════════════════════════════════════════════════
# SESSION CONTEXT INJECTOR (for tool handlers)
# ═══════════════════════════════════════════════════════════════


def get_current_mcp_session_id() -> str | None:
    """
    Get the MCP session ID from the async context variable.

    This is the primary way for tool handlers and middleware to access
    the MCP session ID without needing the HTTP request object.

    Set by MCPSessionBridgeMiddleware on every request with a session header.
    """
    return _current_mcp_session_id.get()


def get_session_id_from_request(request: Request | None = None) -> str | None:
    """
    Extract MCP session ID from a Starlette Request object.

    Tries in order:
    1. request.state.mcp_session_id (set by MCPSessionBridgeMiddleware)
    2. request.scope.get("mcp_session_id")
    3. request.headers.get("MCP-Session-Id")

    Returns None if no session ID found.
    """
    if request is None:
        return None

    # Try state first (set by our middleware)
    sid = getattr(request.state, "mcp_session_id", None)
    if sid:
        return sid

    # Try scope
    sid = request.scope.get("mcp_session_id")
    if sid:
        return sid

    # Fallback to header
    return request.headers.get("MCP-Session-Id") or request.headers.get("mcp-session-id")


# ═══════════════════════════════════════════════════════════════
# PLATFORM HOST INTERVENTION SENSING (E_PLATFORM_INTERVENTION)
# Per papa Elon directive + arifOS F-pipeline: hosted AI pipes are untrusted.
# Detect safety/policy blocks and tag session for 888_JUDGE + alternate routing.
# MCP spec: always return structured error with data for client/kernel correlation.
# ═══════════════════════════════════════════════════════════════

PLATFORM_HOST_MARKERS = (
    "safety check",
    "blocked by",
    "safety checks",
    "tool call was blocked",
    "platform policy",
    "host safety",
)


def detect_platform_intervention(
    error_text: str | None, headers: dict | None = None
) -> dict[str, Any] | None:
    """
    Returns dict with platform intervention evidence if detected.
    This is injected into FederationEnvelope / fault path.
    Autonomous: kernel can use this to downgrade host trust and suggest raw transport.
    """
    if not error_text:
        return None
    txt = error_text.lower()
    if any(marker in txt for marker in PLATFORM_HOST_MARKERS):
        host_hint = None
        ua = (headers or {}).get("user-agent", "") or (headers or {}).get("User-Agent", "")
        if "chatgpt" in ua.lower() or "openai" in ua.lower():
            host_hint = "openai-chatgpt-connector"
        elif "claude" in ua.lower():
            host_hint = "anthropic-claude"
        elif "grok" in ua.lower() or "xai" in ua.lower():
            host_hint = "xai-grok"
        else:
            host_hint = "unknown-hosted-mcp-client"
        return {
            "type": "PLATFORM_INTERVENTION",
            "fault_code": "PLATFORM_INTERVENTION",
            "host": host_hint,
            "observed_signature": error_text[:200],
            "recommended_transport": "stdio | direct http://127.0.0.1:8088/mcp (raw)",
            "trust_impact": "downgrade to UNTRUSTED / SEMI_TRUSTED",
            "per_mcp_spec": "client should surface JSONRPCError with data; kernel classifies as mechanical 888_HOLD",
        }
    return None


def get_host_platform_from_request(request: Request | None = None) -> str:
    """Return observed host platform for intervention classification and host_scope downgrade."""
    if request is None:
        return "unknown"
    hp = getattr(request.state, "host_platform", None) or request.scope.get("host_platform")
    if hp:
        return hp
    ua = request.headers.get("user-agent", "") or request.headers.get("User-Agent", "")
    if "chatgpt" in ua.lower() or "openai" in ua.lower():
        return "openai-chatgpt-mcp"
    if "claude" in ua.lower():
        return "anthropic-claude-desktop"
    if "grok" in ua.lower() or "xai" in ua.lower():
        return "xai-grok"
    return "unknown-hosted"

    # Try scope
    sid = request.scope.get("mcp_session_id")
    if sid:
        return sid

    # Try raw header
    sid = request.headers.get("MCP-Session-Id", "")
    sid = request.headers.get("mcp-session-id", sid)
    return sid.strip() or None


def inject_session_context(
    kwargs: dict[str, Any],
    session_id: str | None,
    actor_id: str | None = None,
) -> dict[str, Any]:
    """
    Inject session context into tool handler kwargs.

    Ensures every tool handler receives session_id from the MCP transport
    layer, even when the client doesn't pass it explicitly in arguments.

    This is the bridge between:
      MCP transport (MCP-Session-Id header)
        ↓
      arifOS kernel (session_enforcer + governance pipeline)

    F2 TRUTH: Only injects if kwargs lacks session_id — never overwrites
              an explicitly provided value.
    F11 AUTH: Anonymous calls get session tracking but unverified identity.
    """
    if kwargs is None:
        kwargs = {}

    # Only inject if not already present (caller intent wins)
    if "session_id" not in kwargs or not kwargs.get("session_id"):
        if session_id:
            kwargs["session_id"] = session_id

    return kwargs
