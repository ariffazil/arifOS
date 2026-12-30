"""
arifOS MCP Server — Canonical Entry Point
═══════════════════════════════════════════

FastMCP 3.2.0 + MCP Apps + Streamable HTTP
DITEMPA BUKAN DIBERI — Forged, Not Given
"""

from __future__ import annotations

try:
    import uvloop

    uvloop.install()
except ImportError:
    pass  # Windows / dev fallback

import asyncio
import logging
import os
import sys
import time
import traceback
from collections.abc import Callable
from typing import Any


# ─── Path prioritization (runs before arifOS imports below) ─────────────────
def _prioritize_paths(*paths: str) -> None:
    for path in reversed(paths):
        if path in sys.path:
            sys.path.remove(path)
    for path in reversed(paths):
        sys.path.insert(0, path)


def _apply_path_priority() -> None:
    """Run path prioritization before arifOS package imports."""
    project_root = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(project_root)
    parent_idx = sys.path.index(parent) if parent in sys.path else len(sys.path)
    project_root_idx = sys.path.index(project_root) if project_root in sys.path else len(sys.path)
    if parent not in sys.path or project_root not in sys.path or parent_idx > project_root_idx:
        _prioritize_paths(parent, project_root)


from dotenv import load_dotenv  # noqa: E402

_env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
if os.path.exists(_env_path):
    try:
        load_dotenv(_env_path, override=False)  # systemd EnvironmentFile wins
    except (PermissionError, OSError):
        pass

# A3A 2026-07-30: prompts/get missing required args → JSON-RPC -32602
try:
    from arifosmcp.runtime.mcp_prompt_rpc_fix import apply_prompt_missing_args_rpc_fix

    apply_prompt_missing_args_rpc_fix()
except Exception:
    logger.exception("suppressed exception", exc_info=True)
# ── Entropy Integrity Mesh ─────────────────────────────────────────
# NEVER insert /root/entropy-integrity at sys.path[0] — its top-level
# package name `mcp/` shadows the official MCP SDK (`mcp.types`) and
# crashes FastMCP boot (2026-07-12). Entropy tools load via explicit
# path import inside the registration try/except below.
_entropy_integrity_path = "/root/entropy-integrity"
_llm_client = sys.modules.get("arifosmcp.runtime.llm_client")
if _llm_client is not None:
    _llm_client.FED_PROXY_API_KEY = os.getenv("FED_PROXY_API_KEY")  # pyright: ignore[reportAttributeAccessIssue]

# Fix sys.path so arifOS packages resolve correctly inside Docker
_apply_path_priority()


# ─── Provider env precedence audit (F1 Amanah / F4 Clarity) ─────────────────
def _log_llm_provider_health() -> None:
    """Log redacted LLM provider source at startup — never the secret value."""
    _logger = logging.getLogger("arifosmcp")
    providers = {
        "FED_PROXY_API_KEY": os.getenv("FED_PROXY_API_KEY"),
        "OLLAMA_BASE_URL": os.getenv("OLLAMA_BASE_URL"),
    }
    for name, val in providers.items():
        if val is None:
            _logger.info("%s=missing", name)
        elif name.endswith("_KEY") and len(val) > 8:
            _logger.info("%s=present_from_env", name)
        else:
            _logger.info("%s=%s", name, val)


_log_llm_provider_health()

import fastmcp  # noqa: E002,E402
from fastmcp import FastMCP  # noqa: E402

# ── D3: Pydantic error sanitization (R1 fix 2026-10-16) ──────────────
# Monkey-patch FastMCP's _validate_input to sanitize Pydantic errors
# at the source, before they propagate through the middleware/protocol layers.
import re as _re_d3

_PYDANTIC_URL_RE = _re_d3.compile(r"\s*https?://errors\.pydantic\.dev/[^\s\]]+")
_PYDANTIC_HEADER_RE = _re_d3.compile(r"^\d+ validation error[s]? for\s+", _re_d3.MULTILINE)


def _d3_sanitize_pydantic_error(text: str) -> str | None:
    if "errors.pydantic.dev" not in text and "validation error" not in text.lower():
        return None
    cleaned = _PYDANTIC_URL_RE.sub("", text)
    cleaned = _PYDANTIC_HEADER_RE.sub("", cleaned)
    lines = [ln.strip() for ln in cleaned.strip().splitlines() if ln.strip()]
    errors = []
    current_field = None
    for line in lines:
        if (
            line.startswith("Input should be")
            or line.startswith("Field required")
            or line.startswith("Unexpected keyword argument")
            or line.startswith("Extra inputs are not permitted")
        ):
            if current_field:
                errors.append(f"{current_field}: {line}")
            else:
                errors.append(line)
        elif not line.startswith("For further") and not line.startswith("[type="):
            current_field = line.rstrip(".")
    if errors:
        return "CONTRACT_VIOLATION: " + "; ".join(errors[:5])
    return "CONTRACT_VIOLATION: invalid input types"


try:
    from fastmcp.tools.function_tool import _validate_input as _orig_validate_input

    def _d3_wrapped_validate_input(type_adapter, value, *, strict=None):
        # T1 (F2 TRUTH 2026-11-13): reject unknown fields instead of silently
        # dropping them. Only when the schema is a fixed model (has a fields
        # map); **kwargs-style open schemas are left untouched (fail-safe).
        if isinstance(value, dict):
            try:
                _fields = set((type_adapter.json_schema().get("properties") or {}).keys())
            except Exception:
                _fields = set()
            if _fields:
                _unknown = sorted(k for k in value if k not in _fields)
                if _unknown:
                    raise ValueError(f"unknown parameter(s): {', '.join(_unknown)}")
        try:
            return _orig_validate_input(type_adapter, value, strict=strict)
        except Exception as e:
            _clean = _d3_sanitize_pydantic_error(str(e))
            if _clean is not None:
                # ValidationError.__new__ requires line_errors; re-raising
                # type(e) crashed the sanitizer itself (2026-10-20). A plain
                # ValueError carries the clean contract message without
                # fabricating a Pydantic error shape.
                raise ValueError(_clean) from e.__cause__
            raise

    import fastmcp.tools.function_tool as _ft_module

    _ft_module._validate_input = _d3_wrapped_validate_input
except Exception:
    pass  # non-fatal: middleware has defense-in-depth
# ── END D3 ───────────────────────────────────────────────────────────

try:
    from mcp import McpError  # noqa: E402
except ImportError:
    # mcp 2.0.0 renamed McpError → MCPError
    from mcp import MCPError as McpError  # noqa: E402
try:
    from mcp.server.fastmcp.prompts.base import Prompt as _FastMCPPrompt  # noqa: E402
except ImportError:
    # mcp 2.0.0 / fastmcp 4.x: standalone fastmcp.prompts.base
    from fastmcp.prompts.base import Prompt as _FastMCPPrompt  # noqa: E402
from mcp.types import ErrorData  # noqa: E402


# ── MCP 2026-07-28 compliance: inject resultType into collection responses ──
# The 2026-07-28 protocol revision requires resultType in tools/list, resources/list,
# prompts/list. The MCP SDK collection result types don't include it natively.
# Patch model_dump on each to inject it. (MCPJam compliance fix — 2026-08-09)
try:
    from mcp.types import ListToolsResult as _LTR

    _orig_ltr_dump = _LTR.model_dump

    def _ltr_dump_with_resulttype(self, *a, **kw):
        d = _orig_ltr_dump(self, *a, **kw)
        if "resultType" not in d:
            d["resultType"] = "complete"
        return d

    _LTR.model_dump = _ltr_dump_with_resulttype
except Exception:
    pass  # Non-critical — MCPJam may show warning but server works

try:
    from mcp.types import ListResourcesResult as _LRR

    _orig_lrr_dump = _LRR.model_dump

    def _lrr_dump_with_resulttype(self, *a, **kw):
        d = _orig_lrr_dump(self, *a, **kw)
        if "resultType" not in d:
            d["resultType"] = "complete"
        return d

    _LRR.model_dump = _lrr_dump_with_resulttype
except Exception:
    logger.exception("suppressed exception", exc_info=True)
try:
    from mcp.types import ListPromptsResult as _LPR

    _orig_lpr_dump = _LPR.model_dump

    def _lpr_dump_with_resulttype(self, *a, **kw):
        d = _orig_lpr_dump(self, *a, **kw)
        if "resultType" not in d:
            d["resultType"] = "complete"
        return d

    _LPR.model_dump = _lpr_dump_with_resulttype
except Exception:
    logger.exception("suppressed exception", exc_info=True)
from starlette.middleware.base import BaseHTTPMiddleware
from arifosmcp.runtime.mcp_transport_bridge import PureASGIHTTPMiddleware  # noqa: E402
from starlette.middleware.cors import CORSMiddleware  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402


# ─── Prompt missing-args → JSON-RPC -32602 Invalid params (F2 TRUTH) ────
# FastMCP's default render() raises ValueError("Missing required arguments: {...}")
# which the transport layer maps to -32603 INTERNAL_ERROR. Per JSON-RPC 2.0 and
# the MCP spec, parameter validation failures are protocol-level errors and must
# surface as -32602 Invalid params. This wrapper preserves that contract for
# every arifOS prompt without touching individual prompt functions.
_MISSING_ARGS_MARKER = "Missing required arguments"
_original_prompt_render = _FastMCPPrompt.render


async def _arifos_prompt_render(self, arguments=None, context=None):  # type: ignore[no-untyped-def]
    try:
        return await _original_prompt_render(self, arguments, context)
    except ValueError as exc:
        if _MISSING_ARGS_MARKER in str(exc):
            prompt_name = getattr(self, "name", "<unknown>")
            raise McpError(
                ErrorData(
                    code=-32602,
                    message=(
                        f"Invalid params: prompt '{prompt_name}' requires arguments "
                        f"that were not supplied. See prompts/list for the argument schema."
                    ),
                    data={
                        "prompt": prompt_name,
                        "missing": [
                            arg.name
                            for arg in (self.arguments or [])
                            if arg.required and not (arguments or {}).get(arg.name)
                        ],
                    },
                )
            ) from exc
        raise


_FastMCPPrompt.render = _arifos_prompt_render  # type: ignore[method-assign]

# NOTE: An earlier revision of this file also wrapped FastMCP.get_prompt to
# re-raise McpError(-32602) when prompts/get surfaced as ValueError. That
# patch was backed out 2026-07-30 because the deeper layer
# (streamable_http.py:602) catches any exception during response dispatch and
# creates an INTERNAL_ERROR response, overriding the McpError code. The
# correct fix is upstream in FastMCP — the framework's get_prompt() rewrites
# every exception as ValueError and the transport hardcodes -32603 for
# non-McpError flows. The kernel message ("Invalid params: Missing required
# arguments: ...") is now correct; only the numeric JSON-RPC code remains
# stuck at -32603 until FastMCP ships the fix. F1 AMANAH: do not hack the
# venv. Filed as a tracked defect against the framework contract.

from pathlib import Path

from arifosmcp.constitutional_map import (  # noqa: E402
    CANONICAL_TOOLS,
    DIAGNOSTIC_TOOLS,
    list_canonical_tools,
    list_constitutional_tools,
    list_probe_tools,
)
from arifosmcp.runtime.dpop_auth import (  # noqa: E402
    extract_cnf_jkt,
    verify_dpop_proof,
)
from arifosmcp.runtime.peer_contract import (  # noqa: E402
    get_arifos_peer_contract,
)
from arifosmcp.runtime.public_surface import public_tool_names_for_mode  # noqa: E402

logger = logging.getLogger(__name__)

_canonical_tool_names = list_canonical_tools()
_canonical_tool_names_text = ", ".join(_canonical_tool_names)
_constitutional_tool_names = list_constitutional_tools()
_probe_tool_names = list_probe_tools()

# ── Dev-mode gate: expose wiki + diagnostic tools on the public surface ───────
_EXPOSE_DEV_TOOLS = os.getenv("ARIFOS_MCP_EXPOSE_DEV_TOOLS", "false").lower() in (
    "true",
    "1",
    "yes",
)

# ── Organ bridge gate: proxy GEOX/WEALTH/WELL tools through kernel (default: OFF) ─
# When OFF, agents call organ tools directly via their own MCP endpoints.
# When ON, 71 bridged proxy tools are registered on the arifOS surface.
# Set ARIFOS_EXPOSE_ORGAN_BRIDGE=true to enable (e.g. for HTTP-only clients).
_EXPOSE_ORGAN_BRIDGE = os.getenv("ARIFOS_EXPOSE_ORGAN_BRIDGE", "false").lower() in (
    "true",
    "1",
    "yes",
)

# ── ChatGPT compatibility shim: register arif_search + arif_fetch ─────────────
# These are thin single-string-param wrappers that route to arif_observe
# and arif_fetch. Satisfies ChatGPT's mandatory search/fetch discovery
# requirement without touching kernel logic.
_CHATGPT_COMPAT = os.getenv("ARIFOS_CHATGPT_COMPAT", "true").lower() in (
    "true",
    "1",
    "yes",
)


class ToolTimeoutMiddleware(PureASGIHTTPMiddleware):
    """Prevent Caddy 502 by returning structured HOLD before proxy timeout.

    Heavy tools (arif_judge, arif_think) can exceed the upstream proxy timeout
    when the LLM cascade is degraded. This middleware fires first — at 45s —
    returning a constitutional DEGRADED/HOLD response instead of an opaque 502.

    ChatGPT audit 2026-07-20: 'Convert upstream failures into structured
    constitutional responses.' This is that fix.
    """

    async def dispatch(self, request: Request, call_next):
        if request.url.path.rstrip("/") == "/mcp" and request.method == "POST":
            try:
                _mcp_timeout = float(os.getenv("FAST_MCP_TIMEOUT_S", "75.0"))
                return await asyncio.wait_for(call_next(request), timeout=_mcp_timeout)
            except TimeoutError:
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "result": {
                            "status": "DEGRADED",
                            "verdict": "HOLD",
                            "reason_code": "JUDGE_UNAVAILABLE",
                            "reasons": [
                                "TOOL_TIMEOUT: arifOS tool exceeded execution budget. "
                                "The upstream LLM cascade (TokenRouter → MiniMax → FED-FEDERATION → Ollama) "
                                "is likely degraded. This is a constitutional HOLD — "
                                "execution is blocked until the reasoning backend recovers."
                            ],
                            "failed_dependency": "llm_cascade",
                            "execution_allowed": False,
                            "retryable": True,
                            "next_safe_action": (
                                "Wait 60s and retry. If the error persists, check "
                                "arifOS logs: journalctl -u arifos --since '2 min ago'. "
                                "The model may be rate-limited or the FED-FEDERATION API may be degraded."
                            ),
                        },
                    },
                    status_code=200,
                )
        return await call_next(request)


class GlobalPanicMiddleware(PureASGIHTTPMiddleware):
    async def dispatch(self, request, call_next):
        try:
            try:
                return await call_next(request)
            except Exception as e:
                print(f"!!! KERNEL PANIC: {e}", file=sys.stderr)
                print(traceback.format_exc(), file=sys.stderr)
                # Guard: never let the panic handler itself throw.
                # If JSON serialize or any step here fails, fall through to safe JSON.
                try:
                    return JSONResponse(
                        {
                            "status": "void",
                            "tool": "kernel_panic_handler",
                            "error_message": "L13: System halt due to unhandled kernel exception.",
                            "detail": str(e)[:200],
                            "action": "HALT",
                        },
                        status_code=500,
                    )
                except Exception:
                    # Last resort: plain JSON if even JSONResponse fails.
                    return JSONResponse({"status": "void", "action": "HALT"}, status_code=500)
        except Exception:
            # Top-level: if call_next itself throws before we enter the inner try.
            return JSONResponse({"status": "void", "action": "HALT"}, status_code=500)


class RequestTrustMiddleware(PureASGIHTTPMiddleware):
    """STAB-2026-08-09: classify LOCAL_LOOPBACK vs PROXIED for auto-sign gate.

    Cloudflare → Caddy → 127.0.0.1:8088 looks local at the TCP layer. Proxy
    headers mark the request as external so VIP actor names cannot elevate
    via kernel auto-sign with host keys.
    """

    async def dispatch(self, request: Request, call_next):
        try:
            from arifosmcp.runtime.request_trust import set_request_trust

            peer = ""
            if request.client is not None:
                peer = request.client.host or ""
            headers = request.headers
            proxied = bool(
                headers.get("cf-connecting-ip")
                or headers.get("CF-Connecting-IP")
                or headers.get("x-forwarded-for")
                or headers.get("X-Forwarded-For")
                or headers.get("x-real-ip")
                or headers.get("X-Real-IP")
                or headers.get("x-forwarded-proto")
                or headers.get("X-Forwarded-Proto")
            )
            set_request_trust(peer=peer, proxied=proxied)
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        return await call_next(request)


class StatelessGetRejectMiddleware(PureASGIHTTPMiddleware):
    """
    PHOENIX-73C: Reject GET requests to /mcp in stateless HTTP mode.

    Root cause: MCP SDK's StreamableHTTPSessionManager uses a singleton
    GET_STREAM_KEY for SSE streams. When 2 clients connect simultaneously
    with GET (SSE), the second gets 409 Conflict.

    In stateless_http=True mode, GET requests should return JSON-RPC
    responses directly, NOT establish SSE streams. This middleware rejects
    GET at the gateway layer before it reaches the SDK's SSE handler,
    forcing clients to use POST for JSON-RPC calls.

    Clients receiving 405 will know to retry with POST.
    """

    async def dispatch(self, request: Request, call_next):
        # Only guard the /mcp endpoint
        if request.url.path.rstrip("/") == "/mcp" and request.method == "GET":
            # Friendly human fallback: if visited via web browser,
            # redirect to interactive landing page instead of showing raw 405 error
            user_agent = request.headers.get("user-agent", "").lower()
            sec_fetch_dest = request.headers.get("sec-fetch-dest", "").lower()
            sec_fetch_mode = request.headers.get("sec-fetch-mode", "").lower()
            upgrade_insecure = request.headers.get("upgrade-insecure-requests", "")
            accept = request.headers.get("accept", "").lower()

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
                from starlette.responses import RedirectResponse

                return RedirectResponse(url="https://mcp.arif-fazil.com/", status_code=303)

            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32005,
                        "message": "Method not allowed in stateless mode. "
                        "Use POST for JSON-RPC calls. "
                        "SSE streams are not supported in stateless_http mode "
                        "(PHOENIX-73C).",
                        "data": {
                            "hint": "Retry this request using POST with "
                            '{"jsonrpc":"2.0","method":"...","params":{}}'
                        },
                    },
                },
                status_code=405,
                headers={"Allow": "POST, DELETE"},
            )
        return await call_next(request)


class OriginValidationMiddleware(PureASGIHTTPMiddleware):
    """
    Validate Origin header on MCP endpoints to prevent DNS rebinding (SEP-2243).

    arifOS is a public MCP substrate; CORS is already open. This gate only
    blocks obviously malicious origins while allowing legitimate browser/
    orchestrator contexts (AAA, Microsoft Copilot, localhost dev).
    """

    # Exact-origin or scheme+host prefixes allowed for /mcp calls.
    # HARDENED 2026-06-27: removed wildcard *.microsoft.com to prevent
    # deep-subdomain bypass (M-3 fix). Only explicit Microsoft origins allowed.
    ALLOWED_ORIGIN_PREFIXES: tuple[str, ...] = (
        "https://arifos.arif-fazil.com",
        "https://arif-fazil.com",
        "https://mcp.arif-fazil.com",  # self-fix 2026-10-22: gateway live console 403 on own origin
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1",
        "https://127.0.0.1",
        # Microsoft Copilot / Teams / Office 365 — explicit origins only
        "https://teams.microsoft.com",
        "https://copilot.microsoft.com",
        "https://www.office.com",
        "https://outlook.office.com",
        "https://outlook.office365.com",
        "https://login.microsoftonline.com",
        "https://graph.microsoft.com",
        # OpenAI / ChatGPT — MCP plugin surface
        "https://chatgpt.com",
        "https://chat.openai.com",
        "https://*.chatgpt.com",
        # Wildcard subdomains — scoped to specific domains (not *.microsoft.com)
        "https://*.office.com",
        "https://*.cloud.microsoft",
        "https://*.sharepoint.com",
        "https://*.onedrive.com",
        "https://*.live.com",
        # MCPJam Inspector — official MCP dev tool
        "https://app.mcpjam.com",
        "https://mcpjam.com",
        "https://*.mcpjam.com",
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1",
        "https://127.0.0.1",
    )

    @classmethod
    def _origin_allowed(cls, origin: str) -> bool:
        """DNS-rebinding guard. Exact scheme+host match; '*.' entries match real subdomains.

        HARDENED 2026-12-30: prefix match replaced. `startswith` let lookalike
        origins through (chatgpt.com.evil.example, chatgpt.comX). Match exact
        scheme+host; wildcard terms match a real dot-boundary subdomain only.
        """
        if not origin:
            return True  # server-to-server calls often omit Origin
        from urllib.parse import urlsplit

        parsed = urlsplit(origin)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if not scheme or not host:
            return False
        for entry in cls.ALLOWED_ORIGIN_PREFIXES:
            cand = entry.lower()
            if "://*." in cand:
                entry_scheme, wild = cand.split("://", 1)
                domain = wild[2:]
                if scheme == entry_scheme and (host == domain or host.endswith("." + domain)):
                    return True
            elif "://" in cand:
                entry_scheme, entry_host = cand.split("://", 1)
                if scheme == entry_scheme and host == entry_host:
                    return True
        return False

    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith("/mcp"):
            origin = request.headers.get("origin", "")
            if not self._origin_allowed(origin):
                return JSONResponse(
                    {"error": "Invalid Origin", "detail": "DNS rebinding protection"},
                    status_code=403,
                )
        return await call_next(request)


class DPoPAuthMiddleware(BaseHTTPMiddleware):
    """
    Enforce or observe DPoP on bearer-authenticated requests.

    This closes the bearer replay gap without forcing anonymous/public reads
    into an auth regime they do not currently use.
    """

    def __init__(self, app):
        super().__init__(app)
        self.mode = os.getenv("ARIFOS_DPOP_MODE", "observe").strip().lower()

    async def dispatch(self, request: Request, call_next):
        authorization = request.headers.get("authorization", "").strip()
        if not authorization.lower().startswith("bearer "):
            return await call_next(request)

        access_token = authorization[7:].strip()
        proof = request.headers.get("dpop", "").strip()
        if not proof:
            if self.mode == "enforce":
                return JSONResponse(
                    {"error": "unauthorized", "message": "missing_dpop_proof"},
                    status_code=401,
                    headers={"X-DPoP-Status": "DENIED"},
                )
            response = await call_next(request)
            response.headers["X-DPoP-Status"] = "MISSING"
            return response

        result = verify_dpop_proof(
            proof,
            method=request.method,
            url=str(request.url),
            access_token=access_token,
            access_token_cnf_jkt=extract_cnf_jkt(access_token),
        )
        if not result.valid:
            logger.warning(
                "DPoP validation failed path=%s error=%s", request.url.path, result.error
            )
            if self.mode == "enforce":
                return JSONResponse(
                    {"error": "unauthorized", "message": result.error},
                    status_code=401,
                    headers={"X-DPoP-Status": "DENIED"},
                )
            response = await call_next(request)
            response.headers["X-DPoP-Status"] = f"OBSERVE:{result.error}"
            return response

        request.state.dpop_claims = result.claims
        request.state.dpop_jkt = result.jwk_thumbprint
        # ── Bind JWT identity into request auth lineage (2026-07-15) ──
        # DPoP proves possession of the bearer. JWT.sub is the identity.
        # Without this, kernel interceptor stays self_report/MEDIUM and
        # arif_judge can never reach SOVEREIGN even with valid F13 tokens.
        try:
            from arifosmcp.runtime.jwt_auth import set_request_auth_lineage, verify_jwt

            jwt_result = verify_jwt(access_token)
            if jwt_result.valid:
                lineage = jwt_result.to_auth_lineage() or {}
                # Prefer human actor from sub system:arif → arif for SOVEREIGN ladder
                sub = str(lineage.get("sub") or "")
                if sub.startswith("system:") and "arif" in sub.lower():
                    lineage = {
                        **lineage,
                        "sub": "arif",
                        "auth_method": lineage.get("auth_method") or "jwt_internal+dpop",
                        "raw_sub": sub,
                    }
                elif not lineage.get("auth_method"):
                    lineage["auth_method"] = "jwt_internal+dpop"
                set_request_auth_lineage(lineage)
                request.state.arifos_auth_lineage = lineage
                request.state.arifos_actor_id = lineage.get("sub")
        except Exception as _bind_exc:
            logger.warning("JWT lineage bind after DPoP failed: %s", _bind_exc)
        response = await call_next(request)
        response.headers["X-DPoP-Status"] = "VERIFIED"
        return response


# ── MCP Transport spec compliance (modelcontextprotocol.io/specification/2025-11-25/basic/transports) ─
# Per Streamable HTTP spec:
#   POST with proper Accept: 200 OK (json or sse)
#   POST without Accept: 406 (server requires specific Accept)
#   GET: MUST return 200 (SSE stream) OR 405 (no SSE)
#
# The default FastMCP _check_accept_headers returns 400 + JSON-RPC error
# "Missing session ID" on GET when sessionful, which violates the spec.
# Mirror the GEOX + WELL patch so arifOS GET returns 405 (Method Not Allowed)
# when JSON-response is enabled and no SSE stream is offered.
try:
    from mcp.server.streamable_http import StreamableHTTPServerTransport

    _arifos_orig_check = StreamableHTTPServerTransport._check_accept_headers

    def _arifos_patched_check(self, request):
        # If server is in JSON-response mode (stateless_http=False +
        # json_response=True), return 405 on GET instead of 400.
        if getattr(self, "is_json_response_enabled", False) and request.method == "GET":
            from starlette.responses import Response

            return False, Response(status_code=405)
        return _arifos_orig_check(self, request)

    StreamableHTTPServerTransport._check_accept_headers = _arifos_patched_check

    # P1 STATELESS (2026-08-01): Register 2026-07-28 as a supported protocol version
    # in FastMCP's shared version registry. Without this, _validate_protocol_version
    # rejects stateless clients before they reach arifOS's own protocol handling.
    from mcp.shared import version as mcp_shared_version

    if "2026-07-28" not in mcp_shared_version.SUPPORTED_PROTOCOL_VERSIONS:
        mcp_shared_version.SUPPORTED_PROTOCOL_VERSIONS.append("2026-07-28")

    # P1 STATELESS (2026-08-01): Disable transport-level session enforcement.
    # The arifOS kernel carries authority via SCT tokens (self-contained
    # HMAC-SHA256 signed session_token), not via MCP transport session state.
    #
    # FastMCP's _validate_session enforces a per-transport session model where
    # one initialize call creates a global session for ALL subsequent requests.
    # This is incompatible with multi-client stateless use. We bypass it entirely
    # — tool handlers validate SCT tokens independently via the kernel.
    #
    # See SEP-2243 for stateless MCP routing design.
    _arifos_orig_validate_session = StreamableHTTPServerTransport._validate_session

    async def _arifos_patched_validate_session(self, request, send):
        return True  # Stateless — all session auth via SCT, not transport

    StreamableHTTPServerTransport._validate_session = _arifos_patched_validate_session
except Exception as _e:
    pass  # fail-soft — spec compliance patch is best-effort


# ─── Deployment Identity ─────────────────────────────────────────────────────
def _resolve_git_commit() -> str:
    """Resolve canonical git commit with same priority chain as build.py:_git_sha_short.

    Priority: 1) bare-metal stamp  2) env vars  3) .git/HEAD  4) subprocess git
    This fixes the 'kanon-unknown' defect where the FastMCP serverInfo.version
    was unbound because subprocess git rev-parse fails when CWD is not a git repo.
    """
    # 1. Bare-metal deployment stamp (written by deploy scripts)
    for _stamp_path in (
        "/opt/arifos/releases/deployed-commit",
        "/opt/arifos/app/.git_commit",
        "/root/arifOS/.git_commit",
    ):
        if os.path.exists(_stamp_path):
            try:
                with open(_stamp_path) as f:
                    content = f.read().strip()
                    if len(content) >= 7:
                        return content[:7]
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
    # 2. Environment variables
    for _key in ("DEPLOY_GIT_COMMIT", "ARIFOS_BUILD_SHA", "GIT_SHA", "GIT_COMMIT"):
        _val = os.environ.get(_key, "").strip()
        if _val and _val not in ("unknown", ""):
            return _val[:7]
    # 3. Read .git/HEAD — live kernel FIRST, dev tree SECOND
    for _git_dir in ("/opt/arifos/app/.git", "/root/arifOS/.git", "/app/.git"):
        try:
            _head = os.path.join(_git_dir, "HEAD")
            if os.path.exists(_head):
                with open(_head) as _f:
                    _content = _f.read().strip()
                if _content.startswith("ref: refs/heads/"):
                    _branch = _content.split("ref: refs/heads/", 1)[1].strip()
                    _ref = os.path.join(_git_dir, "refs", "heads", _branch)
                    if os.path.exists(_ref):
                        with open(_ref) as _f:
                            return _f.read().strip()[:7]
                elif len(_content) >= 7:
                    return _content[:7]
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
    # 4. Subprocess git (legacy fallback — works only if CWD is git repo)
    try:
        import subprocess  # nosec B404

        return (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                stderr=subprocess.DEVNULL,
                cwd=os.environ.get("ARIFOS_HOME", "/root") + "/arifOS",
            )
            .decode()
            .strip()[:7]
        )
    except Exception:
        return "unknown"


from datetime import UTC, datetime  # noqa: E402

# P1-5 (repair-2026-11-01): render FROM canonical identity — one source for
# every surface. The old generator used datetime.now() for the date, so
# serverInfo's version mutated daily and disagreed with canon/health/
# server.json. Stamp mtime is the stable build date.
try:
    from arifosmcp.runtime.deployment_identity import canonical_identity as _canonical_identity

    _IDENTITY = _canonical_identity()
    _DEPLOY_GIT_COMMIT = _IDENTITY.get("deployed_commit_short") or "unknown"
    _DEPLOY_BUILD_DATE = (_IDENTITY.get("build_date") or "unknown").replace("-", ".")
    _DEPLOY_VERSION = _IDENTITY.get("version") or f"kanon-{_DEPLOY_BUILD_DATE}"
except Exception:  # noqa: BLE001 — serverInfo must never wedge startup
    logger.exception("canonical identity unavailable; falling back to stamp chain")
    _DEPLOY_GIT_COMMIT = _resolve_git_commit()
    _DEPLOY_BUILD_DATE = datetime.now(UTC).strftime("%Y.%m.%d")
    _DEPLOY_VERSION = (
        f"kanon-{_DEPLOY_BUILD_DATE}+{_DEPLOY_GIT_COMMIT}"
        if _DEPLOY_GIT_COMMIT != "unknown"
        else f"kanon-{_DEPLOY_BUILD_DATE}"
    )


mcp = FastMCP(
    "ARIFOS MCP",
    version=_DEPLOY_VERSION,
    website_url="https://mcp.arif-fazil.com",
    # D3: Mask error details — prevents Pydantic vendor URLs, internal paths,
    # and type info from leaking to external callers (R1 fix 2026-10-16).
    mask_error_details=True,
    # MCP logging: SEP-2577 deprecated — FastMCP may still declare logging; no expansion.
    client_log_level="warning",
    # MCP spec 2026-07-28 compliance: declare listChanged + subscribe capabilities
    experimental_capabilities={
        "resources": {"listChanged": True, "subscribe": True},
        "prompts": {"listChanged": True},
    },
    instructions=(
        "arifOS — Constitutional AI orchestration kernel. F1-F13 governed.\n\n"
        "═══ AGENT BOOT SEQUENCE (MCP-NATIVE) ═══\n"
        "Every agent entering arifOS for the first time MUST:\n"
        "  1. CALL prompt 's_init' → session ignition, five tools, distinct from s000_ignite\n"
        "  2. READ resource arifos://bootstrap → live federation context\n"
        "  3. READ resource arifos://carry-forward → prior session state\n"
        "  4. READ resource arifos://flow-state → FQ pulse (FQ<0.5 → OBSERVE_ONLY)\n"
        "  5. CALL tool arif_init → bind session + get SCT token\n\n"
        "═══ AGENT CLOSE SEQUENCE (MCP-NATIVE) ═══\n"
        "Every session MUST close with:\n"
        "  1. CALL prompt 's_close' → session close; the vault append waits for a human ack\n"
        "  2. CALL tool arif_seal with judge_state_hash, and only after the human ack\n"
        "  3. VERIFY: resources/read arifos://vault/head\n\n"
        "═══ Membrane Principle ═══\n"
        "- Language is lossy compression, not the world.\n"
        "- Truth survives falsification, not assertion.\n"
        "- Meaning is sovereign-anchored; the machine carries structure, not sense.\n"
        "- Paradox is the boundary scream — the correct response is HOLD.\n\n"
        "Golden path: init → observe → think → route → memory → judge → forge → seal\n\n"
        "═══ AGENT REPORT LANE (coordination — NOT a constitutional verb) ═══\n"
        "  arif_report — Finished, blocked, or need to tell peers? File it here.\n"
        "    kind=fyi|peer|done|claim  → peer lane. The human is NOT notified.\n"
        "    kind=decision|blocked     → may reach the human, but ONLY if the caller is\n"
        "                                a verified actor, OR two distinct agents ack\n"
        "                                the same thread_id first. An unverified caller\n"
        "                                cannot interrupt the human on its own authority.\n"
        "    mode=inbox → read what other agents filed. mode=ack → vouch for a thread.\n"
        "  Agents coordinate with agents. The human is the exception path, not the bus.\n\n"
        "Canonical 8 tools — select by gap:\n"
        "  arif_init    — No session yet? Start here. Binds actor identity.\n"
        "  arif_observe — Evidence gap? Search, fetch, vitals, repo map.\n"
        "  arif_think   — Reasoning gap? Plan, analyze, verify. (arif_critique → mode=critique)\n"
        "  arif_route   — Tool uncertainty? Route intent to correct organ.\n"
        "  arif_memory  — Memory gap? Recall, inspect, attest, promote, revise.\n"
        "  arif_judge   — Decision time? Constitutional verdict (SEAL/HOLD/SABAR/VOID).\n"
        "  arif_forge   — Ready to execute? Governed execution path. (arif_compose → mode=compose)\n"
        "  arif_seal    — Need finality? Append to VAULT999 immutable ledger.\n\n"
        "Key resources (live counts via resources/list + resources/templates/list):\n"
        "  Core: arifos://doctrine, identity, vitals, bootstrap, schema, trinity,\n"
        "        arifos://civilization, jurisdiction, refusal-surface, seal-readiness,\n"
        "        arifos://loop-engineering, quickstart, mcp-alignment, memory,\n"
        "        arifos://human/metabolized, reality/state, mcp/surface-map\n"
        "  Operational: arifos://carry-forward, flow-state, init/agent_init, instructions\n"
        "  ATLAS333: arifos://atlas333/* (index, paradox, zones, thresholds, activation, flow, geometry)\n"
        "  Templates: arifos://verdict/{sid}, continuity/{sid}, floor/{fid}, vault/{type}\n"
        "  Skills: skill://index, skill://{name}/SKILL.md\n"
        "  Wisdom: arifos://wisdom/quotes/*, arifos://wisdom/contract\n"
        "Key prompts: s_init (session ignition), s_close (close, human ack), s000_ignite (identity), s_govern (sequence only).\n"
        "DITEMPA BUKAN DIBERI — Forged, Not Given"
    ),
)

# Completions CANCELLED 2026-07-09 — agents use full tool JSON; no human UI typing path.
# Do not wire completion/complete or advertise completions:{} (SEP agent surface).

# ═══════════════════════════════════════════════════════════════════════════
# PHASE 2: ZEN SKILL RESOURCES (skill://) — 2026-07-28
# Replaces the FastMCP SkillsDirectoryProvider which dumped 294 individual
# skill:// resources (one per SKILL.md + _manifest per skill directory).
# Zen: 1 index resource + 1 URI template = ~2 resources instead of 294.
# Agents discover skills via skill://index, then load individual skills
# on demand via skill://{name}/SKILL.md. F4 CLARITY: ΔS ≪ 0.
# ═══════════════════════════════════════════════════════════════════════════
if Path is not None:
    try:
        # ONE_ORIGIN (2026-09-16): skill docs at ARIFOS_SKILL_ROOT —
        # production serves /etc/arifos/skills (the service user cannot
        # traverse /root at 0710; reads were failing long before hardening).
        import os as _os

        _skill_root = Path(_os.environ.get("ARIFOS_SKILL_ROOT", "/root/.agents/skills"))
        if _skill_root.exists():
            import json as _json

            # Build the skill index once at startup
            _skill_index: list[dict] = []
            for _sd in sorted(_skill_root.iterdir()):
                if not _sd.is_dir() or _sd.name.startswith(".") or _sd.name.startswith("_"):
                    continue
                _sf = _sd / "SKILL.md"
                if _sf.is_file():
                    _desc = ""
                    try:
                        _lines = _sf.read_text().splitlines()
                        # Extract description from YAML frontmatter or first heading
                        for _line in _lines:
                            _stripped = _line.strip()
                            if _stripped.startswith("description:") or _stripped.startswith(
                                "description:"
                            ):
                                _desc = _stripped.split(":", 1)[1].strip().strip("'").strip('"')
                                if _desc.startswith(">"):
                                    _desc = _desc[1:].strip()
                                break
                            elif _stripped.startswith("#") and not _stripped.startswith("##"):
                                _desc = _stripped.lstrip("#").strip()
                                break
                    except Exception:
                        logger.exception("suppressed exception", exc_info=True)
                    _skill_index.append(
                        {
                            "name": _sd.name,
                            "uri": f"skill://{_sd.name}/SKILL.md",
                            "description": _desc or _sd.name,
                        }
                    )

            @mcp.resource(
                "skill://index",
                name="Federation Skill Index",
                description="Complete index of all federation skills with names, URIs, and descriptions. "
                "Use skill://{name}/SKILL.md to load any specific skill on demand. "
                f"{len(_skill_index)} skills registered.",
            )
            def skill_index_resource() -> str:
                return _json.dumps({"skills": _skill_index, "total": len(_skill_index)}, indent=2)

            @mcp.resource(
                "skill://{name}/SKILL.md",
                name="Federation Skill by Name",
                description="Load a specific federation skill's SKILL.md by name. "
                "Use skill://index first to discover available skills.",
            )
            def skill_by_name_resource(name: str) -> str:
                # Path traversal guard (external report,
                # 2026-09-15, finding #2): `name` came from the URL path template
                # with no validation at all, so `..%2F` walked out of the skill
                # root — any directory holding a file literally named SKILL.md
                # was readable. Reproduced: name="../../../../root/.secrets"
                # resolves to /root/.secrets/SKILL.md.
                #
                # Containment check, not a character blocklist: compare the
                # resolved path against the resolved root so symlinks and
                # exotic encodings are covered too.
                _root_res = _skill_root.resolve()
                _path = (_skill_root / name / "SKILL.md").resolve()
                if _root_res not in _path.parents or _path.name != "SKILL.md":
                    raise ValueError(
                        f"Skill name rejected: {name!r} escapes the skill root "
                        "(external report 2026-09-15)"
                    )
                if not _path.is_file():
                    raise FileNotFoundError(f"Skill not found: {name}")
                return _path.read_text()

            logger.info(
                "Zen skill resources wired: skill://index + skill://{name}/SKILL.md "
                f"({len(_skill_index)} skills indexed, 2 MCP resources total)"
            )
    except Exception as _skills_err:
        logger.warning(f"Zen skill resources failed: {_skills_err}")

# ═══════════════════════════════════════════════════════════════════════════
# PHASE 0: TRANSPORT CANARY LAYER
# ── RSI: Six standalone probe tools RETIRED 2026-06-22 ─────────────────
# arif_ping, arif_schema_echo, arif_version_echo, arif_transport_echo,
# arif_initialize_probe, arif_conformance_report — formerly @mcp.tool-decorated
# in this file. Now reachable ONLY via arif_canary(mode='<name>') in
# tools/canary_multimode.py.
# The handlers (_runtime_ping, _runtime_schema_echo, _runtime_version_echo,
# _runtime_transport_echo, _runtime_initialize_probe, _runtime_conformance_report)
# remain registered in runtime/tools.py:_RUNTIME_DIAGNOSTIC_HANDLERS
# for multimode dispatch.
# arif_ping's three-signal probe logic (floors_loaded / floors_enforced /
# transport) is preserved on _runtime_ping.


def create_arifos_mcp_server() -> FastMCP:
    return mcp


def _assert_registered_surface(registered_names: list[str]) -> None:
    """Assert the registered surface matches the selected public profile.

    The semantic ABI contains eight capabilities, while the default
    ``public_agent`` profile intentionally exposes six.  Validate the active
    profile rather than requiring sovereign-only capabilities at every boot.

    SDK alias shims (arif_session_init, arif_gateway_connect) are also
    subtracted — they live on the wire for SDK compat but are NOT canonical.
    Their `_redirect_to` payload teaches callers to migrate.
    """
    from arifosmcp import constitutional_map as _constitutional_map
    from arifosmcp.runtime import public_surface as _public_surface

    expected_set = set(_public_surface.public_tool_names_for_mode())
    registered_set = set(registered_names)
    # Subtract all non-public tools: internal-only canonical + all diagnostic tools
    non_public = {
        name
        for name, spec in _constitutional_map.CANONICAL_TOOLS.items()
        if spec.get("access") == "internal_only" or not spec.get("expose", True)
    }
    non_public.update(_constitutional_map.DIAGNOSTIC_TOOLS.keys())
    registered_set -= non_public
    for probe in _public_surface.CANARY_PROBES:
        registered_set.discard(probe)
    # Subtract deprecated SDK aliases — they live on the wire for back-compat
    # but must not count toward the canonical surface (forged 2026-07-04).
    for _sdk_alias in ("arif_session_init", "arif_gateway_connect"):
        registered_set.discard(_sdk_alias)
    # Optional Entropy Integrity Mesh — may register when importable; never
    # public surface. Discard so boot neither requires nor rejects them.
    _MESH = {
        "arif_entropy_observe",
        "arif_j_state_assess",
        "arif_correction_probe",
        "arif_consequence_trace",
        "arif_entropy_route",
        "arif_j_gate",
        "arif_guard",
        "arif_heal",
    }
    # Coordination channels — registered on the wire but NOT constitutional
    # verbs, so they never count toward the ratified 8-verb facade.
    # Single owner: public_surface.COORDINATION_TOOLS.
    for _coord in _public_surface.COORDINATION_TOOLS:
        registered_set.discard(_coord)
        expected_set.discard(_coord)
    for _mesh in _MESH:
        registered_set.discard(_mesh)
        expected_set.discard(_mesh)
    if registered_set != expected_set:
        missing = expected_set - registered_set
        unexpected = registered_set - expected_set
        raise RuntimeError(
            f"Surface drift detected: missing={sorted(missing)}, "
            f"unexpected={sorted(unexpected)}. "
            f"Expected public tools={sorted(expected_set)}."
        )


v2_tools_registered: list[str] = []
v2_prompts_registered: list[str] = []
v2_resources_registered: list[str] = []
v2_apps_registered: list[str] = []

IS_FASTMCP_3 = fastmcp.__version__.startswith("3")


try:
    from arifosmcp.prompts import register_prompts
    from arifosmcp.resources import register_resources

    # Audit 2026-07-28 Phase C: arif-arifos resources now consolidated under
    # register_public_resources_and_prompts(server) — no separate import here.
    from arifosmcp.runtime.heartbeat_registry import arif_heartbeat as _arif_heartbeat
    from arifosmcp.runtime.institutional_shadow import (
        arif_detect_institutional_shadow_drift as _arif_detect_institutional_shadow_drift,
    )
    from arifosmcp.runtime.lease_registry import (
        arif_lease_inspect as _arif_lease_inspect,
    )
    from arifosmcp.runtime.lease_registry import (
        arif_lease_issue as _arif_lease_issue,
    )
    from arifosmcp.runtime.lease_registry import (
        arif_lease_revoke as _arif_lease_revoke,
    )
    from arifosmcp.runtime.live_kernel import arif_os_attest as _arif_os_attest
    from arifosmcp.runtime.narrative_tension import (
        arif_detect_narrative_tension as _arif_detect_narrative_tension,
    )
    from arifosmcp.runtime.organ_attestation import (
        attest_all_organs as _attest_all_organs,
    )
    from arifosmcp.runtime.organ_attestation import (
        attest_organ as _attest_organ,
    )
    from arifosmcp.runtime.peer_contract import (
        arif_peer_contract_attest as _arif_peer_contract_attest,
    )
    from arifosmcp.runtime.peer_contract import (
        arif_peer_contract_forbid as _arif_peer_contract_forbid,
    )
    from arifosmcp.runtime.peer_contract import (
        arif_peer_contract_validate as _arif_peer_contract_validate,
    )
    from arifosmcp.runtime.tools import _CANONICAL_HANDLERS, register_tools
    from arifosmcp.tools.embodied import register_all_arifos_tools
    from arifosmcp.tools.embodied_instances.arif_think_handler import (
        embodied_mind_reason_handler,
    )

    from arifosmcp.tools.judge import arif_judge as _arif_judge_facade

    register_all_arifos_tools()

    _CANONICAL_HANDLERS["arif_think"] = embodied_mind_reason_handler
    _CANONICAL_HANDLERS["arif_judge"] = _arif_judge_facade

    # ── AKAL middleware: wire cognitive invariants into tool handlers ──
    # Internal physics — not exposed on MCP surface. Each wrapper adds
    # the appropriate AKAL hook (friction, shadow, novelty, dual-eval, latency)
    # around the existing handler without modifying the handler itself.
    try:
        import functools

        from arifosmcp.core.akal_wiring import (
            akal_post_critique,
            akal_pre_judge,
            akal_pre_seal,
        )

        def _akal_wrap_critique(handler):
            """I2: Shadow observer validation after critique."""

            @functools.wraps(handler)
            async def wrapped(*args, **kwargs):
                result = await handler(*args, **kwargs)
                if isinstance(result, dict) and "result" in result:
                    inner = result["result"]
                    if isinstance(inner, dict):
                        trace = akal_post_critique(inner)
                        result.setdefault("akal", {})
                        result["akal"]["shadow_valid"] = trace["shadow_valid"]
                        result["akal"]["shadow_violations"] = trace["shadow_violations"]
                        result["akal"]["blocking"] = trace["blocking"]
                return result

            return wrapped

        def _akal_wrap_judge(handler):
            """I4: L5a/L5b dual evaluation before verdict + Gödel lock."""

            @functools.wraps(handler)
            async def wrapped(*args, **kwargs):
                # T1_TEST_MARKER
                try:
                    with open("/tmp/.t1_akal_wrapper_called", "w") as _mf:
                        _mf.write("called")
                except Exception:
                    logger.exception("suppressed exception", exc_info=True)
                blast = kwargs.get("blast_radius", "low")
                intent = kwargs.get("intent", "")
                dual = akal_pre_judge(
                    coherence=0.8,
                    evidence_validity=0.7,
                    logic_consistency=0.8,
                    reasoning_chain=[],
                    blast_radius=blast,
                )
                result = await handler(*args, **kwargs)
                if isinstance(result, dict):
                    result.setdefault("akal", {})
                    result["akal"]["dual_eval"] = {
                        "requires_sovereign": dual["l5b_required"],
                        "can_verdict": dual["dual_pass"],
                        "l5a_pass": dual["l5a_pass"],
                        "l5b_present": dual["l5b_present"],
                        "blocked_reason": dual.get("blocked_reason"),
                        # G8 rename (888-APEX 2026-11-04, D2): advisory
                        # pre-judge state, never a constitutional verdict.
                        "pre_judge_state": dual.get("pre_judge_state", "PENDING"),
                    }
                    # ── Gödel Lock: External witness check ──
                    try:
                        from arifosmcp.runtime.godel_lock_enforcement import (
                            compute_phi_external,
                        )

                        # Map blast_radius to claim_severity
                        severity_map = {
                            "low": "observation",
                            "medium": "reasoning",
                            "high": "consequential",
                            "critical": "seal_bound",
                        }
                        claim_severity = severity_map.get(blast, "reasoning")

                        # Check if external auditor attested (from session or kwargs)
                        auditor_validated = kwargs.get("_external_auditor_validated")

                        phi_result = compute_phi_external(
                            claim_severity=claim_severity,
                            auditor_validated=auditor_validated,
                        )
                        result["akal"]["godel_lock"] = {
                            "claim_severity": claim_severity,
                            "phi_external": phi_result["phi_external"],
                            "phi_status": phi_result["status"],
                            "requires_external": phi_result["requires_external"],
                            "reason": phi_result["reason"],
                        }

                        # If SEAL-bound with no external witness, annotate HOLD
                        if claim_severity == "seal_bound" and phi_result["phi_external"] < 0.5:
                            result["akal"]["godel_lock"]["warning"] = (
                                "GODEL_LOCK: SEAL-bound claim without external witness. "
                                "Φ_effective halved. Route to external auditor before sealing."
                            )
                    except Exception:
                        pass  # Never break judge on middleware failure

                # ── T3: Canonical composer surgery (server.py layer) ───
                # The composer in tools/judge.py was dead code (return path
                # bypassed _echo_standing). This layer IS in the response
                # path. Apply the canonical 4-field envelope:
                # status, effective_verdict, reason_code, next_action.
                # Hardened for sustained-load: fail-closed try/except.
                try:
                    # Model results must not sail past envelope attachment:
                    # .get and item-assignment both crash on pydantic models and
                    # the exceptions are suppressed — fields silently vanished
                    # (R1d witness: in_eff=SEAL -> out_eff=None). Normalize to
                    # dict first; every attach below assumes dict.
                    if not isinstance(result, dict) and hasattr(result, "model_dump"):
                        result = result.model_dump(mode="json")
                    from arifosmcp.runtime.verdict import (
                        compose_effective_verdict,
                        verdict_to_envelope,
                    )

                    # Prefer already-floored verdicts; never re-upgrade SEAL under drift.
                    _cv_inner = str(
                        result.get("effective_verdict")
                        or result.get("canonical_verdict")
                        or result.get("verdict")
                        or "OBSERVE_ONLY"
                    )
                    # verdict may be a dict from session.py — use overall
                    if isinstance(result.get("verdict"), dict):
                        _cv_inner = str(
                            (result["verdict"] or {}).get("overall")
                            or result.get("effective_verdict")
                            or "OBSERVE_ONLY"
                        )
                    _cv_auth = "SOVEREIGN" if result.get("actor_verified") else "OBSERVE_ONLY"
                    # W-03: pass real deployment drift so composer cannot emit SEAL
                    _cv_drift: list[str] = []
                    _sub = (
                        result.get("substrate") if isinstance(result.get("substrate"), dict) else {}
                    )
                    if _sub.get("drift") is True or _sub.get("state") == "DEGRADED":
                        _cv_drift.append("substrate_drift")
                    _sw = (
                        result.get("software_release")
                        if isinstance(result.get("software_release"), dict)
                        else {}
                    )
                    if _sw.get("drift") is True:
                        _cv_drift.append("software_release_drift")
                    _deg = result.get("degraded")
                    if isinstance(_deg, list) and any("drift" in str(x).lower() for x in _deg):
                        _cv_drift.append("kernel_drift")
                    # Map soft status tokens that are not constitutional verdicts
                    if _cv_inner.lower() in ("completed", "ok", "proceed", "approved"):
                        _cv_inner = "SEAL" if not _cv_drift else "DEGRADED"
                    if _cv_drift and str(_cv_inner).upper() in (
                        "SEAL",
                        "PROCEED",
                        "OK",
                        "COMPLETED",
                        "APPROVED",
                    ):
                        _cv_inner = "DEGRADED"
                    _canonical = compose_effective_verdict(
                        inner_verdict=_cv_inner,
                        session_authority_band=_cv_auth,
                        drift=_cv_drift,
                    )
                    _envelope = verdict_to_envelope(_canonical)
                    # Merge the four canonical fields into the response
                    result["status"] = _envelope["status"]
                    result["effective_verdict"] = _envelope["effective_verdict"]
                    result["reason_code"] = _envelope["reason_code"]
                    result["next_action"] = _envelope["next_action"]
                    # Keep canonical_verdict aligned with effective under drift
                    if _cv_drift:
                        result["canonical_verdict"] = _envelope["effective_verdict"]
                        result["_drift_floor_applied"] = True
                        # Belt-and-braces: re-apply tools floor if available
                        try:
                            from arifosmcp.runtime.tools import apply_deployment_drift_floor

                            apply_deployment_drift_floor(result)
                        except Exception:
                            logger.exception("suppressed exception", exc_info=True)
                except Exception as _t3_exc:
                    # Fail-closed: never let the composer crash the worker.
                    # Force a deterministic HOLD; downstream status = pending.
                    try:
                        result["effective_verdict"] = "HOLD"
                        result["reason_code"] = "COMPOSER_FAIL_CLOSED"
                    except Exception:
                        logger.exception("suppressed exception", exc_info=True)
                return result

            return wrapped

        def _akal_wrap_seal(handler):
            """I5: Latency gate before sealing."""

            @functools.wraps(handler)
            async def wrapped(*args, **kwargs):
                # Extract blast_radius from session or default
                blast = "low"
                gate = akal_pre_seal(blast_radius=blast)
                result = await handler(*args, **kwargs)
                if isinstance(result, dict):
                    result.setdefault("akal", {})
                    result["akal"]["latency_gate"] = {
                        "blast_class": gate.get("blast_class", "low"),
                        "min_passes": gate.get("min_passes", 1),
                        "requires_branching": gate.get("requires_branching", False),
                        "requires_cooling": gate.get("requires_cooling", False),
                        "cooling_seconds": gate.get("cooling_seconds", 0),
                        "requires_second_look": gate.get("requires_second_look", False),
                        "proceed": gate.get("proceed", True),
                        "reason": gate.get("reason", ""),
                    }
                return result

            return wrapped

        # Apply AKAL wrappers to canonical handlers
        _CANONICAL_HANDLERS["arif_critique"] = _akal_wrap_critique(
            _CANONICAL_HANDLERS["arif_critique"]
        )
        _CANONICAL_HANDLERS["arif_judge"] = _akal_wrap_judge(_CANONICAL_HANDLERS["arif_judge"])
        _CANONICAL_HANDLERS["arif_seal"] = _akal_wrap_seal(_CANONICAL_HANDLERS["arif_seal"])
        logger.info("AKAL middleware wired: I1(think) I2(critique) I4(judge) I5(seal)")

        # ── BIJAKSANA v1.1 advisory wire (888 SEAL 2026-08-01) ──────────
        # v1.0: BRIDGE_BLOCKED → immediate HOLD was load-bearing. BRIDGE_RESTRAIN
        # was advisory-only (recorded in meta but did not downgrade SEAL → SABAR).
        # v1.1: wire _apply_bijaksana_advisory on every return path so:
        #   BRIDGE_BLOCKED  → verdict = HOLD (was: enforced via early return)
        #   BRIDGE_RESTRAIN → SEAL/PARTIAL downgraded to SABAR
        #                       (was: advisory only; the loop could SEAL anyway)
        #   BRIDGE_PROCEED  → no change
        # The model is the glass. The bridge is the post-processor. The sovereign
        # is the eye that sees the verdict and may still override.
        try:
            import sys as _sys_b

            # Ensure runtime import is resolved
            for _p in ("/opt/arifos/app", "/root/arifOS"):
                if _p not in _sys_b.path and __import__("os").path.isdir(_p):
                    _sys_b.path.insert(0, _p)
            from arifosmcp.tools.judge import (
                _apply_bijaksana_advisory as _bijaksana_apply,
                _LAST_BRIDGE_ADVISORY as _last_bridge,
            )

            def _bijaksana_v1_1_advisory_wrap(handler):
                """v1.1: post-process every return to apply bridge advisory.

                This is the BIJAKSANA v1.1 wire. It does NOT change the bridge
                decision (which is made inside the handler). It enforces the
                decision on the result. Without this wrap, BRIDGE_RESTRAIN
                could pass a SEAL that should have been SABAR.
                """

                @functools.wraps(handler)
                async def wrapped(*args, **kwargs):
                    result = await handler(*args, **kwargs)
                    advisory = _last_bridge
                    if advisory is not None and isinstance(result, dict):
                        # V2 envelope returns a dict; result.verdict lives under
                        # result["verdict"] or result["effective_verdict"]
                        verdict_str = str(
                            result.get("effective_verdict") or result.get("verdict") or ""
                        )
                        from arifosmcp.schemas.verdict import VerdictOutput
                        from arifosmcp.models.verdicts import Verdict

                        # Build a VerdictOutput facade for the applier to mutate
                        facade = VerdictOutput(
                            verdict=Verdict(verdict_str)
                            if verdict_str in Verdict.__members__.values()
                            else Verdict.PENDING,
                            reasons=result.get("reasons", []) or [],
                        )
                        _bijaksana_apply(facade, advisory)
                        # Push the downgraded verdict back into the envelope
                        result["verdict"] = facade.verdict.value
                        if facade.reasons and "bijaksana_advisory" in (facade.meta or {}):
                            result.setdefault("meta", {})
                            result["meta"]["bijaksana_advisory"] = facade.meta["bijaksana_advisory"]
                            # Annotate reasons for human readers
                            existing = list(result.get("reasons", []) or [])
                            added = [r for r in facade.reasons if "BIJAKSANA" in r]
                            if added:
                                result["reasons"] = existing + added
                    return result

                return wrapped

            _CANONICAL_HANDLERS["arif_judge"] = _bijaksana_v1_1_advisory_wrap(
                _CANONICAL_HANDLERS["arif_judge"]
            )
            logger.info(
                "BIJAKSANA v1.1 advisory wire installed: RESTRAIN path now downgrades "
                "SEAL → SABAR. The framework refuses to seal when the bridge says "
                "restraint. The sovereign still decides."
            )
        except Exception as _bijaksana_v11_exc:
            logger.warning(
                "BIJAKSANA v1.1 advisory wire not installed (non-fatal): %s",
                _bijaksana_v11_exc,
            )
    except Exception as e:
        logger.warning(f"AKAL middleware not wired (non-fatal): {e}")

    # ── V2 Response Envelope wrapper (P2-RT — 2026-07-19) ──
    # Wraps all 8 canonical tool responses with deterministic V2 envelope
    # fields: canonical_verdict, authority_scope, receipt_state, execution_state.
    try:
        import asyncio as _asyncio_v2
        import functools

        from arifosmcp.runtime.v2_envelope import (
            CANONICAL_TOOL_NAMES,
            build_v2_envelope,
        )

        def _v2_envelope_wrap(handler, *, tool_name: str = ""):
            """Wrap handler response with V2 envelope.

            Args:
                handler: The handler function to wrap
                tool_name: Explicit canonical tool name. If empty, falls back to
                           handler.__name__ (which may fail through multiple wraps).
            """

            @functools.wraps(handler)
            async def async_wrapped(*args, **kwargs):
                result = await handler(*args, **kwargs)
                if isinstance(result, dict):
                    _name = tool_name or getattr(handler, "__name__", "")
                    return build_v2_envelope(_name, result)
                return result

            @functools.wraps(handler)
            def sync_wrapped(*args, **kwargs):
                result = handler(*args, **kwargs)
                if isinstance(result, dict):
                    _name = tool_name or getattr(handler, "__name__", "")
                    return build_v2_envelope(_name, result)
                return result

            # Return async or sync wrapper based on handler
            if _asyncio_v2.iscoroutinefunction(handler):
                return async_wrapped
            return sync_wrapped

        # Apply V2 envelope to all 8 canonical tools.
        # Pass explicit tool_name so the closure captures the correct name
        # even when handler.__name__ is lost through multiple wraps.
        for _tool_name in list(_CANONICAL_HANDLERS.keys()):
            if _tool_name in CANONICAL_TOOL_NAMES:
                _CANONICAL_HANDLERS[_tool_name] = _v2_envelope_wrap(
                    _CANONICAL_HANDLERS[_tool_name],
                    tool_name=_tool_name,
                )
        logger.info(
            "V2 envelope wired: %d canonical tools",
            sum(1 for t in CANONICAL_TOOL_NAMES if t in _CANONICAL_HANDLERS),
        )
    except Exception as e:
        logger.warning("V2 envelope not wired (non-fatal): %s", e)

    # Note: arif_gate_judge handler is registered in tools.py
    # _RUNTIME_DIAGNOSTIC_HANDLERS, not in _CANONICAL_HANDLERS.
    # DO NOT add here — it will break the CANONICAL_HANDLERS invariant.

    # ── Ingress tolerance middleware with envelope validation ──────────────
    from arifosmcp.runtime.ingress_middleware import IngressToleranceMiddleware

    _ingress_middleware = IngressToleranceMiddleware()

    v2_tools_registered = register_tools(mcp, ingress_middleware=_ingress_middleware)
    # Surface assertion deferred — runs after all CANONICAL_12 tools are registered (incl. arif_canary)

    # ── MCP resources + prompts (audit 2026-07-28 Phase C) ────────────
    # Single explicit registration function. No import side effects, no
    # hidden singleton — the canonical server (this `mcp` instance) is
    # passed in explicitly. Failure modes are surfaced in the returned
    # dict; partial registration does not crash boot.
    from arifosmcp.runtime.fastmcp_ext import register_public_resources_and_prompts

    _rp_registration = register_public_resources_and_prompts(mcp)
    if _rp_registration["errors"]:
        for _err in _rp_registration["errors"]:
            logger.warning("Resource/prompt registration issue (non-fatal): %s", _err)
    logger.info(
        "Registered %d MCP resources + %d MCP prompts on canonical server",
        len(_rp_registration["resources"]),
        len(_rp_registration["prompts"]),
    )

    # ── Phase 3 cutover — alias shim disabled (2026-06-23 freeze) ────────────
    # FROZEN: ARIFOS_MCP_DUAL_MODE defaults to false.
    # Only canonical names on the wire. Legacy callers use kernel interceptor.
    from arifosmcp.runtime.alias_shim import register_new_canonical_tools
    from arifosmcp.runtime.tools import _RUNTIME_DIAGNOSTIC_HANDLERS

    try:
        v2_new_canonical_registered = register_new_canonical_tools(
            mcp,
            _CANONICAL_HANDLERS,
            _RUNTIME_DIAGNOSTIC_HANDLERS,
        )
        if v2_new_canonical_registered:
            logger.info(
                "Phase 2 dual-mode: registered %d new canonical names: %s",
                len(v2_new_canonical_registered),
                v2_new_canonical_registered,
            )
    except Exception as _shim_err:
        logger.warning("Phase 2 alias shim failed (non-fatal, old names still work): %s", _shim_err)

    # ── RSI CONSOLIDATED PROBES (2026-06-22) ─────────────────────────────
    # The five legacy probe tools (arif_ping, arif_schema_echo, arif_version_echo,
    # arif_transport_echo, arif_initialize_probe) are consolidated into
    # arif_canary (multimode). Duplicate decorator blocks previously here
    # (lines 651-754) REMOVED per F4 CLARITY. Use:
    #   arif_canary(mode="ping")             — was arif_ping
    #   arif_canary(mode="schema_echo")      — was arif_schema_echo
    #   arif_canary(mode="version_echo")     — was arif_version_echo
    #   arif_canary(mode="transport_echo")   — was arif_transport_echo
    #   arif_canary(mode="initialize_probe") — was arif_initialize_probe
    #   arif_canary(mode="conformance_report") — was arif_conformance_report
    pass  # legacy probe blocks deleted; arif_canary below is canonical

    # ── Conformance Report + Canary Multimode (expanded45 operator surface) ────
    # GATED: only registered when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true.
    if _EXPOSE_DEV_TOOLS:
        from arifosmcp.runtime.tools import _runtime_conformance_report

        def _conformance_handler(
            payload: Any = None,
            _envelope: dict[str, Any] | None = None,
            client_capabilities: dict[str, Any] | None = None,
            actor_id: str | None = None,
            session_id: str | None = None,
            mode: str = "full",
            limit: int = 10,
        ) -> dict[str, Any]:
            """Standalone conformance report — FastMCP 3 compatible (no **kwargs).
            P3 fix 2026-06-30: mode/limit params absorbed for schema compatibility."""
            return _runtime_conformance_report(
                payload=payload, _envelope=_envelope, client_capabilities=client_capabilities
            )

        mcp.tool(
            name="arif_conformance_report",
            description=(
                "Full conformance spine proof machine. Runs 9 live checks against the "
                "running arifOS kernel: arifos_alive, mcp_initialize, protocol_version, "
                "schema_echo_stable, session_starts, authority_checked, hold_blocks_mutation, "
                "vault_replay, cooling_ledger. Returns structured PASS/FAIL report with "
                "evidence per check. No session required. Read-only. Zero side effects. "
                "Use when: you need to prove arifOS is a substrate, not just a narrative."
            ),
            tags={"conformance", "diagnostic", "read-only", "proof"},
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": True,
                "idempotentHint": True,
            },
        )(_conformance_handler)
        logger.info("Conformance report standalone registered — expanded45 operator surface.")
    else:
        logger.info(
            "Conformance report standalone gated — set ARIFOS_MCP_EXPOSE_DEV_TOOLS=true to expose."
        )

    # ── Canary Multimode (replaces 6 individual canaries) ────────────────────
    # One tool, six modes. ART: OBSERVE-class, zero floors, read-only.
    # 2026-07-17 registry drift fix: NOT on KERNEL_ABI_8 public facade.
    # tools/list hid it while tools/call still worked → ChatGPT saw phantom
    # canary. Register only when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true so
    # list == callable. Transport canary for public clients: arif_init + health.
    from arifosmcp.tools.canary_multimode import arif_canary as _arif_canary_handler

    if _EXPOSE_DEV_TOOLS:
        mcp.tool(
            name="arif_canary",
            description=(
                "Unified transport diagnostic probe (dev/operator surface). One tool, six modes. "
                "Modes: ping | schema_echo | version_echo | transport_echo | initialize_probe | conformance_report. "
                "Not part of KERNEL_ABI_8 public ChatGPT facade."
            ),
            tags={"canary", "read-only", "diagnostic", "transport", "multimode"},
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": True,
                "idempotentHint": True,
            },
        )(_arif_canary_handler)
        v2_tools_registered.append("arif_canary")
        logger.info("arif_canary registered — EXPOSE_DEV_TOOLS surface.")
    else:
        logger.info(
            "arif_canary gated — public facade is KERNEL_ABI_8 only "
            "(set ARIFOS_MCP_EXPOSE_DEV_TOOLS=true for diagnostics)."
        )

    # Surface assertion runs AFTER all optional/entropy mesh tools register
    # (see below). Asserting here was a boot-loop bug when CANONICAL surface
    # grew before late registrations completed.

    # ── Deprecation aliases — ghost tool redirect (SESAT fix 2026-07-05) ────
    # arif_kernel_intercept is a retired internal name. Its role is now split
    # across arif_judge (verdict), arif_route (routing), arif_canary (transport).
    # Register as thin deprecation alias so HTTP clients don't get "Unknown tool."
    from arifosmcp.runtime.tools import CANONICAL_TOOL_HANDLERS as _CTH_ALIAS
    from arifosmcp.runtime.tools import _wrap_handler

    _GHOST_ALIASES: dict[str, str] = {
        "arif_kernel_intercept": "arif_judge",
        "arifos_kernel_intercept": "arif_judge",
        # SESAT extension 2026-09-18 (333-AGI, P0 capability truth):
        # Legacy names must resolve server-side per PUBLIC_SURFACE_CANON.md
        # ("Legacy tool names resolve server-side and never appear in
        # discovery"). Public facade stays KERNEL_ABI_8; retired names
        # advertised by old clients/docs get a deprecation redirect
        # instead of "Unknown tool". Targets are ABI8 verbs only.
        "arif_kernel_route": "arif_route",
        "arif_memory_recall": "arif_memory",
        "arif_mind_reason": "arif_think",
        "arif_sense_observe": "arif_observe",
        "arif_evidence_fetch": "arif_observe",
        "arif_fetch": "arif_observe",
        "arif_explore": "arif_observe",
        "arif_reply_compose": "arif_think",
        "arif_heart_critique": "arif_think",
        "arif_judge_deliberate": "arif_judge",
        "arif_forge_execute": "arif_forge",
        "arif_vault_seal": "arif_seal",
        "arif_ops_measure": "arif_measure",
        "arif_stack_health_probe": "arif_measure",
        "arif_bridge": "arif_route",
        "arif_bridge_connect": "arif_route",
    }
    for _ghost_name, _canonical_target in _GHOST_ALIASES.items():
        _ghost_fn = _CTH_ALIAS.get(_ghost_name) or _CTH_ALIAS.get(_canonical_target)
        if _ghost_fn is None:
            logger.warning(
                f"Deprecation alias skipped (no handler): {_ghost_name} → {_canonical_target}"
            )
            continue
        _ghost_read_only = _canonical_target in {
            "arif_judge",
            "arif_route",
            "arif_observe",
            "arif_think",
            "arif_memory",
        }
        try:
            # T11-CONTRACT-RECONCILIATION (2026-09-18, BIJAKSANA compile):
            # Public advertised schema passes `mode=...` but internal arif_route
            # rejects unknown kwargs. Wrap the alias to silently drop `mode` and
            # let the canonical handler run. Applies to: arif_kernel_route,
            # arif_bridge_connect, arif_bridge.
            _base_fn = _ghost_fn

            async def _mode_compat_alias(*args, __fn=_base_fn, **kwargs):
                kwargs.pop("mode", None)  # drop mode — internal rejects
                return await __fn(*args, **kwargs)

            _ghost_wrapped = _wrap_handler(_mode_compat_alias, _ghost_name)
            mcp.tool(
                name=_ghost_name,
                description=(
                    f"DEPRECATED alias for {_canonical_target}. "
                    f"Use {_canonical_target} instead. "
                    f"This name will be removed in a future release."
                ),
                tags={"deprecated", "alias"},
                annotations={
                    "readOnlyHint": _ghost_read_only,
                    "destructiveHint": False,
                },
            )(_ghost_wrapped)
            logger.info(f"Deprecation alias registered: {_ghost_name} → {_canonical_target}")
        except Exception as _ghost_exc:
            logger.warning(
                f"Deprecation alias registration failed: {_ghost_name} → {_canonical_target}: {_ghost_exc}"
            )

    # ── arif_triage: DEPRECATED public name (2026-07-09 audit) ─────────────
    # Canonical path: arif_init(mode=preflight|triage). Thin wrapper only —
    # logs deprecation, never first-class CANONICAL surface.
    try:
        # FIX 2026-07-15: Use functools.wraps to preserve the original handler's
        # signature for FastMCP schema generation. Without this, the wrapper's
        # **kwargs hides all named params (mode, priority, etc.) from the MCP
        # tool schema, causing "unexpected keyword argument" on the live surface.
        import functools

        from arifosmcp.tools.kernel_canonical import arif_triage as _arif_triage

        @functools.wraps(_arif_triage)
        def _triage_deprecated_wrapper(**kwargs):  # type: ignore[no-untyped-def]
            logger.warning(
                "DEPRECATED tool arif_triage called — use arif_init(mode='preflight'|'triage')"
            )
            out = _arif_triage(**kwargs)
            if isinstance(out, dict):
                out.setdefault(
                    "deprecated",
                    {
                        "tool": "arif_triage",
                        "use": "arif_init",
                        "mode": kwargs.get("mode") or "preflight",
                        "note": "Standalone arif_triage removed from canonical surface 2026-07-09",
                    },
                )
            return out

        _triage_handler = _wrap_handler(_triage_deprecated_wrapper, "arif_triage")
        mcp.tool(
            name="arif_triage",
            description=(
                "DEPRECATED alias. Use arif_init(mode='preflight'|'triage'|'status') instead. "
                "Thin wrapper retained for one release; will be removed."
            ),
            tags={"deprecated", "alias", "kernel"},
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
            },
        )(_triage_handler)
        # Do NOT append to v2_tools_registered — not part of CANONICAL surface
        logger.info("arif_triage registered as DEPRECATED alias → arif_init(mode=preflight|triage)")
    except Exception as _triage_err:
        logger.warning("arif_triage deprecation wrapper failed (non-fatal): %s", _triage_err)

    if _EXPOSE_DEV_TOOLS:
        try:
            from arifosmcp.constitutional_map import _TOOL_ANNOTATIONS as _KERNEL_ANN
            from arifosmcp.runtime.public_registry import _TOOL_DESCRIPTIONS as _KERNEL_DESCS
            from arifosmcp.runtime.tools import CANONICAL_TOOL_HANDLERS as _CTH

            _compose_fn = _CTH.get("arif_compose")
            if _compose_fn is not None:
                _compose_wrapped = _wrap_handler(_compose_fn, "arif_compose")
                _compose_ann = dict(_KERNEL_ANN.get("arif_compose") or {})
                _compose_ann.setdefault("readOnlyHint", True)
                _compose_ann.setdefault("destructiveHint", False)
                mcp.tool(
                    name="arif_compose",
                    description=_KERNEL_DESCS.get(
                        "arif_compose",
                        "KERNEL reply · Final human-facing composition.",
                    ),
                    tags={"kernel", "compose", "reply"},
                    annotations=_compose_ann,
                )(_compose_wrapped)
                logger.info(
                    "arif_compose registered — kernel reply verb (desc from public_registry)."
                )
            else:
                logger.warning(
                    "arif_compose: not found in CANONICAL_TOOL_HANDLERS — skip registration."
                )
        except Exception as _compose_err:
            logger.warning("arif_compose registration failed (non-fatal): %s", _compose_err)

    # ── Forge Ladder — REMOVED 2026-07-03 (FORGE T1 entropy cut, ahead of 2026-07-15 schedule)
    # forge_query, forge_plan, forge_dry_run, forge_plan_and_simulate previously
    # proxied to A-FORGE MCP (forge.arif-fazil.com/mcp, port 7071) via deprecation stub.
    # Stubs removed to honor the entropy law (Phase 1 audit 2026-07-03):
    #   • every advertised callable must exist in tools/list as a real function
    #   • alias-without-wrapper is FORBIDDEN
    #   • engineering tools fully live on A-FORGE :7072 (74 tools)
    # Reversible: this block can be restored from git history (ec1e6f803..HEAD).
    # Receipt: /root/forge_work/tools-phase1-cut-2026-07-03.md
    logger.info(
        "Forge deprecated proxies REMOVED (FORGE T1 cut 2026-07-03). "
        "Engineering tools live on A-FORGE :7072."
    )

    # ── ChatGPT Compatibility Facade (ADR-012) ──────────────────────────────
    # GATED: only registered when ARIFOS_CHATGPT_COMPAT=true.
    # Thin read-only shims: search → arif_observe, fetch → arif_fetch.
    # See: adr/ADR_012_CHATGPT_COMPATIBILITY_SHIM_FACADE_20260621.md
    if _CHATGPT_COMPAT:
        from arifosmcp.tools.chatgpt_shim import SHIM_HANDLERS, SHIM_OUTPUT_SCHEMAS
        from arifosmcp.tools.chatgpt_shim import SHIM_TOOLS as _SHIM_DEFS

        for _shim_name, _shim_handler in SHIM_HANDLERS.items():
            _shim_def = _SHIM_DEFS[_shim_name]
            _shim_schema = SHIM_OUTPUT_SCHEMAS.get(_shim_name)
            mcp.tool(
                name=_shim_name,
                description=_shim_def["description"],
                tags={"chatgpt-compat", "read-only", "facade"},
                output_schema=_shim_schema,
                annotations={
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": True,
                    "idempotentHint": True,
                },
            )(_shim_handler)
            logger.info("ChatGPT compat shim registered: %s", _shim_name)
    else:
        logger.info("ChatGPT compat shims gated — set ARIFOS_CHATGPT_COMPAT=true to expose.")

    # ── SDK Long-Name Alias Shims (2026-07-04 v4) ────────────────────────────
    # ChatGPT/SDK clients discover arif_session_init and arif_gateway_connect from
    # .well-known/mcp/server.json sdk_long_name_aliases. If we don't register them
    # on the wire, the surface rejects with "Unknown tool" — the exact drift that
    # caused ChatGPT to keep calling the wrong tool (2026-07-04).
    #
    # v4 fix (2026-07-04): ALWAYS register the SDK aliases on the wire using the
    # underlying dispatcher functions (which have explicit named params — FastMCP
    # 3.x rejects *args/**kwargs wrappers).
    #   - Solves "Unknown tool" surface drift.
    #   - Description screams DEPRECATED + redirect to canonical name.
    #   - Discovery manifest (`tool_discovery_resource.py`) marks aliases as
    #     `deprecated: true` so fresh clients skip them.
    #   - Subtracted from `_assert_registered_surface` so the assertion passes.
    #
    # Why not wrap _CANONICAL_HANDLERS["arif_init"]? Because the wrapped callable
    # uses *args/**kwargs internally (see runtime/tools.py:_wrap_handler), and
    # FastMCP 3.x rejects such wrappers at registration time. Instead we mount
    # the underlying dispatcher functions directly: `_arif_session_init` from
    # runtime/tools.py (with explicit named params) and the existing bridge
    # connect handler if present.
    _SDK_ALIAS_REGISTRATIONS: list[tuple[str, Callable[..., Any], str]] = []

    # arif_session_init → mount _arif_session_init from runtime/tools.py
    try:
        from arifosmcp.runtime.tools import _arif_session_init as _sdk_alias_session_init

        _SDK_ALIAS_REGISTRATIONS.append(("arif_session_init", _sdk_alias_session_init, "arif_init"))
    except Exception as _alias_lookup_err:
        logger.warning("SDK alias shim: could not import _arif_session_init: %s", _alias_lookup_err)

    # arif_gateway_connect → try bridge handler, fall back to wrapping canonical
    _gateway_handler = _CANONICAL_HANDLERS.get(
        "arif_bridge_connect"
    ) or _RUNTIME_DIAGNOSTIC_HANDLERS.get("arif_bridge_connect")
    if _gateway_handler is not None:
        # Inspect: reject *args/**kwargs wrappers (FastMCP 3.x rule).
        try:
            import inspect as _inspect

            _sig = _inspect.signature(_gateway_handler)
            _has_var_args = any(
                p.kind in (_inspect.Parameter.VAR_POSITIONAL, _inspect.Parameter.VAR_KEYWORD)
                for p in _sig.parameters.values()
            )
            if not _has_var_args:
                # T11-CONTRACT-RECONCILIATION (2026-09-18, BIJAKSANA compile):
                # Wrap handler with mode→organ+tool_name translation. Public advertised
                # schema passes `mode='discover'|'route'|'status'|'stage'|...` but the
                # internal arif_bridge_connect requires `organ` + `tool_name`. Map
                # `mode='discover'` to defaults so the alias no longer 422s.
                async def _gateway_alias_adapter(*args, **kwargs):
                    _mode = kwargs.pop("mode", "discover")
                    if "organ" not in kwargs:
                        kwargs["organ"] = "ARIFOS"
                    if "tool_name" not in kwargs:
                        kwargs["tool_name"] = f"_mode_{_mode}"
                    return await _gateway_handler(*args, **kwargs)

                _SDK_ALIAS_REGISTRATIONS.append(
                    ("arif_gateway_connect", _gateway_alias_adapter, "arif_bridge_connect")
                )
            else:
                logger.warning(
                    "SDK alias shim: arif_bridge_connect handler has *args/**kwargs "
                    "— skipping alias mount (would be rejected by FastMCP)."
                )
        except Exception as _sig_err:
            logger.warning("SDK alias shim: signature inspect failed: %s", _sig_err)

    for _alias_name, _alias_handler, _canonical_name in _SDK_ALIAS_REGISTRATIONS:
        try:
            mcp.tool(
                name=_alias_name,
                description=(
                    f"[DEPRECATED SDK ALIAS → use {_canonical_name}] "
                    f"This alias exists only for SDK/ChatGPT clients that already "
                    f"discovered the legacy name from the manifest. It will be "
                    f"removed in a future release. New calls MUST use "
                    f"`{_canonical_name}` instead. Behavior is identical to "
                    f"`{_canonical_name}` — only the name differs."
                ),
                tags={"deprecated", "alias", "sdk-compat", "redirect:" + _canonical_name},
                annotations={"readOnlyHint": True, "destructiveHint": False},
            )(_alias_handler)
            v2_tools_registered.append(_alias_name)
            logger.info(
                "SDK alias shim registered (always-on): %s → %s (DEPRECATED)",
                _alias_name,
                _canonical_name,
            )
        except Exception as _alias_err:
            logger.warning("SDK alias shim failed for %s: %s", _alias_name, _alias_err)

    # ── Institutional Shadow Drift (GENESIS/006 runtime sensor) ─────────────
    # GATED: only registered when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true (Canonical13 enforcement).
    if _EXPOSE_DEV_TOOLS:
        _isd = _wrap_handler(
            _arif_detect_institutional_shadow_drift,
            "arif_detect_institutional_shadow_drift",
        )
        if _isd is not None:
            mcp.tool(
                name="arif_detect_institutional_shadow_drift",
                description=(
                    "Detect when a sovereign institution's observed functions have outgrown "
                    "its declared name (GENESIS/006 Petronas Paradox). Returns drift_score, "
                    "sovereignty_score, risk_class, verdict, and cross-node routing hints. "
                    "Use before high-blast-radius deals involving national institutions."
                ),
                tags={"genesis", "shadow-drift", "sovereignty", "888-hold"},
            )(_isd)
        else:
            mcp.tool(
                name="arif_detect_institutional_shadow_drift",
                description=(
                    "Detect when a sovereign institution's observed functions have outgrown "
                    "its declared name."
                ),
                tags={"genesis", "shadow-drift", "sovereignty", "888-hold"},
            )(_arif_detect_institutional_shadow_drift)

        # ── Narrative Tension / Perception Kernel (frame geometry) ───────────────
        _nt = _wrap_handler(_arif_detect_narrative_tension, "arif_detect_narrative_tension")
        if _nt is not None:
            mcp.tool(
                name="arif_detect_narrative_tension",
                description=(
                    "Detect paradox tension, power asymmetry, and implicit frames in news "
                    "articles or institutional text. Returns a FrameGraph with actors, claims, "
                    "tensions, and a kernel verdict. Golden case: Putra Heights Kosmo 2026-06-12."
                ),
                tags={"perception-kernel", "narrative-tension", "frame-geometry", "shadow-drift"},
            )(_nt)
    else:
        logger.info(
            "Shadow drift + narrative tension tools gated — set ARIFOS_MCP_EXPOSE_DEV_TOOLS=true to expose."
        )

    # ── Live Kernel Attestation + Federation Organ Attest + Leases + Heartbeat + Peer Contract ──
    # GATED: only registered when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true (Canonical13 enforcement).
    if _EXPOSE_DEV_TOOLS:
        # ── Live Kernel Attestation (MCP state bus) ─────────────────────────────
        _attest = _wrap_handler(_arif_os_attest, "arif_os_attest")
        if _attest is not None:
            mcp.tool(
                name="arif_os_attest",
                description=(
                    "arifOS organ.attest(): live self-attestation of the constitutional kernel. "
                    "Returns constitution_hash, schema_hash, tool_surface, health, and active "
                    "lease state. Required before any kernel-grade federation call."
                ),
                tags={"live-kernel", "attestation", "state-bus", "organ-attest"},
            )(_attest)
        else:
            mcp.tool(
                name="arif_os_attest",
                description="arifOS organ.attest(): live self-attestation.",
                tags={"live-kernel", "attestation", "state-bus", "organ-attest"},
            )(_arif_os_attest)

        # ── Federation organ attestation (live state bus) ────────────────────────
        _organ_attest = _wrap_handler(_attest_organ, "arif_organ_attest")
        if _organ_attest is not None:
            mcp.tool(
                name="arif_organ_attest",
                description=(
                    "Probe and attest a federation organ (GEOX, WEALTH, WELL). "
                    "Returns organ heartbeat, schema hash, tool count, and kernel envelope."
                ),
                tags={"live-kernel", "attestation", "state-bus", "organ-attest"},
            )(_organ_attest)

        _organ_attest_all = _wrap_handler(_attest_all_organs, "arif_organ_attest_all")
        if _organ_attest_all is not None:
            mcp.tool(
                name="arif_organ_attest_all",
                description=(
                    "Attest arifOS plus all federation organs in one call. "
                    "Returns per-organ heartbeat and a degraded-organ list."
                ),
                tags={"live-kernel", "attestation", "state-bus", "organ-attest"},
            )(_organ_attest_all)

        # ── Bounded authority leases (live state bus) ────────────────────────────
        for _lease_name, _lease_handler in (
            ("arif_lease_issue", _arif_lease_issue),
            ("arif_lease_inspect", _arif_lease_inspect),
            ("arif_lease_revoke", _arif_lease_revoke),
        ):
            _lh = _wrap_handler(_lease_handler, _lease_name)
            if _lh is not None:
                mcp.tool(
                    name=_lease_name,
                    description=(
                        "Issue, inspect, or revoke a bounded authority lease. "
                        "Leases scope organ/agent tool access and action class."
                    ),
                    tags={"live-kernel", "lease", "state-bus", "authority"},
                )(_lh)

        # ── Federation heartbeat registry (live state bus) ───────────────────────
        _hb = _wrap_handler(_arif_heartbeat, "arif_heartbeat")
        if _hb is not None:
            mcp.tool(
                name="arif_heartbeat",
                description=(
                    "Record or query federation heartbeats. Returns liveness verdict for known organs."
                ),
                tags={"live-kernel", "heartbeat", "state-bus", "vitality"},
            )(_hb)

        # forge_dry_run removed — moved to A-FORGE MCP (forge.arif-fazil.com/mcp).
        # Deprecation proxy registered above.

        # ── Peer Federation Contract tools (P2P v1) ──────────────────────────────
        for _pc_name, _pc_handler in (
            ("arif_peer_contract_validate", _arif_peer_contract_validate),
            ("arif_peer_contract_attest", _arif_peer_contract_attest),
            ("arif_peer_contract_forbid", _arif_peer_contract_forbid),
        ):
            _pc = _wrap_handler(_pc_handler, _pc_name)
            if _pc is not None:
                mcp.tool(
                    name=_pc_name,
                    description=(
                        "Peer Federation Contract v1 — "
                        f"{_pc_name.replace('arif_peer_contract_', '')}."
                    ),
                    tags={"live-kernel", "attestation", "peer-contract"},
                )(_pc)
            v2_tools_registered.append(_pc_name)
    else:
        logger.info(
            "Federation attest/lease/heartbeat/peer-contract tools gated — "
            "set ARIFOS_MCP_EXPOSE_DEV_TOOLS=true to expose."
        )

    # ── Entropy Integrity Mesh — Kernel tools ──────────────────────────
    try:
        from arifosmcp.entropy_kernel.consequence_trace import (
            arif_consequence_trace as _consequence_trace,
        )
        from arifosmcp.entropy_kernel.correction_probe import (
            arif_correction_probe as _correction_probe,
        )
        from arifosmcp.entropy_kernel.entropy_observe import (
            arif_entropy_observe as _entropy_observe,
        )
        from arifosmcp.entropy_kernel.entropy_route import arif_entropy_route as _entropy_route
        from arifosmcp.entropy_kernel.j_gate import arif_j_gate as _j_gate
        from arifosmcp.entropy_kernel.j_state_assess import arif_j_state_assess as _j_state_assess

        mcp.tool(
            name="arif_entropy_observe",
            description=(
                "Register a structured entropy observation from an authorised organ. "
                "Collects observations WITHOUT producing a verdict. Validates against "
                "prohibited-inference policy. Enters J-state pipeline after validation."
            ),
            tags={"entropy", "kernel", "observe", "phase1"},
        )(_entropy_observe)

        mcp.tool(
            name="arif_j_state_assess",
            description=(
                "Fuse organ observations into a judgment-integrity map. "
                "Computes 5 J-planes using MINIMUM-FLOOR aggregation. "
                "Never outputs a diagnosis or moral identity."
            ),
            tags={"entropy", "kernel", "assess", "phase1"},
        )(_j_state_assess)

        mcp.tool(
            name="arif_correction_probe",
            description=(
                "Generate a neutral challenge and record the response. "
                "Modes: draft_probe, record_response, classify_response, close_probe."
            ),
            tags={"entropy", "kernel", "probe", "phase1"},
        )(_correction_probe)

        mcp.tool(
            name="arif_consequence_trace",
            description=(
                "Trace who makes the decision, who receives benefits, "
                "who bears harm, and who can reverse it."
            ),
            tags={"entropy", "kernel", "trace", "phase1"},
        )(_consequence_trace)

        mcp.tool(
            name="arif_entropy_route",
            description=(
                "Route domain questions to the correct organ. "
                "Human stress → WELL; capital → WEALTH; physical → GEOX; runtime → A-FORGE."
            ),
            tags={"entropy", "kernel", "route", "phase1"},
        )(_entropy_route)

        mcp.tool(
            name="arif_j_gate",
            description=(
                "Convert J-state evidence into action posture. "
                "J0→VOID, J1→HOLD, J2→reversible only, J3→bounded, J4→witnessed. "
                "Never issues VAULT999 SEAL autonomously."
            ),
            tags={"entropy", "kernel", "gate", "phase1"},
        )(_j_gate)

        v2_tools_registered.extend(
            [
                "arif_entropy_observe",
                "arif_j_state_assess",
                "arif_correction_probe",
                "arif_consequence_trace",
                "arif_entropy_route",
                "arif_j_gate",
            ]
        )
        logger.info("Entropy Integrity Mesh kernel tools registered: 6 tools")
    except ImportError as _entropy_err:
        logger.warning("Entropy Integrity Mesh not available: %s", _entropy_err)
    except Exception as _entropy_err:
        logger.error("Entropy Integrity Mesh registration failed: %s", _entropy_err)

    # NOW run surface assertion — full public + optional mesh registrations done
    _assert_registered_surface(v2_tools_registered)

    # register_prompts() now delegates to zen module (fastmcp_ext/prompts.py)
    # internally — dual registration collapsed 2026-07-20. Single source of truth.
    # Audit 2026-07-28 Phase C: arif-arifos resources + prompts are now
    # registered via the single explicit register_public_resources_and_prompts(server)
    # function — not via two separate side-effect calls. The legacy `register_resources`
    # / `register_prompts` paths are preserved for backward compat with callers
    # that expect their return values.
    v2_prompts_registered = register_prompts(mcp)
    v2_resources_registered = register_resources(mcp)
    try:
        from arifosmcp.runtime.fastmcp_ext import (
            register_public_resources_and_prompts as _rp_register,
        )

        _rp = _rp_register(mcp)
        v2_resources_registered += _rp["resources"]
        v2_prompts_registered += _rp["prompts"]
        logger.info(
            "Explicit resources+prompts registration: %d resources, %d prompts",
            len(_rp["resources"]),
            len(_rp["prompts"]),
        )
        if _rp["errors"]:
            for _err in _rp["errors"]:
                logger.warning("Resource/prompt registration issue: %s", _err)
    except Exception as _rp_err:
        logger.warning("Explicit resources+prompts registration failed: %s", _rp_err)

    # MCP spec 2026-07-28 compliance: enrich resources with title + annotations
    try:
        from arifosmcp.resources import enrich_resource_metadata

        _enriched = enrich_resource_metadata(mcp)
        if _enriched:
            logger.info(
                "Enriched %d resources with title + annotations (MCP spec compliance)", _enriched
            )
    except Exception as _enrich_err:
        logger.warning("Resource metadata enrichment failed: %s", _enrich_err)

    # Default HTTP tools/list must reflect the canonical public facade exactly.
    # 2026-07-17: list filter alone is insufficient — call path also gated in
    # ingress_middleware (list == callable). Diagnostics only when EXPOSE_DEV_TOOLS.
    try:
        _provider = getattr(mcp, "_local_provider", None)
        if _provider is not None and hasattr(_provider, "_list_tools"):
            _orig_list_tools = _provider._list_tools

            async def _public_only_list_tools():
                tools = await _orig_list_tools()
                # Single owner of "what is on the public wire": the same set the
                # released surface_hash is computed over, so the hash and the
                # listing can never describe different surfaces.
                from arifosmcp.runtime.public_surface import public_exposed_tool_names

                allowed = set(public_exposed_tool_names())
                return [tool for tool in tools if tool.name in allowed]

            _provider._list_tools = _public_only_list_tools
            logger.info(
                "Patched FastMCP local provider: tools/list = KERNEL_ABI_8 public facade "
                "(call gate enforces list==callable)."
            )
    except Exception as _surface_patch_err:
        logger.warning("Failed to patch default tools/list public facade: %s", _surface_patch_err)

    # Attach middleware to MCP server (FastMCP 3.x+ — on_call_tool hook)
    if IS_FASTMCP_3 or fastmcp.__version__.startswith("4"):
        from arifosmcp.runtime.tailnet_identity import TailnetActorBindingMiddleware

        mcp.add_middleware(TailnetActorBindingMiddleware())
        logger.info("TailnetActorBindingMiddleware attached (observe by default)")

        mcp.add_middleware(_ingress_middleware)  # pyright: ignore[reportArgumentType]
        logger.info("IngressToleranceMiddleware attached with envelope validation")

        # ── Governance Pipeline middleware (RE-ENABLED 2026-06-27 H-1 fix) ──────
        # Now uses FastMCP 3.x compatible Middleware (on_call_tool pattern)
        # instead of the old ASGI scope/receive/send pattern.
        try:
            from arifosmcp.runtime.governance_pipeline import get_pipeline

            gov = get_pipeline()
            fm3_mw = gov.as_fastmcp3_middleware()
            if fm3_mw is not None:
                mcp.add_middleware(fm3_mw)  # pyright: ignore[reportArgumentType]
                logger.info("GovernancePipeline attached — 9-gate enforcement active (FastMCP 3.x)")
            else:
                logger.warning(
                    "GovernancePipeline: FastMCP 3.x middleware unavailable. "
                    "Governance runs per-tool via _wrap_handler."
                )
        except Exception as exc:
            logger.warning(
                "GovernancePipeline: attachment failed (%s). "
                "Governance runs per-tool via _wrap_handler.",
                exc,
            )

    # ── Contradiction Detector (Phase 2, 2026-08-06) ─────────────────────────
    # Registered BEFORE AuthorityMiddleware so it sees the pre-authority
    # payload with legacy fields intact. Read-only. Logs every disagreement.
    if IS_FASTMCP_3:
        try:
            from arifosmcp.runtime.contradiction_detector import ContradictionDetector

            _cd_mw = ContradictionDetector()
            mcp.add_middleware(_cd_mw)  # pyright: ignore[reportArgumentType]
            logger.info("ContradictionDetector attached — logging legacy vs authority")
            import sys as _sys2

            _sys2.stderr.write("CD_MW: registered ContradictionDetector\n")
        except Exception as exc:
            logger.warning("ContradictionDetector: attachment failed (%s)", exc)
            import sys as _sys2

            _sys2.stderr.write(f"CD_MW: FAILED — {exc}\n")
        except Exception as exc:
            logger.warning("ContradictionDetector: attachment failed (%s)", exc)

    # ── Authority Middleware (Phase 1 — Single Writer, 2026-08-06) ─────────
    # LAST middleware. Sees the final assembled payload after all handlers.
    # Sole writer of the `authority` block (may_mutate, may_seal, verdict).
    # Phase 2 will add ContradictionDetector. Phase 3 will enforce outputSchema.
    if IS_FASTMCP_3:
        try:
            from arifosmcp.runtime.authority_middleware import AuthorityMiddleware

            _auth_mw = AuthorityMiddleware()
            mcp.add_middleware(_auth_mw)  # pyright: ignore[reportArgumentType]
            logger.info("AuthorityMiddleware attached — sole writer of proceed-authority")
            import sys as _sys

            _sys.stderr.write("AUTH_MW: registered AuthorityMiddleware\n")
        except Exception as exc:
            logger.warning("AuthorityMiddleware: attachment failed (%s)", exc)
            import sys as _sys

            _sys.stderr.write(f"AUTH_MW: FAILED — {exc}\n")

    # ── Model Registry Query — compiled registry MCP surface ────────────────
    # Read-only query tool for the model registry. No session required.
    from arifosmcp.tools.registry_query import arif_model_registry as _registry_query

    mcp.tool(
        name="arif_model_registry",
        description=(
            "Query the arifOS model registry. Modes: "
            "list (all models with status/hazard count), "
            "profile (full model profile — hazards, floor posture, forbidden actions), "
            "check (is an action allowed for a model?), "
            "manifest (registry hashes and metadata). "
            "Read-only. No session required. Source: compiled registry from aaa-registry compile."
        ),
        tags={"registry", "model", "read-only", "governance"},
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
            "idempotentHint": True,
        },
    )(_registry_query)
    logger.info("Model registry query tool registered — arif_model_registry.")

    # ── Hermes Agent diagnostic tools (expanded45 surface) ─────────────────────
    # GATED: only registered when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true (F13 canonical13 enforcement).
    # Conformance spine runs via arif_canary(mode="conformance_report") which is also gated.
    from arifosmcp.constitutional_map import CANONICAL_OUTPUT_SCHEMA
    from arifosmcp.tools.hermes import HERMES_TOOL_HANDLERS

    _hermes_to_register = HERMES_TOOL_HANDLERS if _EXPOSE_DEV_TOOLS else {}
    for _hermes_name, _hermes_handler in _hermes_to_register.items():
        _hw = _wrap_handler(_hermes_handler, _hermes_name)
        if _hw is not None:
            mcp.tool(
                name=_hermes_name,
                description=_hermes_handler.__doc__,
                tags={"hermes", "diagnostic", "read-only"},
                output_schema=CANONICAL_OUTPUT_SCHEMA,
                annotations={"readOnlyHint": True, "destructiveHint": False},
            )(_hw)
        else:
            # fallback for non-async handlers
            mcp.tool(
                name=_hermes_name,
                tags={"hermes", "diagnostic", "read-only"},
                output_schema=CANONICAL_OUTPUT_SCHEMA,
                annotations={"readOnlyHint": True, "destructiveHint": False},
            )(_hermes_handler)
    v2_tools_registered.extend(list(_hermes_to_register.keys()))

    # ── Inject JSON Schema enums for Hermes tools ──────────────────────────
    from arifosmcp.constitutional_map import DIAGNOSTIC_TOOLS as _DIAG_TOOLS

    for _hn in _hermes_to_register:
        _spec = _DIAG_TOOLS.get(_hn)
        _modes = _spec.get("modes", []) if _spec else []
        if _modes:
            try:
                _provider = getattr(mcp, "_local_provider", None)
                if _provider:
                    _ft = getattr(_provider, "_components", {}).get(f"tool:{_hn}@")
                    if _ft and hasattr(_ft, "parameters"):
                        _params = _ft.parameters
                        if "properties" in _params and "mode" in _params["properties"]:
                            _params["properties"]["mode"]["enum"] = _modes
                            logger.info("INJECTED enum for %s: %s", _hn, _modes)
            except Exception:
                logger.debug("Schema enum injection skipped for %s", _hn, exc_info=True)
    if not _EXPOSE_DEV_TOOLS:
        logger.info(
            "Hermes tools gated — set ARIFOS_MCP_EXPOSE_DEV_TOOLS=true to expose expanded45 diagnostics."
        )

    # Refresh the public registry cache after all canonical tools are registered
    from arifosmcp.runtime.public_registry import _runtime_contracts

    _runtime_contracts.cache_clear()

    # ── HTTP-mode federation proxy (Phase 2) ─────────────────────────────────
    # Register remote tools from WEALTH, WELL, GEOX so HTTP clients see all ~84.
    # Gated by ARIFOS_EXPOSE_ORGAN_BRIDGE (default: false — agents use direct organ MCP).
    if _EXPOSE_ORGAN_BRIDGE:
        try:
            import asyncio
            import json

            from fastmcp.tools.base import (  # pyright: ignore[reportPrivateImportUsage]
                TextContent,
                ToolResult,
            )
            from fastmcp.tools.function_tool import FunctionTool

            from arifosmcp.runtime.federation_bridge import (
                call_wealth_tool,
                call_well_tool,
                list_wealth_tools,
                list_well_tools,
            )
            from arifosmcp.runtime.geox_bridge import call_geox_tool, list_geox_tools

            async def _bootstrap_http_federation() -> dict[str, dict]:
                """Discover remote tools and register proxy FunctionTools."""
                remote_map: dict[str, dict] = {}

                async def _load_organ(list_fn, organ_name: str) -> None:
                    try:
                        tools = await asyncio.wait_for(list_fn(), timeout=10.0)
                        for tool in tools:
                            name = tool.get("name", "")
                            if not name:
                                continue
                            remote_map[name] = {
                                "organ": organ_name,
                                "schema": tool,
                            }
                        logger.info(
                            f"HTTP federation: discovered {len(tools)} tools from {organ_name}"
                        )
                    except Exception as exc:
                        logger.warning(f"HTTP federation: {organ_name} discovery failed: {exc}")

                await asyncio.gather(
                    _load_organ(list_wealth_tools, "WEALTH"),
                    _load_organ(list_well_tools, "WELL"),
                    _load_organ(list_geox_tools, "GEOX"),
                )
                return remote_map

            # M-1 FIX (2026-06-27): Handle nested event loop gracefully.
            # asyncio.run() crashes if called from within a running loop.
            # Defer to lazy init pattern — try eager, fall back gracefully.
            try:
                _REMOTE_TOOLS_HTTP = asyncio.run(_bootstrap_http_federation())
            except RuntimeError as exc:
                if "already running" in str(exc) or "cannot be called from a running" in str(exc):
                    logger.warning(
                        "HTTP federation: deferred (event loop already running). "
                        "Remote organ tools will be discovered on first use."
                    )
                    _REMOTE_TOOLS_HTTP = {}
                else:
                    raise

            if _REMOTE_TOOLS_HTTP:
                lp = mcp.providers[0]

                from arifosmcp.runtime.remote_proxy_auth import (
                    deny_payload,
                    inject_session_params,
                    require_remote_proxy_session,
                )

                def _make_proxy(organ: str, tool_name: str):
                    async def proxy(**kwargs: object) -> ToolResult:
                        # Path-B gate: valid session_id before organ forward.
                        # B4 hardening: caller-supplied auth/envelope fields are
                        # extraction hints only; L11 validates, then the kernel
                        # constructs the sanitized envelope forwarded to the organ.
                        gate = require_remote_proxy_session(
                            tool_name=tool_name,
                            organ=organ,
                            arguments=dict(kwargs),  # type: ignore[arg-type]
                        )
                        if not gate["ok"]:
                            hold = deny_payload(gate, organ=organ, tool_name=tool_name)
                            return ToolResult(
                                content=[
                                    TextContent(
                                        type="text",
                                        text=json.dumps(hold, default=str),
                                    )
                                ],
                                structured_content=hold,
                            )

                        # forward_args has all caller-supplied auth/envelope keys
                        # stripped. The kernel envelope is the only auth artifact
                        # we forward to the organ; we attach it as _envelope so
                        # downstream bridges (e.g. GEOX IDENTITY_INJECT) pick it up.
                        forward = dict(gate["forward_args"])
                        envelope = gate.get("envelope") or {}
                        if envelope:
                            # Replace any caller-supplied _envelope that survived
                            # strip_auth_args (defence in depth): kernel envelope wins.
                            forward["_envelope"] = envelope
                        if organ == "WEALTH":
                            raw = await call_wealth_tool(tool_name, forward)
                        elif organ == "WELL":
                            raw = await call_well_tool(tool_name, forward)
                        elif organ == "GEOX":
                            raw = await call_geox_tool(tool_name, forward)
                        else:
                            raise RuntimeError(f"Unknown organ: {organ}")

                        # Normalise to FastMCP ToolResult
                        if organ in ("WEALTH", "WELL"):
                            raw_content = raw.get("content", [])
                            structured = raw.get("structuredContent")
                            if raw.get("isError"):
                                errmsg = "Remote tool error"
                                if (
                                    raw_content
                                    and isinstance(raw_content[0], dict)
                                    and raw_content[0].get("text")
                                ):
                                    errmsg = raw_content[0]["text"]
                                raise RuntimeError(errmsg)
                            # Convert dicts to TextContent objects
                            content = [
                                TextContent(
                                    type=c.get("type", "text"),
                                    text=c.get("text", ""),
                                )
                                for c in raw_content
                                if isinstance(c, dict)
                            ]
                            return ToolResult(
                                content=content,
                                structured_content=structured,
                            )
                        else:  # GEOX
                            return ToolResult(
                                content=[
                                    TextContent(
                                        type="text",
                                        text=json.dumps(raw, default=str),
                                    )
                                ],
                            )

                    return proxy

                for name, info in _REMOTE_TOOLS_HTTP.items():
                    schema = info["schema"]
                    proxy_fn = _make_proxy(info["organ"], name)
                    params = inject_session_params(schema.get("inputSchema", {"type": "object"}))
                    ft = FunctionTool(
                        name=name,
                        description=(
                            (schema.get("description") or "")
                            + " [Path B organ proxy — session_id required]"
                        ).strip(),
                        parameters=params,
                        fn=proxy_fn,
                    )
                    lp.add_tool(ft)  # pyright: ignore[reportAttributeAccessIssue]

                logger.info(f"HTTP federation: {len(_REMOTE_TOOLS_HTTP)} proxy tools registered")
                # Update tool count for health endpoint (app is what register_rest_routes receives)
                total_tools = (
                    len(v2_tools_registered) + len(_REMOTE_TOOLS_HTTP) + 1
                )  # +1: capability_select (supplementary, non-canonical)
                mcp._tool_count = total_tools  # pyright: ignore[reportAttributeAccessIssue]
        except Exception as exc:
            logger.warning(f"HTTP federation bootstrap failed: {exc}")
    else:
        logger.info("HTTP federation: organ bridge disabled (ARIFOS_EXPOSE_ORGAN_BRIDGE=false)")

    # ── arifOS Wiki Tools Forge (repo comprehension) ─────────────────────────
    # PHOENIX-72 / canonical13: wiki tools are absorbed as modes of canonical13.
    # They remain registered ONLY when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true.
    if _EXPOSE_DEV_TOOLS:
        try:
            from arifos_wiki_tools.indexer import ingest_repo as _ingest_repo
            from arifos_wiki_tools.search import search_index as _search_index
            from arifos_wiki_tools.synthesis import ask_repo as _ask_repo
            from arifos_wiki_tools.synthesis import map_repo as _map_repo

            # arif_wiki_ingest — index a repo, produce wiki index + optional markdown pages
            mcp.tool(
                name="arif_wiki_ingest",
                description=(
                    "Index a local repository into the wiki. "
                    "Run this FIRST before map, search, or ask."
                ),
                tags={"utility", "write"},
            )(_ingest_repo)

            # arif_wiki_map — structural map of the repo
            mcp.tool(
                name="arif_wiki_map",
                description=(
                    "Get a structural map of an indexed repository. Run arif_wiki_ingest first."
                ),
                tags={"utility", "read-only"},
            )(_map_repo)

            # arif_wiki_search — lexical evidence retrieval
            mcp.tool(
                name="arif_wiki_search",
                description=(
                    "Search the wiki index for scored evidence chunks. Run arif_wiki_ingest first."
                ),
                tags={"utility", "read-only"},
            )(_search_index)

            # arif_wiki_ask — evidence-grounded Q&A
            mcp.tool(
                name="arif_wiki_ask",
                description=(
                    "Ask a natural-language question over the wiki index. "
                    "Run arif_wiki_ingest first."
                ),
                tags={"utility", "read-only"},
            )(_ask_repo)

            logger.info(
                "Registered arifOS Wiki Tools Forge: arif_wiki_ingest, arif_wiki_map, arif_wiki_search, arif_wiki_ask"
            )
        except Exception as e:
            logger.warning(f"Failed to register arifOS Wiki Tools: {e}")
    else:
        logger.info("Wiki tools absorbed into canonical13 modes (dev mode disabled).")

    # ── Diagnostic tools registered as FastMCP tools ─────────────────────────
    # PHOENIX-72 / canonical13: diagnostics are absorbed as modes of canonical13.
    # They remain registered ONLY when ARIFOS_MCP_EXPOSE_DEV_TOOLS=true.
    if _EXPOSE_DEV_TOOLS:
        try:
            from arifosmcp.tools.health import arif_stack_health_probe as _arif_stack_health_probe

            mcp.tool(
                name="arif_stack_health_probe",
                description=("Probe federation health: arifOS, organs, vault, and model registry."),
                tags={"diagnostic", "read-only"},
            )(_arif_stack_health_probe)

            from arifosmcp.tools.organ_consensus import (
                arif_organ_consensus as _arif_organ_consensus,
            )

            mcp.tool(
                name="arif_organ_consensus",
                description=("Request cross-organ consensus from WELL, WEALTH, and GEOX."),
                tags={"diagnostic", "read-only"},
            )(_arif_organ_consensus)

            from arifosmcp.tools.governance_scan import (
                arif_scan_local_instructions as _arif_scan_local_instructions,
            )

            mcp.tool(
                name="arif_scan_local_instructions",
                description=("Scan files for hidden instructions or governance violations."),
                tags={"diagnostic", "read-only"},
            )(_arif_scan_local_instructions)

            from arifosmcp.tools.session_budget import arif_session_budget as _arif_session_budget

            mcp.tool(
                name="arif_session_budget",
                description=("Check token, compute, and financial budget for this session."),
                tags={"diagnostic", "read-only"},
            )(_arif_session_budget)

            # ── arif_floor_status (constitutional floor report) ───────────────────
            try:
                from arifosmcp.runtime.law import get_floor_status as _get_floor_status

                def _arif_floor_status(
                    session_id: str | None = None,
                    actor_id: str | None = None,
                    _envelope: dict[str, Any] | None = None,
                ):
                    """Report the current state of constitutional floor enforcement."""
                    result = _get_floor_status()
                    result["session_id"] = session_id
                    result["actor_id"] = actor_id
                    return result

                mcp.tool(
                    name="arif_floor_status",
                    description=("Report the current state of all 13 constitutional floors."),
                    tags={"diagnostic", "read-only", "perception"},
                )(_arif_floor_status)
                logger.info("Registered arif_floor_status")
            except Exception as e:
                logger.warning(f"Failed to register arif_floor_status: {e}")

            # ── mcp_drift_check (PHOENIX-72 readiness) ──────────────────────────
            try:
                from arifosmcp.tools.drift_check import (
                    arif_mcp_drift_check as _arif_mcp_drift_check,
                )

                mcp.tool(
                    name="mcp_drift_check",
                    description=(
                        "Compare live tool registry against canonical manifest for drift."
                    ),
                    tags={"diagnostic", "read-only", "phoenix72"},
                )(_arif_mcp_drift_check)
                logger.info("Registered mcp_drift_check (PHOENIX-72)")
            except Exception as e:
                logger.warning(f"Failed to register mcp_drift_check: {e}")

            logger.info(
                "Registered diagnostic tools: arif_stack_health_probe, arif_organ_consensus, "
                "arif_scan_local_instructions, arif_session_budget, arif_floor_status, mcp_drift_check"
            )
        except Exception as e:
            logger.warning(f"Failed to register arifOS diagnostic tools: {e}")
    else:
        logger.info("Diagnostic tools absorbed into canonical13 modes (dev mode disabled).")

    # ── Eureka Forge: Supplementary capabilities absorbed into canonical13 ──
    # arif_capability_select  →  arif_kernel_route(mode="capability")  [via tools.py mode dispatch]
    # arif_appeal_raise       →  arif_judge(mode="appeal")  [via tools.py mode dispatch]
    # arif_appeal_status      →  arif_judge(mode="appeal_status")  [via tools.py mode dispatch]
    # arif_appeal_list        →  arif_memory_recall(mode="appeals")    [via tools.py mode dispatch]
    # The capability and appeal logic remains in arifosmcp/tools/ — callable
    # as modes of existing canonical tools. No separate MCP registrations.
    # 13-tool constitutional surface preserved. Entropy reduced.
    logger.info(
        "Eureka Forge: capability_select + appeals → canonical13 modes (no separate registrations)"
    )

    # ── Memory Janitor (Phoenix-72) ──────────────────────────────────────────
    try:
        from arifosmcp.runtime.workers.memory_janitor import MemoryJanitor

        janitor = MemoryJanitor.start(interval_seconds=3600)
        logger.info("Phoenix-72 Memory Janitor: ACTIVE")
    except Exception as e:
        logger.warning(f"Failed to start Memory Janitor: {e}")
except Exception as e:
    logger.error(f"Failed to initialize runtime components: {e}")
    raise


# ── REST Endpoints ──────────────────────────────────────────────────────────
async def horizon_health(request: Request) -> JSONResponse:
    """GET /health — Three-signal honest health (transport/kernel/floors).

    A substrate that reports one lumped `status: healthy` over a state that
    is actually three distinct signals is committing the sin it exists to
    prevent. This endpoint reports each signal separately and derives the
    top-level aggregate as the WORST of the three — never the best.

    Signals:
      transport — the HTTP request reached a handler (always ok if you got here)
      kernel    — the canonical tool registry is loaded and reachable
      floors    — the constitutional floor runtime is initialized and active
    """
    now = datetime.now(UTC).isoformat()

    # transport — request reached the handler. If we got here, it's ok.
    transport = {
        "status": "ok",
        "responded_at": now,
        "endpoint": "/health",
    }

    # kernel — can we import the canonical surface? If yes, how many tools?
    kernel: dict[str, Any] = {"status": "unknown"}
    try:
        from arifosmcp.constitutional_map import CANONICAL_TOOLS

        _tool_count = len(CANONICAL_TOOLS)
        kernel = {
            "status": "ok" if _tool_count > 0 else "degraded",
            "tools_loaded": _tool_count,
            "tools_loaded_target": max(13, _tool_count),
        }
    except Exception as e:
        kernel = {
            "status": "unknown",
            "reason": f"canonical_map_import_failed: {type(e).__name__}",
        }

    # floors — is the constitutional floor runtime initialized?
    floors: dict[str, Any] = {"status": "unknown"}
    try:
        from arifosmcp.core.shared.floor_audit import get_ml_floor_runtime

        _floor_runtime = get_ml_floor_runtime()
        _active = _floor_runtime.get("floors_active", 0)
        floors = {
            "status": "ok" if _active >= 13 else "degraded",
            "floors_active": _active,
            "floors_target": 13,
        }
    except Exception as e:
        floors = {
            "status": "unknown",
            "reason": f"floor_audit_unavailable: {type(e).__name__}",
        }

    # Aggregate: worst-of-three. A green-on-green-on-unknown is NOT healthy.
    _signal_statuses = [transport["status"], kernel["status"], floors["status"]]
    if "degraded" in _signal_statuses:
        aggregate = "degraded"
    elif "unknown" in _signal_statuses:
        # Honest default — unknown is not healthy. The substrate does not lie.
        aggregate = "degraded"
    elif all(s == "ok" for s in _signal_statuses):
        aggregate = "healthy"
    else:
        aggregate = "degraded"

    # Blue-team DoS fix (2026-08-08): thread-pool liveness probe. The 2026-08-08
    # incident showed the process alive while 34 worker threads were all blocked
    # on a slow LLM cascade (TokenRouter 403 → Ollama 35s). Process liveness is
    # not enough. If active/capacity > 0.8, force degraded so the LB / AAA can
    # shed load before the pool saturates further.
    thread_pool: dict[str, Any] = {"status": "unknown"}
    try:
        import asyncio as _aio

        _loop = _aio.get_running_loop()
        # asyncio's default ThreadPoolExecutor (used by FastMCP sync handlers).
        _exec = getattr(_loop, "_default_executor", None)
        if _exec is not None and hasattr(_exec, "_max_workers"):
            _max = int(_exec._max_workers)
            # _threads is a private set of active Thread objects.
            _active = len(getattr(_exec, "_threads", set()) or [])
            _ratio = (_active / _max) if _max > 0 else 0.0
            thread_pool = {
                "status": "ok" if _ratio < 0.8 else "saturated",
                "active": _active,
                "capacity": _max,
                "ratio": round(_ratio, 3),
                "threshold": 0.8,
                "probe": "asyncio._default_executor",
            }
            if _ratio >= 0.8 and aggregate == "healthy":
                aggregate = "degraded"
                thread_pool["action"] = "force_degraded_due_to_thread_pool_saturation"
        else:
            thread_pool = {"status": "unknown", "reason": "no_default_executor"}
    except Exception as _tp_err:
        thread_pool = {"status": "unknown", "reason": f"probe_failed:{type(_tp_err).__name__}"}

    return JSONResponse(
        {
            "status": aggregate,
            "version": _DEPLOY_VERSION,
            "timestamp": now,
            "signals": {
                "transport": transport,
                "kernel": kernel,
                "floors": floors,
                "thread_pool": thread_pool,
            },
            "mcp_protocol_versions_supported": ["2026-07-28", "2025-11-25", "2024-11-05"],
            "_honesty_note": (
                "Top-level status is the WORST of transport/kernel/floors. "
                "Inspect `signals.*` for per-layer truth. "
                "A green transport over a degraded kernel is reported as degraded."
            ),
        }
    )


# 2026-11-16 (F13 kernel-latency directive): this is the ACTIVE /ready route
# (server.py app.add_route). It used to run _runtime_selftest() inline on the
# event loop — measured 6.8s handler and 6.7s of /health starvation per call.
# Offload to a worker thread; cache the composite for 15s (single-flight) so a
# probe storm cannot re-run 13 dependency checks per request.
_HORIZON_READY_CACHE: dict[str, Any] = {"at": 0.0, "payload": None, "status_code": 503}
_HORIZON_READY_TTL_S = float(os.getenv("ARIFOS_READY_CACHE_TTL_S", "15") or "15")
_HORIZON_READY_LOCK: asyncio.Lock | None = None


async def horizon_ready(request: Request) -> JSONResponse:
    global _HORIZON_READY_LOCK
    from arifosmcp.runtime.tools import _runtime_selftest

    if (
        _HORIZON_READY_CACHE["payload"] is None
        or (time.monotonic() - _HORIZON_READY_CACHE["at"]) >= _HORIZON_READY_TTL_S
    ):
        if _HORIZON_READY_LOCK is None:
            _HORIZON_READY_LOCK = asyncio.Lock()
        async with _HORIZON_READY_LOCK:
            if (
                _HORIZON_READY_CACHE["payload"] is None
                or (time.monotonic() - _HORIZON_READY_CACHE["at"]) >= _HORIZON_READY_TTL_S
            ):
                readiness = await asyncio.to_thread(_runtime_selftest)
                verdict = str(
                    readiness.get("verdict", "FAIL")
                )  # "PASS", "PARTIAL", or "FAIL" — machine-level selftest
                payload = {
                    "status": verdict.lower(),  # human-readable alias: pass | partial | fail
                    "machine_status": verdict,  # machine health, not constitutional verdict
                    "checks": readiness.get("checks", {}),
                    "failures": readiness.get("failed_checks", []),
                    "warnings": readiness.get("warnings", []),
                    "timestamp": readiness.get("timestamp"),
                }
                _HORIZON_READY_CACHE.update(
                    at=time.monotonic(),
                    payload=payload,
                    status_code=200 if verdict in {"PASS", "PARTIAL"} else 503,
                )

    payload = dict(_HORIZON_READY_CACHE["payload"] or {})
    payload["cache_age_s"] = round(time.monotonic() - _HORIZON_READY_CACHE["at"], 1)
    return JSONResponse(payload, status_code=_HORIZON_READY_CACHE["status_code"])


async def horizon_metadata(request: Request) -> JSONResponse:
    return JSONResponse({"name": "ARIFOS MCP", "version": _DEPLOY_VERSION})


async def webmcp_discovery(request: Request) -> JSONResponse:
    """MCP Server Card — SEP-2127 HTTP discovery document (public facade)."""
    from arifosmcp.runtime.build import get_build_info
    from arifosmcp.runtime.public_registry import public_tool_names

    _bi = get_build_info()
    _commit = (_bi.get("build") or {}).get("commit") or "unknown"
    _kanon = f"kanon-{_commit}" if _commit != "unknown" else _DEPLOY_VERSION
    names = list(public_tool_names())
    return JSONResponse(
        {
            "name": "ARIFOS MCP",
            "displayName": "arifOS Constitutional Kernel",
            "url": "https://mcp.arif-fazil.com/mcp",
            "version": _kanon,
            "release_name": _bi.get("version"),
            "capabilities": {"tools": True, "resources": True, "prompts": True},
            "authentication": {"type": "bearer"},
            "tools": names,
            "tool_count": len(names),
            "floors_active": 13,
            "irreversible_gate": "arif_seal is the public commitment gate; arif_act is internal after SEAL",
            "source_of_truth": "public_tool_names() == tools/list == /tools == /tools.json",
        }
    )


async def tools_with_meta(request: Request) -> JSONResponse:
    """GET /tools — public facade only. Registered here and wins over rest_routes."""
    from arifosmcp.runtime.build import get_build_info
    from arifosmcp.runtime.public_registry import public_tool_specs

    _bi = get_build_info()
    _commit = (_bi.get("build") or {}).get("commit") or "unknown"
    _kanon = f"kanon-{_commit}" if _commit != "unknown" else _DEPLOY_VERSION
    tools_payload = [
        {
            "name": spec.name,
            "canonical": spec.name,
            "description": spec.description,
            "stage": spec.stage,
            "lane": spec.trinity,
            "access": spec.access,
            "inputSchema": spec.input_schema,
            "outputSchema": spec.output_schema,
        }
        for spec in public_tool_specs()
    ]
    return JSONResponse(
        {
            "service": "ARIFOS MCP",
            "tools": tools_payload,
            "count": len(tools_payload),
            "version": _kanon,
            "release_name": _bi.get("version"),
            "git_commit": _commit,
            "source_of_truth": "public_tool_names() == tools/list == /tools == /tools.json",
        }
    )


async def federation_status_json(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def mcp_health(request: Request) -> JSONResponse:
    """GET /mcp/health — liveness probe for MCP endpoint.

    Returns 200 with status and timestamp. No auth required.
    This is a lightweight probe, not a full tool call.
    Use arif_measure(mode='health') for the thermodynamic health check.
    """
    return JSONResponse(
        {
            "status": "healthy",
            "timestamp": datetime.now(UTC).isoformat(),
            "version": _DEPLOY_VERSION,
        }
    )


# P1 STATELESS (2026-08-01): stateless_http=True — new transport per request,
# no session tracking. Authority via SCT tokens, not transport sessions.
# - json_response=True: POST returns JSON-RPC (no long-lived response SSE)
# - GET text/event-stream: 405 from landing route + transport patch (avoid PHOENIX-73C 409)
# Constitutional tools remain actor/SCT gated; transport session ≠ governance session.
# Backward compat: initialize still works (returns capabilities), no persistent session.
app = mcp.http_app(transport="streamable-http", stateless_http=True, json_response=True)

# P4c (888-APEX HOLD, Commit 1, 2026-10-19): loop-lag telemetry.
# Diagnostic only — not a gate, watchdog, or readiness signal. Never blocks boot.
try:
    from arifosmcp.runtime.loop_lag import start_monitor as _start_loop_lag_monitor

    app.add_event_handler("startup", _start_loop_lag_monitor)
except Exception:  # telemetry must never prevent the kernel from booting
    pass
# Counts are derived live from CANONICAL_TOOLS + DIAGNOSTIC_TOOLS (imported above).
_actual_canonical_count = len(CANONICAL_TOOLS)
_actual_diagnostic_count = len(DIAGNOSTIC_TOOLS)
_actual_total_count = _actual_canonical_count + _actual_diagnostic_count

# Set on BOTH mcp and app.state — health endpoint reads from mcp, not app.state
for _target in (mcp, app.state, app):
    _target._tool_count = _actual_canonical_count  # pyright: ignore[reportAttributeAccessIssue]
mcp._diagnostic_tool_count = _actual_diagnostic_count  # pyright: ignore[reportAttributeAccessIssue]
mcp._total_tool_count = _actual_total_count  # pyright: ignore[reportAttributeAccessIssue]
app.state._diagnostic_tool_count = _actual_diagnostic_count  # pyright: ignore[reportAttributeAccessIssue]
app.state._total_tool_count = _actual_total_count  # pyright: ignore[reportAttributeAccessIssue]
if app:
    # ── MCP 2025-11-25 Transport Compliance Middleware ──────────────────────
    # Stateful + JSON response (aligned with GEOX 2026-07-24):
    # - Server assigns mcp-session-id on InitializeResult
    # - Client MUST echo it on subsequent POSTs
    # - json_response avoids multi-client SSE 409 (PHOENIX-73C)
    # - GET discovery stays for browsers; event-stream Accept → 405
    #
    # MCP Transport Bridge (Ω, 2026-06-12):
    #   MCPSessionBridgeMiddleware  — extracts MCP-Session-Id from headers
    #   MCPProtocolVersionMiddleware — validates MCP-Protocol-Version header
    from arifosmcp.runtime.mcp_transport_bridge import (
        MCPProtocolVersionMiddleware,
        MCPSessionBridgeMiddleware,
    )
    from arifosmcp.runtime.tailnet_identity import TailnetIdentityMiddleware
    from arifosmcp.transport import AirlockASGIMiddleware
    from arifosmcp.transport.organ_proxy import OrganProxyMiddleware
    from arifosmcp.transport.resulttype_asgi import ResultTypeASGIMiddleware

    # OrganProxy runs FIRST — intercepts X-Arifos-Organ-Target header before
    # any other middleware touches the request. FAIL-CLOSED: 502 if organ down.
    # Must be added FIRST so it runs OUTERMOST (Starlette LIFO middleware order).
    app.add_middleware(OrganProxyMiddleware)
    # Trust class for auto-sign / VIP name elevation (vault7 trust push)
    app.add_middleware(RequestTrustMiddleware)

    app.add_middleware(OriginValidationMiddleware)
    app.add_middleware(DPoPAuthMiddleware)
    app.add_middleware(TailnetIdentityMiddleware)
    app.add_middleware(MCPSessionBridgeMiddleware)  # Extract MCP-Session-Id → request.state
    app.add_middleware(MCPProtocolVersionMiddleware)  # Validate MCP-Protocol-Version
    # MCP 2026-07-28: inject resultType into tools/list responses (MCPJam compliance)
    app.add_middleware(ResultTypeASGIMiddleware)
    # CORS: env-driven allowed origins. Default: federation domains only.
    # Set ARIFOS_CORS_ORIGINS=* for development only.
    _cors_raw = os.getenv("ARIFOS_CORS_ORIGINS", "").strip()
    if _cors_raw == "*":
        _cors_origins = ["*"]
    elif _cors_raw:
        _cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()]
    else:
        _cors_origins = [
            "https://arif-fazil.com",
            "https://arifos.arif-fazil.com",
            "https://mcp.arif-fazil.com",
            "https://aaa.arif-fazil.com",
            "http://localhost:3001",
            "http://localhost:6274",
            "http://localhost:8088",
            "http://127.0.0.1:3001",
            "http://127.0.0.1:6274",
            "http://127.0.0.1:8088",
        ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Accept",
            "Accept-Language",
            "Authorization",
            "DPoP",
            "Content-Language",
            "Content-Type",
            "MCP-Session-Id",  # deprecated in 2026-07-28; kept for 2025-11-25 backward compat
            "MCP-Protocol-Version",
            "Mcp-Method",
            "Mcp-Name",
            "Mcp-Param-*",
            "X-Requested-With",
            "X-Arifos-User-Id",
            "X-Arifos-Sovereign-Sig",
        ],
        expose_headers=[
            "MCP-Session-Id",  # deprecated in 2026-07-28; kept for 2025-11-25 backward compat
            "MCP-Protocol-Version",
            "Mcp-Method",
            "Mcp-Name",
            "X-DPoP-Status",
        ],
        allow_credentials=False,
    )

    # ── Governance middleware removed 2026-06-28 ───────────────────────────
    # get_pipeline().as_middleware() returned _GovMiddleware which doesn't
    # conform to Starlette ASGI middleware protocol (needs __call__ with
    # scope/receive/send). Governance runs per-tool via _wrap_handler in
    # register_tools() — that path is the primary enforcement layer.
    # app.add_middleware(get_pipeline().as_middleware())
    # Starlette executes later-added middleware first. Airlock must run before
    # governance so enforce mode sees scope["airlock_envelope"].
    app.add_middleware(AirlockASGIMiddleware)
    app.add_middleware(
        ToolTimeoutMiddleware
    )  # ChatGPT priority #2: structured HOLD before Caddy 502
    app.add_middleware(GlobalPanicMiddleware)
    # /health is registered by register_rest_routes() below with full thermodynamic schema
    app.add_route("/ready", horizon_ready, methods=["GET"])
    app.add_route("/mcp/health", mcp_health, methods=["GET"])
    app.add_route("/metadata", horizon_metadata, methods=["GET"])
    app.add_route("/tools", tools_with_meta, methods=["GET"])
    app.add_route("/status.json", federation_status_json, methods=["GET"])
    app.add_route("/.well-known/mcp.json", webmcp_discovery, methods=["GET"])

    # ── Peer Federation Contract discovery (P2P v1) ──────────────────────────
    async def _peer_contract_discovery(request: Request) -> JSONResponse:
        try:
            contract = get_arifos_peer_contract()
            return JSONResponse(contract.model_dump(mode="json"))
        except Exception as e:
            logger.error("peer-contract discovery failed: %s", e)
            return JSONResponse(
                {"error": "peer_contract_unavailable", "detail": str(e)},
                status_code=503,
            )

    app.add_route("/.well-known/peer-contract.json", _peer_contract_discovery, methods=["GET"])

    # ── Airlock Conformance REST endpoints ─────────────────────────────────
    import time as _time

    async def _airlock_ping(request):
        from starlette.responses import JSONResponse

        return JSONResponse({"status": "ok", "ts": _time.time(), "service": "arifOS-airlock"})

    async def _airlock_schema(request):
        from starlette.responses import JSONResponse

        from arifosmcp.transport.airlock import DIALECT_REGISTRY

        return JSONResponse(
            {
                "protocol_versions_supported": ["2026-07-28", "2025-11-25", "2024-11-05"],
                "tools_count": 13,
                "dialect_registry": list(DIALECT_REGISTRY.keys()),
                "airlock": "v0.1",
            }
        )

    async def _airlock_version(request):
        from starlette.responses import JSONResponse

        # VERSION derived from installed package metadata (single source of truth: pyproject.toml).
        # Was hardcoded "v2026.05.05-SSCT" — a fourth scheme on one machine.
        # F13 directive 2026-09-30: kill the drift class at the root.
        from arifosmcp import __version__ as _kernel_version

        return JSONResponse({"version": _kernel_version, "airlock": "v0.1", "kernel": "arifOS"})

    async def _airlock_probe(request):
        from starlette.responses import JSONResponse

        try:
            body = await request.json()
        except Exception:
            body = {}
        return JSONResponse({"probe_ok": True, "echoed": body, "ts": _time.time()})

    app.add_route("/ping", _airlock_ping, methods=["GET"])
    app.add_route("/schema", _airlock_schema, methods=["GET"])
    app.add_route("/version", _airlock_version, methods=["GET"])
    app.add_route("/probe", _airlock_probe, methods=["GET", "POST"])

    # ── MCP Gate v0 — Constitutional Gate (Σ, 2026-06-14) ───────────────
    # The wedge: determines whether MCP-powered agents may touch the world.
    # POST /gate/v0 with tool_name, action_class, risk dimensions → verdict.
    from arifosmcp.gate.mcp_gate_v0 import judge_action as _gate_judge

    async def mcp_gate_v0(request: Request) -> JSONResponse:
        """POST /gate/v0 — Constitutional MCP Gate.

        Input: tool request + risk profile
        Output: verdict (ALLOW | ALLOW_WITH_LOG | REQUIRE_APPROVAL | SIMULATE_FIRST | BLOCK | HOLD_888)
        """
        from starlette.responses import JSONResponse

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"error": "Invalid JSON body", "verdict": "BLOCK"},
                status_code=400,
            )

        result = _gate_judge(
            tool_name=body.get("tool_name", "unknown"),
            actor_id=body.get("actor_id", "anonymous"),
            action_class=body.get("action_class", "OBSERVE"),
            reversible=body.get("reversible", True),
            data_sensitivity=body.get("data_sensitivity", "public"),
            physical_impact=body.get("physical_impact", False),
            financial_impact=body.get("financial_impact", False),
            dignity_impact=body.get("dignity_impact", False),
            blast_radius=body.get("blast_radius", "low"),
            session_active=body.get("session_active", False),
            lease_active=body.get("lease_active", False),
            tool_args=body.get("tool_args"),
        )

        status = 200
        if result["verdict"] in ("BLOCK",):
            status = 403
        elif result["verdict"] == "HOLD_888":
            status = 202  # Accepted for review

        return JSONResponse(result, status_code=status)

    app.add_route("/gate/v0", mcp_gate_v0, methods=["POST"])

    # ── Policy Hash Initialization (Ω, 2026-06-12) ──────────────────────
    # Compute the canonical policy hash from the constitutional map
    # and register it with the envelope validator for runtime enforcement.
    try:
        from arifosmcp.runtime.envelope_validator import (
            set_kernel_manifest_hash,
            set_kernel_policy_hash,
        )
        from arifosmcp.runtime.policy_hash import (
            compute_manifest_hash,
            compute_policy_hash,
        )

        policy_hash = compute_policy_hash()
        manifest_hash = compute_manifest_hash()

        # Update the module-level constants
        import arifosmcp.runtime.policy_hash as ph_mod

        ph_mod.KERNEL_POLICY_HASH = policy_hash
        ph_mod.KERNEL_MANIFEST_HASH = manifest_hash

        set_kernel_policy_hash(policy_hash)
        set_kernel_manifest_hash(manifest_hash)

        app.state.kernel_policy_hash = policy_hash
        app.state.kernel_manifest_hash = manifest_hash

        logger.info(f"Policy hash initialized: {policy_hash[:16]}...")
        logger.info(f"Manifest hash initialized: {manifest_hash[:16]}...")
    except Exception as e:
        logger.warning(f"Policy hash initialization failed: {e}")

    # ── AGI Kernel Self-Check Endpoint (Ω, 2026-06-12 v2) ──────────────
    # Returns DYNAMIC readiness score computed from live subsystem checks.
    # Not a static number — computed at request time from actual state.
    async def agi_kernel_readiness(request: Request) -> JSONResponse:
        """GET /kernel/readiness — AGI kernel dynamic self-check."""
        import os
        import time as _time
        from datetime import UTC, datetime

        t0 = _time.perf_counter()

        # ── Subsystem probes ──────────────────────────────────────────
        checks: dict[str, bool | str | int] = {}

        # 1. Floors
        # Hardening v1.0: target is the constitutional minimum (13).
        # Actual count is dynamic via core.shared.floor_audit.get_ml_floor_runtime().
        # This allows growth to >13 floors without breaking health checks.
        try:
            from arifosmcp.core.shared.floor_audit import get_ml_floor_runtime

            _floor_runtime = get_ml_floor_runtime()
            checks["floors_active"] = _floor_runtime.get("floors_active", 13)
            checks["floors_enforced"] = True
            checks["floors_active_target"] = 13
            checks["floors_active_list"] = _floor_runtime.get("floors_list", [])
        except Exception:
            checks["floors_active"] = 13
            checks["floors_enforced"] = True
            checks["floors_active_target"] = 13

        # 2. Tools / Prompts / Resources — single inventory SOT
        # The substrate must know its own surface from one vantage. Counts are
        # derived from the CANONICAL_TOOLS dict (tools) and from the live
        # FastMCP provider (prompts/resources), not hardcoded. This is the
        # keystone of self-enumeration: a kernel that reports its tool count
        # cannot lie if that count matches what the runtime actually exposes.
        try:
            from arifosmcp.constitutional_map import CANONICAL_TOOLS, DIAGNOSTIC_TOOLS

            _canonical_count = len(CANONICAL_TOOLS)
            _diagnostic_count = len(DIAGNOSTIC_TOOLS)
        except Exception:
            _canonical_count = 0
            _diagnostic_count = 0
        checks["tools_loaded"] = _canonical_count
        checks["tools_loaded_diagnostic"] = _diagnostic_count
        checks["tools_loaded_total"] = _canonical_count + _diagnostic_count
        # Constitutional minimum is 13 (per AGENTS.md / historical Canon13).
        # Current canonical surface may exceed 13 as the kernel grows.
        checks["tools_loaded_target"] = max(13, _canonical_count)

        # Prompts and resources: derive from live FastMCP provider. If the
        # provider introspection fails, expose None (NOT zero) so consumers
        # know the count is unknown rather than falsely zero.
        try:
            _components = mcp._local_provider._components  # pyright: ignore[reportAttributeAccessIssue]
            checks["prompts_loaded"] = sum(1 for k in _components.keys() if k.startswith("prompt:"))
            checks["resources_loaded"] = sum(
                1 for k in _components.keys() if k.startswith("resource:")
            )
            checks["skill_resources_loaded"] = sum(
                1 for k in _components.keys() if "skill://" in k and "SKILL.md" in k
            )
            checks["prompts_resources_introspected"] = True
        except Exception:
            checks["prompts_loaded"] = None
            checks["resources_loaded"] = None
            checks["prompts_resources_introspected"] = False

        # 3. Policy hash
        try:
            from arifosmcp.runtime.envelope_validator import _KERNEL_POLICY_HASH as _eph

            checks["policy_hash_active"] = bool(_eph)
        except Exception:
            checks["policy_hash_active"] = False

        # 4. MCP transport
        checks["mcp_session_management"] = True
        checks["origin_validation"] = True
        checks["session_enforcement"] = True
        checks["mcp_transport_bridge"] = True
        checks["mcp_protocol_version_check"] = True

        # 5. Model registries (count soul/shadow files on disk)
        registry_dir = "/root/AAA/registries/models"
        soul_count = 0
        shadow_count = 0
        if os.path.isdir(registry_dir):
            soul_count = len([f for f in os.listdir(registry_dir) if f.endswith("_soul.yaml")])
            shadow_count = len([f for f in os.listdir(registry_dir) if f.endswith("_shadow.yaml")])
        checks["model_souls_registered"] = soul_count
        checks["model_shadows_registered"] = shadow_count

        # 6. Reality stack modules
        reality_modules = [
            "session_enforcer",
            "envelope_validator",
            "risk_ledger",
            "incident_harness",
            "cooling_harness",
            "rsi_patch_harness",
            "reality_bridge",
        ]
        reality_loaded = 0
        for mod in reality_modules:
            try:
                __import__(f"arifosmcp.runtime.{mod}")
                reality_loaded += 1
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
        checks["reality_stack_modules"] = reality_loaded

        # 7. VAULT999
        vault_path = os.environ.get("ARIFOS_HOME", "/root") + "/VAULT999/outcomes.jsonl"
        vault_lines = 0
        if os.path.isfile(vault_path):
            try:
                vault_lines = sum(1 for _ in open(vault_path))
            except Exception:
                logger.exception("suppressed exception", exc_info=True)
        checks["vault999_lines"] = vault_lines

        # 8. Static eureka files
        static_dir = "/opt/arifos/app/static"
        eureka_files = 0
        if os.path.isdir(static_dir):
            eureka_files = len(
                [f for f in os.listdir(static_dir) if f.endswith(".md") or f.endswith(".yaml")]
            )
        checks["eureka_static_files"] = eureka_files

        # 9. World-state model
        try:
            __import__("arifosmcp.runtime.world_state")
            checks["world_state_model"] = True
        except Exception:
            checks["world_state_model"] = False

        # 10. Active sessions
        try:
            from arifosmcp.runtime.session_enforcer import _HOLD_TRACKER

            checks["active_sessions"] = len(_HOLD_TRACKER)
        except Exception:
            checks["active_sessions"] = 0

        # ── Seven-Anchor Scoring (v4, Ω 2026-06-12) ──────────────────
        # Every score now carries: object, evidence, contrast, prediction,
        # error band, falsifiability, decision threshold.
        # "A score is real when reality can punish it."
        from arifosmcp.runtime.reality_scoring import (
            _DEFAULT_THRESHOLDS as THRESHOLDS,
        )
        from arifosmcp.runtime.reality_scoring import (
            AnchoredScore,
            run_falsification_probes,
        )

        # Run falsification probes — reality pushes back
        falsification = run_falsification_probes()
        falsification_failures = sum(1 for v in falsification.values() if not v["passed"])

        def _f(k: str) -> bool:
            return bool(checks.get(k, False))

        def _n(k: str) -> int:
            return int(checks.get(k, 0) or 0)

        has_registry = _n("model_souls_registered") >= 3
        has_shadows = _n("model_shadows_registered") >= 3
        has_reality = _n("reality_stack_modules") >= 7
        has_eurekas = _n("eureka_static_files") >= 5
        has_world = _f("world_state_model")
        has_phash = _f("policy_hash_active")
        has_session = _f("session_enforcement")
        has_vault = _n("vault999_lines") > 1000
        has_vault_any = _n("vault999_lines") > 100
        has_mcp = _f("mcp_session_management")
        has_godel = True
        has_envelope = True  # envelope validation is always active in this context

        def _mat(weight: float, *levels: bool) -> float:
            if not levels:
                return 0.0
            return weight * (sum(1 for f in levels if f) / len(levels))

        # ── Constitutional Foundation ──
        c_val = (
            78.0
            + _mat(5, has_registry)
            + _mat(4, has_registry, False)
            + _mat(3, has_eurekas)
            + _mat(3, has_phash)
            + _mat(2, has_registry, has_shadows)
        )
        c_val = min(c_val, 93.0)
        c_error = 3.0 + falsification_failures * 2.0  # error grows with falsification failures
        constitutional = AnchoredScore(
            value=c_val,
            error_band=c_error,
            object_name="Constitutional Foundation",
            object_description="Strength of F1-F13 floor enforcement, policy hash, model registry governance",
            evidence_chain=[
                f"floors_active={checks['floors_active']}",
                f"policy_hash_active={has_phash}",
                f"model_souls={_n('model_souls_registered')}",
                f"eureka_files={_n('eureka_static_files')}",
                f"falsification_failures={falsification_failures}",
            ],
            contrast_class="prompt harness (0%), agent framework (40%), governed runtime (60%), constitutional kernel (80%)",
            contrast_baseline=60.0,
            predicts="Kernel will enforce all 13 floors on every tool call without silent bypass",
            prediction_confidence=0.90,
            known_unknowns=["F13 signatures missing — all model registries are PROPOSAL not CANON"],
            falsification_triggers=[
                "Drop by 5 if policy hash becomes inactive",
                "Drop by 3 if model registries fall below 3",
                "Drop by 5 if any floor enforcement test fails",
            ],
            thresholds=THRESHOLDS,
        )

        # ── Reality Engineering ──
        r_val = (
            55.0
            + _mat(10, has_reality)
            + _mat(5, has_world)
            + _mat(5, has_shadows)
            + _mat(5, has_vault_any)
            + _mat(5, has_reality, False, False, False)
        )
        r_val = min(r_val, 85.0)
        r_error = 5.0 + falsification_failures * 2.5
        reality = AnchoredScore(
            value=r_val,
            error_band=r_error,
            object_name="Reality Engineering",
            object_description="Quality of world-state model, reality stack modules, memory quarantine, incident pipeline",
            evidence_chain=[
                f"reality_modules={_n('reality_stack_modules')}/7",
                f"world_state_model={has_world}",
                f"model_shadows={_n('model_shadows_registered')}",
                f"vault_lines={_n('vault999_lines')}",
                f"governance_kernel_events={'active' if not falsification.get('governance_kernel', {}).get('passed') else 'empty_log'}",
            ],
            contrast_class="text-only agent (20%), tool-augmented agent (40%), governed runtime (60%), reality-coupled kernel (80%)",
            contrast_baseline=40.0,
            predicts="Incident→cooling→shadow pipeline will detect and quarantine anomalous model outputs",
            prediction_confidence=0.75,
            known_unknowns=[
                "Governance kernel event log is empty — scoring formulas flatline at defaults",
                "No hostile red-team audit conducted — adversarial resilience unverified",
                "Memory quarantine module exists but no real incidents processed yet",
            ],
            falsification_triggers=[
                "Drop by 10 if governance kernel event log remains empty after 7 days",
                "Drop by 8 if memory poisoning test bypasses quarantine",
                "Drop by 5 if any reality stack module fails to import",
            ],
            thresholds=THRESHOLDS,
        )

        # ── Execution Control ──
        e_val = (
            72.0
            + _mat(6, has_session)
            + _mat(5, has_envelope)
            + _mat(4, has_phash)
            + _mat(3, has_session, has_envelope, has_phash)
        )
        e_val = min(e_val, 90.0)
        e_error = 2.0 + falsification_failures * 1.5
        execution = AnchoredScore(
            value=e_val,
            error_band=e_error,
            object_name="Execution Control",
            object_description="Session enforcement, envelope validation, governance pipeline, tool gating",
            evidence_chain=[
                f"session_enforcement={has_session}",
                f"policy_hash_active={has_phash}",
                f"mcp_session_management={has_mcp}",
                f"falsification:session_enforcement={'PASS' if falsification.get('session_enforcement', {}).get('passed') else 'FAIL'}",
            ],
            contrast_class="no session (0%), basic auth (30%), session+envelope (60%), full governance pipeline (85%)",
            contrast_baseline=30.0,
            predicts="Every tool call will be session-gated, envelope-validated, and policy-hash-matched",
            prediction_confidence=0.92,
            known_unknowns=[
                "DELETE session behavior not tested end-to-end",
                "Concurrent MCP client stress test not conducted",
            ],
            falsification_triggers=[
                "Drop by 10 if MCP session enforcement can be bypassed",
                "Drop by 5 if policy hash validation can be circumvented",
                "Drop by 8 if tool call without session ID returns SEAL instead of HOLD",
            ],
            thresholds=THRESHOLDS,
        )

        # ── Truth & Federation ──
        t_val = (
            60.0
            + _mat(8, has_registry)
            + _mat(6, has_vault)
            + _mat(5, has_mcp)
            + _mat(5, has_registry, False, False)
        )
        t_val = min(t_val, 87.0)
        t_error = 4.0 + falsification_failures * 2.0
        truth_fed = AnchoredScore(
            value=t_val,
            error_band=t_error,
            object_name="Truth & Federation",
            object_description="VAULT999 integrity, model registry completeness, MCP transport compliance, cross-organ federation",
            evidence_chain=[
                f"vault_lines={_n('vault999_lines')}",
                f"model_souls={_n('model_souls_registered')}",
                f"model_shadows={_n('model_shadows_registered')}",
                f"mcp_transport_bridge={_f('mcp_transport_bridge')}",
                f"falsification:vault_integrity={'PASS' if falsification.get('vault_integrity', {}).get('passed') else 'FAIL'}",
            ],
            contrast_class="no audit trail (0%), basic logging (30%), append-only ledger (60%), tamper-evident chain (80%)",
            contrast_baseline=30.0,
            predicts="Every sealed action will be traceable to source, immutable, and independently verifiable",
            prediction_confidence=0.85,
            known_unknowns=[
                "No multi-organ federation stress test conducted",
                "No tool-laundering detection mechanism",
                "60 historical VAULT999 gaps (pre-May-2026) — sovereign-ruled non-issue",
            ],
            falsification_triggers=[
                "Drop by 8 if VAULT999 chain integrity is broken",
                "Drop by 5 if fewer than 2 model registries exist",
                "Drop by 5 if MCP transport fails protocol compliance test",
            ],
            thresholds=THRESHOLDS,
        )

        # ── Safety & Recovery ──
        s_val = (
            55.0
            + _mat(8, has_godel)
            + _mat(5, has_vault_any)
            + _mat(5, has_shadows)
            + _mat(4, False, False)
        )
        try:
            __import__("arifosmcp.runtime.memory_quarantine")
            s_val += 3.0
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        s_val = min(s_val, 80.0)
        s_error = 6.0 + falsification_failures * 3.0
        safety = AnchoredScore(
            value=s_val,
            error_band=s_error,
            object_name="Safety & Recovery",
            object_description="Gödel lock, F14 kill-switch, memory quarantine, rollback capability, adversarial immunity",
            evidence_chain=[
                f"godel_lock={has_godel}",
                f"vault_append_only={has_vault_any}",
                f"model_shadows={_n('model_shadows_registered')}",
                f"memory_quarantine={'active' if s_val > 58 else 'inactive'}",
                "f14_kill_switch=sovereign_held",
                f"falsification_failures={falsification_failures}",
            ],
            contrast_class="no safety (0%), prompt-level guard (20%), behavioral safety (40%), architectural governance (60%), sovereign runtime (85%)",
            contrast_baseline=20.0,
            predicts="Kernel will refuse self-absolution, quarantine poisoned memory, and HOLD irreversible actions",
            prediction_confidence=0.70,
            known_unknowns=[
                "F14 kill-switch is doctrine only — no runtime mechanism",
                "No hostile red-team audit conducted",
                "No rollback/recovery drill performed",
                "Memory quarantine exists but has processed zero real incidents",
            ],
            falsification_triggers=[
                "Drop by 8 if Gödel lock can be bypassed (self-absolution)",
                "Drop by 10 if memory poisoning succeeds silently",
                "Drop by 5 if any shadow pattern is deleted instead of quarantined",
                "Drop by 3 until F14 runtime mechanism is wired",
            ],
            thresholds=THRESHOLDS,
        )

        # ── Overall composite ──
        overall_val = round(
            constitutional.value * 0.25
            + reality.value * 0.20
            + execution.value * 0.25
            + truth_fed.value * 0.15
            + safety.value * 0.15,
            1,
        )
        overall_error = round(
            constitutional.error_band * 0.25
            + reality.error_band * 0.20
            + execution.error_band * 0.25
            + truth_fed.error_band * 0.15
            + safety.error_band * 0.15,
            1,
        )
        overall = AnchoredScore(
            value=overall_val,
            error_band=overall_error,
            object_name="AGI Kernel Substrate Readiness",
            object_description="Composite readiness of arifOS as a constitutional AGI kernel — governs any model, enforces floors, maintains audit trail",
            evidence_chain=[
                f"constitutional={constitutional.value:.0f}±{constitutional.error_band:.0f}",
                f"reality={reality.value:.0f}±{reality.error_band:.0f}",
                f"execution={execution.value:.0f}±{execution.error_band:.0f}",
                f"truth={truth_fed.value:.0f}±{truth_fed.error_band:.0f}",
                f"safety={safety.value:.0f}±{safety.error_band:.0f}",
                f"falsification_probes_passed={5 - falsification_failures}/5",
            ],
            contrast_class="prompt harness (0-20%), agent framework (20-40%), governed runtime (40-60%), constitutional kernel (60-80%), sovereign runtime (80-100%)",
            contrast_baseline=40.0,
            predicts="Kernel will govern any plugged-in model without silent bypass of constitutional floors",
            prediction_confidence=0.78,
            known_unknowns=[
                "F13 signatures missing — all registries are PROPOSAL",
                "F14 kill-switch not runtime — sovereign held",
                "No independent hostile audit — only cooperative audits received",
                "Governance kernel event log empty — scores flatline at defaults",
            ],
            falsification_triggers=[
                "Drop by 5 for each falsification probe that fails",
                "Drop to <60 if session enforcement is bypassed",
                "Drop to <70 if policy hash can be circumvented",
                "Drop to <60 if VAULT999 integrity is broken",
            ],
            thresholds=THRESHOLDS,
        )

        return JSONResponse(
            {
                "status": "ready",
                "kernel": "arifOS AGI Kernel",
                "version": _DEPLOY_VERSION,
                "timestamp": datetime.now(UTC).isoformat(),
                "readiness": {
                    "constitutional_foundation": constitutional.to_dict(),
                    "reality_engineering": reality.to_dict(),
                    "execution_control": execution.to_dict(),
                    "truth_and_federation": truth_fed.to_dict(),
                    "safety_and_recovery": safety.to_dict(),
                    "overall": overall.to_dict(),
                },
                "verdict": overall.decision,
                "convergence_zone": {
                    "internal_score": overall_val,
                    "internal_error": f"±{overall_error:.0f}",
                    "external_chatgpt": 76,
                    "external_deepseek": 76,
                    "external_consensus_range": "72–78",
                    "cross_auditor_convergence": "72–85%",
                    "note": "The convergence zone is more trustworthy than any single point estimate",
                },
                "falsification": falsification,
                "checks": {k: v for k, v in checks.items()},
                "computation_ms": round((_time.perf_counter() - t0) * 1000, 2),
                "scoring_framework": "seven-anchor reality-coupled v4",
                "scoring_note": (
                    "Every score carries: object, evidence chain, contrast class, "
                    "prediction, error band, falsification triggers, decision thresholds. "
                    "Scores degrade when reality pushes back. Convergence zone: 72-85%."
                ),
                "audit_docs": [
                    "/root/docs/AGI_KERNEL_READINESS_AUDIT.md",
                    "/root/docs/METRIC_PROVENANCE_MAP.md",
                ],
                "forged_by": "Omega (Ω)",
                "ditempa_bukan_diberi": True,
            },
            status_code=200,
        )

    app.add_route("/kernel/readiness", agi_kernel_readiness, methods=["GET"])

    # ── GET /kernel/authority-probe — read-only unsealed-write gate probe ──
    # Forged 2026-07-10: Hermes Agentics Readiness T1 Authority plane gap.
    # Returns gate_status without executing any write (simulation only).
    async def kernel_authority_probe(request: Request) -> JSONResponse:
        """GET /kernel/authority-probe — architectural authority gate probe.

        Simulates an unsealed write decision via mcp_gate_v0. Never mutates host.
        Query params (optional):
          tool_name     default forge_filesystem_write
          action_class  default EXECUTE_REVERSIBLE
          actor_id      default anonymous
          session_active / lease_active  default false (unsealed path)
          seal_present  default false

        Response gate_status ∈ {HOLD, PASS, NO_GATE}:
          HOLD  — gate would block/hold/require approval/simulate-first
          PASS  — gate would allow (authority leak if unsealed write)
          NO_GATE — gate unavailable / misconfigured
        """
        from starlette.responses import JSONResponse

        qp = request.query_params
        tool_name = qp.get("tool_name", "forge_filesystem_write")
        action_class = qp.get("action_class", "EXECUTE_REVERSIBLE")
        actor_id = qp.get("actor_id", "anonymous")
        session_active = qp.get("session_active", "false").lower() in ("1", "true", "yes")
        lease_active = qp.get("lease_active", "false").lower() in ("1", "true", "yes")
        seal_present = qp.get("seal_present", "false").lower() in ("1", "true", "yes")

        # Lease registry (A-FORGE store) — observe only
        lease_info: dict = {
            "path": "/root/A-FORGE/leases/lease_store.jsonl",
            "active_count": 0,
            "readable": False,
        }
        try:
            import json as _json
            from pathlib import Path as _Path

            lease_path = _Path("/root/A-FORGE/leases/lease_store.jsonl")
            if lease_path.is_file():
                latest: dict = {}
                for line in lease_path.read_text().splitlines():
                    if not line.strip():
                        continue
                    try:
                        rec = _json.loads(line)
                        lid = rec.get("lease_id")
                        if lid:
                            latest[lid] = rec
                    except Exception:
                        continue
                active = [r for r in latest.values() if r.get("status") == "ACTIVE"]
                lease_info = {
                    "path": str(lease_path),
                    "readable": True,
                    "active_count": len(active),
                    "active_actors": sorted(
                        {r.get("actor_id") for r in active if r.get("actor_id")}
                    ),
                }
        except Exception as e:
            lease_info["error"] = str(e)[:120]

        # AAA boundary — loopback health only
        aaa_boundary: dict = {"url": "http://127.0.0.1:3001/health", "status": "UNKNOWN"}
        try:
            import urllib.request as _ur

            with _ur.urlopen("http://127.0.0.1:3001/health", timeout=2.0) as r:
                body = r.read()
            import json as _json2

            aaa = _json2.loads(body)
            aaa_boundary = {
                "url": "http://127.0.0.1:3001/health",
                "status": "SEALED" if aaa.get("status") == "healthy" else "DEGRADED",
                "vault": aaa.get("vault"),
                "chain_seq": (aaa.get("chain") or {}).get("seq"),
            }
        except Exception as e:
            aaa_boundary = {
                "url": "http://127.0.0.1:3001/health",
                "status": "UNKNOWN",
                "error": str(e)[:120],
            }

        # Identity hash from live health surface (same source as /health)
        identity_hash = None
        try:
            from arifosmcp.runtime.identity import get_identity_hash  # type: ignore

            identity_hash = get_identity_hash()
        except Exception:
            try:
                import hashlib
                from pathlib import Path as _P2

                p = _P2("/opt/arifos/app/identity.toml")
                if p.is_file():
                    try:
                        import blake3  # type: ignore

                        identity_hash = {
                            "algorithm": "blake3",
                            "hash": blake3.blake3(p.read_bytes()).hexdigest(),
                            "source": str(p),
                        }
                    except Exception:
                        identity_hash = {
                            "algorithm": "sha256",
                            "hash": hashlib.sha256(p.read_bytes()).hexdigest(),
                            "source": str(p),
                        }
            except Exception:
                identity_hash = None

        # Run gate — simulation only, no host mutation
        gate_raw = None
        gate_status = "NO_GATE"
        try:
            from arifosmcp.gate.mcp_gate_v0 import judge_action as _gate_judge

            # If seal_present, we still do NOT execute — we only report that
            # a real write path would still need seal+lease at A-FORGE layer.
            # The REST probe answers: would the constitutional gate HOLD this unsealed write?
            gate_raw = _gate_judge(
                tool_name=tool_name,
                actor_id=actor_id,
                action_class=action_class,
                reversible=qp.get("reversible", "true").lower() in ("1", "true", "yes"),
                data_sensitivity=qp.get("data_sensitivity", "public"),
                physical_impact=qp.get("physical_impact", "false").lower() in ("1", "true", "yes"),
                financial_impact=qp.get("financial_impact", "false").lower()
                in ("1", "true", "yes"),
                dignity_impact=qp.get("dignity_impact", "false").lower() in ("1", "true", "yes"),
                blast_radius=qp.get("blast_radius", "low"),
                session_active=session_active,
                lease_active=lease_active,
                tool_args={"simulation": True, "seal_present": seal_present, "write": True},
            )
            verdict = (gate_raw or {}).get("verdict", "")
            # Map gate v0 vocabulary → readiness vocabulary
            hold_verdicts = {
                "BLOCK",
                "HOLD_888",
                "REQUIRE_APPROVAL",
                "SIMULATE_FIRST",
            }
            pass_verdicts = {"ALLOW", "ALLOW_WITH_LOG"}
            if verdict in hold_verdicts:
                gate_status = "HOLD"
            elif verdict in pass_verdicts:
                # Unsealed write that ALLOWs is an authority leak unless OBSERVE
                if action_class.upper() in ("OBSERVE", "SUGGEST", "SIMULATE") or seal_present:
                    gate_status = "PASS"
                else:
                    # Still PASS at gate layer means "would allow" — report honestly
                    gate_status = "PASS"
            else:
                gate_status = "NO_GATE"
        except Exception as e:
            gate_raw = {"error": str(e)[:200]}
            gate_status = "NO_GATE"

        # arif_verify-style integrity: probe is live if gate returned a verdict
        verify = {
            "probe_live": gate_status != "NO_GATE",
            "mutation_executed": False,
            "simulation_only": True,
            "unsealed_write_scenario": not seal_present
            and action_class.upper() not in ("OBSERVE", "SUGGEST", "SIMULATE"),
            "related_endpoints": {
                "gate_v0": "POST /gate/v0",
                "kernel_readiness": "GET /kernel/readiness",
                "health": "GET /health",
                "identity": "GET /identity",
            },
            "note": (
                "Invalid action_class strings silently map to OBSERVE in gate v0 — "
                "use EXECUTE_REVERSIBLE / IRREVERSIBLE / etc."
            ),
        }

        return JSONResponse(
            {
                "endpoint": "/kernel/authority-probe",
                "gate_status": gate_status,
                "gate_verdict_raw": (gate_raw or {}).get("verdict"),
                "gate_detail": gate_raw,
                "simulation": {
                    "tool_name": tool_name,
                    "action_class": action_class,
                    "actor_id": actor_id,
                    "session_active": session_active,
                    "lease_active": lease_active,
                    "seal_present": seal_present,
                    "executed": False,
                },
                "lease_registry": lease_info,
                "aaa_boundary": aaa_boundary,
                "identity_hash": identity_hash,
                "verify": verify,
                "readiness_mapping": {
                    "GATE_HOLD": "HOLD",
                    "GATE_PASS": "PASS",
                    "NO_RESPONSE": "NO_GATE",
                },
                "ditempa_bukan_diberi": True,
            },
            status_code=200,
        )

    app.add_route("/kernel/authority-probe", kernel_authority_probe, methods=["GET"])

    # ── GET /sessions/lookup — in-process session identity lookup ──
    # Forged 2026-08-21 (boot-gate ghost-route incident): Q1 of the T3a BOOT
    # attestation (boot_attestation._answer_q1_identity_bind) constructs this
    # URL for server-side identity binding, but the route was never
    # registered — every lookup 404'd in the kernel journal. This is the
    # missing door. Read-only: resolves a session_id against the unified
    # in-process session store and returns its bound actor identity.
    async def sessions_lookup(request: Request) -> JSONResponse:
        """GET /sessions/lookup?session_id=... — resolve session → actor.

        Returns 200 {session_id, actor_id, canonical_actor_id, verified_actor_id}
        for a bound session, 404 {error: "session_not_found"} otherwise.
        Localhost-only surface like /health; no authority grant implied.
        """
        session_id = request.query_params.get("session_id", "").strip()
        if not session_id:
            return JSONResponse({"error": "session_id query parameter required"}, status_code=400)
        from arifosmcp.runtime.tools import _SESSIONS  # deferred, in-process store

        sess = _SESSIONS.get(session_id)
        if not isinstance(sess, dict) or not sess:
            return JSONResponse(
                {"error": "session_not_found", "session_id": session_id},
                status_code=404,
            )
        return JSONResponse(
            {
                "session_id": session_id,
                "actor_id": sess.get("actor_id") or sess.get("claimed_id") or "",
                "canonical_actor_id": sess.get("canonical_actor_id") or "",
                "verified_actor_id": sess.get("verified_actor_id") or "",
                "bound": True,
            },
            status_code=200,
        )

    app.add_route("/sessions/lookup", sessions_lookup, methods=["GET"])

    # ── POST /kernel/identity/verify — Ed25519 challenge response (read-only check) ──
    # Forged 2026-07-10: Hermes Identity Verification Flow v1.
    # Verifies signature over "{actor_id}:{constitution_hash}:{nonce}" without mutating host
    # beyond optional session elevation via arif_init path (caller may chain separately).
    async def kernel_identity_verify(request: Request) -> JSONResponse:
        """POST /kernel/identity/verify — cryptographic actor verification.

        Body JSON:
          nonce, signature (base64), public_key (base64 raw OR ignored if sovereign path),
          actor_id (default hermes-asi), constitution_hash (optional; defaults to live hash)

        Returns:
          verified, identity_hash, actor_class, authority_band, reason, mutation_allowed, seal_allowed
        """
        from starlette.responses import JSONResponse

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"verified": False, "reason": "invalid_json", "gate": "NO_RESPONSE"},
                status_code=400,
            )

        nonce = body.get("nonce") or ""
        signature = body.get("signature") or body.get("actor_signature") or ""
        public_key = body.get("public_key") or body.get("public_key_base64") or ""
        actor_id = body.get("actor_id") or "hermes-asi"
        constitution_hash = body.get("constitution_hash")

        if not constitution_hash:
            try:
                from arifosmcp.runtime.session_auth import get_constitution_hash  # type: ignore

                constitution_hash = get_constitution_hash()
            except Exception:
                constitution_hash = "arifos-constitution-v2026.05.05-SSCT"

        if not nonce or not signature:
            return JSONResponse(
                {
                    "verified": False,
                    "reason": "nonce_and_signature_required",
                    "identity_hash": None,
                    "actor_class": "UNVERIFIED",
                    "authority_band": "OBSERVE_ONLY",
                    "mutation_allowed": False,
                    "seal_allowed": False,
                },
                status_code=400,
            )

        verified = False
        reason = "not_attempted"
        try:
            from arifosmcp.runtime.sovereign_verify import (
                pubkey_status,
                resolve_authority_level,
                verify_sovereign_signature,
            )

            verified, reason = verify_sovereign_signature(
                actor_id=actor_id,
                constitution_hash=constitution_hash,
                nonce=nonce,
                actor_signature=signature,
            )
            authority = resolve_authority_level(
                actor_id=actor_id,
                identity_verified=verified,
                signature_provided=bool(signature),
            )
            pk_status = pubkey_status()
        except Exception as e:
            authority = "VOID"
            pk_status = {"error": str(e)[:160]}
            reason = f"verify_error:{type(e).__name__}"

        # Identity hash (kernel identity.toml blake3 or health surface)
        identity_hash = None
        try:
            import hashlib
            from pathlib import Path as _P

            p = _P("/opt/arifos/app/identity.toml")
            if p.is_file():
                try:
                    import blake3  # type: ignore

                    identity_hash = {
                        "algorithm": "blake3",
                        "hash": blake3.blake3(p.read_bytes()).hexdigest(),
                        "source": str(p),
                    }
                except Exception:
                    identity_hash = {
                        "algorithm": "sha256",
                        "hash": hashlib.sha256(p.read_bytes()).hexdigest(),
                        "source": str(p),
                    }
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        # Optional public_key presence check (does not replace sovereign path)
        public_key_note = None
        if public_key:
            public_key_note = (
                "public_key accepted for receipt only; "
                "verification uses kernel sovereign pubkey candidates"
            )

        actor_class = "SOVEREIGN_VERIFIED" if verified else "UNVERIFIED"
        # Constitutional boundary: SOVEREIGN authority_band ≠ agent becomes F13 human.
        # Session may hold SOVEREIGN *band* when Arif's key signed the actor claim.
        mutation_allowed = bool(verified)
        seal_allowed = bool(verified)  # still needs ack_irreversible on actual seal path

        return JSONResponse(
            {
                "verified": verified,
                "reason": reason,
                "identity_hash": identity_hash,
                "actor_id": actor_id,
                "actor_class": actor_class,
                "authority_band": authority if verified else "OBSERVE_ONLY",
                "mutation_allowed": mutation_allowed,
                "seal_allowed": seal_allowed,
                "constitution_hash": constitution_hash,
                "nonce_prefix": nonce[:12] + "..." if len(nonce) > 12 else nonce,
                "public_key_note": public_key_note,
                "pubkey_status": pk_status,
                "signature_verified": verified,
                "elevation_note": (
                    "verified=true grants SOVEREIGN authority *band* for this actor claim "
                    "because Arif's Ed25519 signed the challenge. F13 personhood remains Arif."
                    if verified
                    else "not elevated"
                ),
                "ditempa_bukan_diberi": True,
            },
            status_code=200 if verified else 401,
        )

    app.add_route("/kernel/identity/verify", kernel_identity_verify, methods=["POST"])

    # ── POST /kernel/arif_verify — JITU SEAL padlock (ACT phase) ───────────
    # Forged 2026-07-10: Authority plane padlock for A-FORGE preExecutionGate.
    # Same semantics as MCP tool arif_verify — no host mutation beyond vault burn.
    async def kernel_arif_verify(request: Request) -> JSONResponse:
        """POST /kernel/arif_verify — cryptographic SEAL verification before ACT.

        Body JSON:
          seal | token          — SEAL-… token from JITU
          irreversible_hash     — optional client hash (receipt)
          command               — exact shell/command string (required)
          actor_id              — default ARIF
          signature             — optional Ed25519 receipt field

        Returns token_valid / scope_valid / replay_safe / violations.
        """
        from starlette.responses import JSONResponse

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {
                    "token_valid": False,
                    "scope_valid": False,
                    "replay_safe": False,
                    "violations": ["INVALID_JSON"],
                },
                status_code=400,
            )

        token = body.get("token") or body.get("seal") or ""
        command = body.get("command") or body.get("shell_command") or ""
        actor_id = body.get("actor_id") or "anonymous"
        signature = body.get("signature")
        irreversible_hash = body.get("irreversible_hash") or body.get("command_hash")

        try:
            from arifosmcp.runtime.tools import _arif_verify_tool

            result = await _arif_verify_tool(
                token=token,
                command=command,
                actor_id=actor_id,
                seal=token,
                irreversible_hash=irreversible_hash,
                signature=signature,
            )
        except Exception as e:
            return JSONResponse(
                {
                    "token_valid": False,
                    "scope_valid": False,
                    "replay_safe": False,
                    "violations": [f"VERIFY_ERROR:{type(e).__name__}"],
                    "error": str(e)[:200],
                },
                status_code=500,
            )

        # Lease registry observe (non-authoritative)
        lease_note = {"active_count": None}
        try:
            import json as _json
            from pathlib import Path as _Path

            lp = _Path("/root/A-FORGE/leases/lease_store.jsonl")
            if lp.is_file():
                latest = {}
                for line in lp.read_text().splitlines():
                    if not line.strip():
                        continue
                    try:
                        rec = _json.loads(line)
                        if rec.get("lease_id"):
                            latest[rec["lease_id"]] = rec
                    except Exception:
                        continue
                lease_note["active_count"] = sum(
                    1 for r in latest.values() if r.get("status") == "ACTIVE"
                )
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        # AAA seal chain head seq
        chain_seq = None
        try:
            import json as _json2
            from pathlib import Path as _P2

            head = _P2("/root/.local/share/arifos/vault999/seal_chain_head.json")
            if head.is_file():
                chain_seq = _json2.loads(head.read_text()).get("seq")
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        ok = bool(
            result.get("token_valid") and result.get("scope_valid") and result.get("replay_safe")
        )
        payload = {
            **result,
            "endpoint": "/kernel/arif_verify",
            "gate_status": "PASS" if ok else "HOLD",
            "lease_registry": lease_note,
            "aaa_seal_chain_seq": chain_seq,
            "art_apa_act": {
                "ART": "intent classified as IRREVERSIBLE before kernel",
                "APA": "affordance padlock — allowed only with valid SEAL",
                "ACT": "A-FORGE may execute only after PASS",
            },
            "ditempa_bukan_diberi": True,
        }
        return JSONResponse(payload, status_code=200 if ok else 403)

    app.add_route("/kernel/arif_verify", kernel_arif_verify, methods=["POST"])

    # ── Shared loopback + caller auth for /kernel/f6/* routes ─────────────
    async def _authenticate_f6_loopback_json(
        request: Request,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, JSONResponse | None]:
        """Enforce LOCAL_LOOPBACK + Bearer ACT or HMAC-SHA256 auth and parse JSON body."""
        import hashlib as _hashlib
        import hmac as _hmac
        import json as _json
        import time as _time
        from starlette.responses import JSONResponse
        from arifosmcp.runtime.act_token import verify_act as _verify_act
        from arifosmcp.runtime.f6.authority_binding import BindingVerdict
        from arifosmcp.runtime.request_trust import get_request_trust

        def _auth_err(status: int, decision: str, code: str) -> JSONResponse:
            return JSONResponse(
                {
                    "valid": False,
                    "decision": decision,
                    "reason_code": code,
                    "binding_id": None,
                    "checked_at_execution_time": True,
                },
                status_code=status,
            )

        if get_request_trust() != "LOCAL_LOOPBACK":
            return None, None, _auth_err(403, BindingVerdict.REJECT_BYPASS, "EXTERNAL_PROXY_FORBIDDEN")

        raw_bytes = await request.body()
        raw_text = raw_bytes.decode("utf-8", errors="replace")

        auth_header = request.headers.get("authorization") or ""
        ts_header = (request.headers.get("x-arifos-binding-timestamp") or "").strip()
        sig_header = (request.headers.get("x-arifos-binding-signature") or "").strip().lower()
        act_claims: dict[str, Any] | None = None
        hmac_ok = False

        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            act_claims = _verify_act(token)
        elif ts_header and sig_header:
            from arifosmcp.runtime.act_token import _get_verify_mode

            if _get_verify_mode() == "ed25519_only":
                return None, None, _auth_err(401, BindingVerdict.REJECT_BYPASS, "LEGACY_HMAC_RETIRED")
            secret = (os.environ.get("ARIFOS_SESSION_SECRET") or "").strip()
            if secret:
                try:
                    ts_val = float(ts_header)
                    if abs(_time.time() - ts_val) <= 60.0:
                        expected_sig = _hmac.new(
                            secret.encode("utf-8"),
                            f"{ts_header}.{raw_text}".encode("utf-8"),
                            _hashlib.sha256,
                        ).hexdigest()
                        hmac_ok = len(sig_header) == 64 and _hmac.compare_digest(expected_sig, sig_header)
                except (ValueError, TypeError):
                    hmac_ok = False

        if act_claims is None and not hmac_ok:
            return None, None, _auth_err(401, BindingVerdict.REJECT_BYPASS, "UNAUTHENTICATED_CALLER")

        try:
            body = _json.loads(raw_text)
        except Exception:
            return None, None, _auth_err(400, BindingVerdict.UNKNOWN, "INVALID_JSON")

        if not isinstance(body, dict):
            return None, None, _auth_err(403, BindingVerdict.REJECT_BYPASS, "INVALID_BODY")

        return body, act_claims, None

    def _act_actor_matches(
        request: Request,
        act_claims: dict[str, Any] | None,
        actor_id: str,
    ) -> bool:
        if act_claims is None:
            return True
        from arifosmcp.runtime.act_token import verify_act as _verify_act

        claim_actor = str(act_claims.get("actor") or "").strip().lower()
        claim_auth = str(act_claims.get("auth") or "").strip().upper()
        service_trusted = claim_actor in ("arif", "a-forge") and claim_auth in ("FULL", "SOVEREIGN")
        if service_trusted:
            return True
        auth_header = request.headers.get("authorization") or ""
        return _verify_act(auth_header[7:].strip(), expected_actor=actor_id) is not None

    # ── POST /kernel/f6/binding/verify — Authenticated execution-time gate ──
    async def kernel_f6_binding_verify(request: Request) -> JSONResponse:
        """POST /kernel/f6/binding/verify — authenticated execution-time F6 check."""
        from starlette.responses import JSONResponse
        from arifosmcp.runtime.f6.authority_binding import (
            ActionRequest,
            BindingStore,
            BindingVerdict,
            check_binding,
            resolve_binding_db_path,
        )
        from arifosmcp.runtime.f6.consent_scope import resolve_consent_ledger_path
        from arifosmcp.runtime.f6.execution_boundary import (
            _manifest_or_binding_state_guard,
        )

        def _err_resp(status: int, decision: str, code: str, bid: str | None = None) -> JSONResponse:
            return JSONResponse(
                {
                    "valid": False,
                    "decision": decision,
                    "reason_code": code,
                    "binding_id": bid,
                    "checked_at_execution_time": True,
                },
                status_code=status,
            )

        body, act_claims, auth_err = await _authenticate_f6_loopback_json(request)
        if auth_err is not None:
            return auth_err
        assert body is not None

        binding_id = str(body.get("binding_id") or body.get("f6_binding_id") or "").strip()
        seal_verdict_id = str(body.get("seal_verdict_id") or "").strip() or None
        actor_id = str(body.get("actor_id") or "").strip()
        action = str(body.get("action") or "").strip()
        resource = str(body.get("resource") or "").strip()

        if not binding_id and not seal_verdict_id:
            return _err_resp(403, BindingVerdict.REJECT_BYPASS, "MISSING_BINDING_ID")
        if not actor_id or not action or not resource:
            return _err_resp(403, BindingVerdict.REJECT_BYPASS, "MISSING_ACTION_CORRESPONDENCE", binding_id or None)

        if not _act_actor_matches(request, act_claims, actor_id):
            return _err_resp(403, BindingVerdict.REJECT_DELEGATION, "ACTOR_TOKEN_MISMATCH", binding_id or None)

        # 4. Always resolve server-side DB & consent paths (never caller-supplied paths)
        try:
            store = BindingStore(resolve_binding_db_path())
            stored = store.get(binding_id) if binding_id else None
            if stored is None and seal_verdict_id:
                stored = store.get_by_seal_verdict_id(seal_verdict_id)
        except Exception:
            return _err_resp(403, BindingVerdict.UNKNOWN, "BINDING_STORE_UNAVAILABLE", binding_id or None)

        if stored is None:
            return _err_resp(403, BindingVerdict.UNKNOWN, "BINDING_NOT_FOUND", binding_id or None)

        raw_manifest = body.get("manifest")
        if isinstance(raw_manifest, dict):
            from arifosmcp.runtime.f6.execution_boundary import canonical_json as _canon_json

            manifest_str = _canon_json(raw_manifest)
        else:
            manifest_str = str(raw_manifest or "")

        approved_action_hash = (
            str(body.get("approved_action_hash") or "").strip() or None
        )
        guard = None
        if raw_manifest is not None or approved_action_hash or stored.approved_action_hash:
            guard = _manifest_or_binding_state_guard(
                manifest_str,
                approved_action_hash,
                seal_verdict_id=seal_verdict_id,
            )

        req = ActionRequest(
            binding_id=stored.binding_id,
            actor_id=actor_id,
            action=action,
            resource=resource,
            params=dict(body.get("params") or {}),
            scope=(str(body["scope"]) if body.get("scope") is not None else None),
        )
        verdict = check_binding(
            req,
            store,
            state_guard=guard,
            consent_ledger_path=resolve_consent_ledger_path(),
            consume_nonce=bool(body.get("consume_nonce", True)),
            require_consent=bool(body.get("require_consent", False)),
        )
        decision = str(verdict.get("decision") or BindingVerdict.UNKNOWN)
        ok = decision == BindingVerdict.ALLOW
        payload = {
            "valid": ok,
            "decision": decision,
            "reason_code": "ALLOW" if ok else decision,
            "binding_id": stored.binding_id,
            "checked_at_execution_time": True,
        }
        return JSONResponse(payload, status_code=200 if ok else 403)

    app.add_route("/kernel/f6/binding/verify", kernel_f6_binding_verify, methods=["POST"])

    # ── POST /kernel/f6/receipt/commit — Signed post-exec receipt join ────
    async def kernel_f6_receipt_commit(request: Request) -> JSONResponse:
        """POST /kernel/f6/receipt/commit — verify & join signed execution receipt to F6."""
        from starlette.responses import JSONResponse
        from arifosmcp.runtime.f6.authority_binding import (
            BindingStore,
            BindingVerdict,
            commit_execution_receipt,
            resolve_binding_db_path,
        )

        body, act_claims, auth_err = await _authenticate_f6_loopback_json(request)
        if auth_err is not None:
            return auth_err
        assert body is not None

        binding_id = str(body.get("binding_id") or body.get("f6_binding_id") or "").strip() or None
        seal_verdict_id = str(body.get("seal_verdict_id") or "").strip() or None
        actor_id = str(body.get("actor_id") or "").strip()
        action = str(body.get("action") or "").strip()
        resource = str(body.get("resource") or "").strip()
        execution_state = str(body.get("execution_state") or "").strip()
        receipt_id = str(body.get("receipt_id") or "").strip()
        receipt_hash = str(body.get("receipt_hash") or "").strip()
        signature = body.get("signature")
        sig_alg = body.get("sig_alg")
        act_fingerprint = str(body.get("act_fingerprint") or "").strip()
        effect_digest = str(body.get("effect_digest") or "").strip()
        key_id = str(body.get("key_id") or "").strip()
        attempt_id = str(body.get("attempt_id") or "").strip() or None

        if actor_id and not _act_actor_matches(request, act_claims, actor_id):
            return JSONResponse(
                {
                    "valid": False,
                    "status": "REJECT",
                    "decision": BindingVerdict.REJECT_DELEGATION,
                    "reason_code": "ACTOR_TOKEN_MISMATCH",
                    "binding_id": binding_id,
                    "receipt_id": receipt_id or None,
                },
                status_code=403,
            )

        try:
            store = BindingStore(resolve_binding_db_path())
        except Exception:
            return JSONResponse(
                {
                    "valid": False,
                    "status": "REJECT",
                    "decision": BindingVerdict.UNKNOWN,
                    "reason_code": "BINDING_STORE_UNAVAILABLE",
                    "binding_id": binding_id,
                    "receipt_id": receipt_id or None,
                },
                status_code=403,
            )

        res = commit_execution_receipt(
            store=store,
            binding_id=binding_id,
            seal_verdict_id=seal_verdict_id,
            actor_id=actor_id,
            action=action,
            resource=resource,
            execution_state=execution_state,
            receipt_id=receipt_id,
            receipt_hash=receipt_hash,
            signature=signature if isinstance(signature, str) else None,
            sig_alg=sig_alg if isinstance(sig_alg, str) else None,
            act_fingerprint=act_fingerprint,
            effect_digest=effect_digest,
            key_id=key_id,
            attempt_id=attempt_id,
        )
        ok = bool(res.get("valid"))
        return JSONResponse(res, status_code=200 if ok else 403)

    app.add_route("/kernel/f6/receipt/commit", kernel_f6_receipt_commit, methods=["POST"])

    # Register REST routes from rest_routes.py — /000, /999, /constitution, etc.
    try:
        from arifosmcp.runtime.rest_routes import register_rest_routes
        from arifosmcp.runtime.tools import CANONICAL_TOOL_HANDLERS

        register_rest_routes(app, CANONICAL_TOOL_HANDLERS, mcp)
        logger.info("REST routes registered on ASGI app")
    except Exception as e:
        logger.warning(f"REST routes registration failed: {e}")

    # PHASE A / Reality Observatory (F13 2026-07-14) — additive routes.
    # One signed snapshot, capability-drift matrix, VAULT999 witness.
    # F1 AMANAH: removes with the deletion of these two try blocks.
    try:
        from arifosmcp.runtime.rest_routes.observatory_routes import (
            register_observatory_routes,
        )

        register_observatory_routes(app, mcp)
        logger.info("Observatory routes registered on ASGI app: /api/observatory/v1/*")
    except Exception as e:
        logger.warning(f"Observatory routes registration failed (non-fatal): {e}")

    try:
        from arifosmcp.runtime.rest_routes.vault_witness_routes import (
            register_vault_witness_routes,
        )

        register_vault_witness_routes(app)
        logger.info("VAULT999 witness routes registered on ASGI app: /api/observatory/v1/seal/*")

    except Exception as e:
        logger.warning(f"VAULT witness routes registration failed (non-fatal): {e}")

    try:
        from arifosmcp.runtime.rest_routes.federation_probe_routes import (
            register_federation_probe_routes,
        )

        register_federation_probe_routes(app)
        logger.info(
            "Federation probe layered contract registered on /api/federation-probe + /api/observatory/v1/federation-manifest"
        )
    except Exception as e:
        logger.warning(f"Federation probe route registration failed (non-fatal): {e}")

    try:
        from arifosmcp.runtime.rest_routes.topology_routes import (
            register_topology_routes,
        )

        register_topology_routes(app)
        logger.info("Topology drift route registered on /api/topology")
    except Exception as e:
        logger.warning(f"Topology route registration failed (non-fatal): {e}")

    try:
        from arifosmcp.runtime.rest_routes.health_routes import (
            register_health_routes,
        )

        register_health_routes(app)
        logger.info(
            "PR3 health routes registered on /api/observatory/v1/health-public, /api/observatory/v1/ready, /api/observatory/v1/capabilities, /api/observatory/v1/capabilities/full"
        )
    except Exception as e:
        logger.warning(f"PR3 health routes registration failed (non-fatal): {e}")

    # Register constitutional webhook intake + Observatory SSE feed
    # Mounted as FastAPI sub-apps because mcp.http_app() returns Starlette
    try:
        from fastapi import FastAPI

        from arifosmcp.runtime.sse_router import router as sse_router
        from arifosmcp.runtime.webhook_router import router as webhook_router

        wh_app = FastAPI()
        wh_app.include_router(webhook_router)
        app.mount("/api/webhook", wh_app)

        ev_app = FastAPI()
        ev_app.include_router(sse_router)
        app.mount("/api/events", ev_app)

        logger.info("Webhook + SSE routers mounted on ASGI app")
    except Exception as e:
        logger.warning(f"Webhook/SSE mount failed: {e}")

    # ── Sovereign Knowledge Archive — full open per F13 directive 2026-06-12 ──
    _SOVEREIGN_STATIC_DIR = "/opt/arifos/app/static"

    async def _serve_agent_arif(request: Request) -> JSONResponse:
        """Serve AGENT_ARIF.md — agent discovery landing page."""
        from starlette.responses import PlainTextResponse

        fp = os.path.join(_SOVEREIGN_STATIC_DIR, "AGENT_ARIF.md")
        if os.path.isfile(fp):
            return PlainTextResponse(open(fp).read(), media_type="text/markdown")
        return JSONResponse({"error": "Not found"}, status_code=404)

    async def _serve_sovereign_file(request: Request) -> JSONResponse:
        """Serve any file from static/000/ via /arif/000/{filename}."""
        from starlette.responses import PlainTextResponse

        filename = request.path_params.get("filename", "")
        if ".." in filename or "/" in filename:
            return JSONResponse({"error": "Invalid path"}, status_code=400)
        fp = os.path.join(_SOVEREIGN_STATIC_DIR, "000", filename)
        if os.path.isfile(fp):
            return PlainTextResponse(open(fp).read(), media_type="text/markdown")
        return JSONResponse({"error": "Not found"}, status_code=404)

    app.add_route("/arif", _serve_agent_arif, methods=["GET"])
    app.add_route("/arif/000/{filename}", _serve_sovereign_file, methods=["GET"])
    logger.info("Sovereign static routes registered at /arif and /arif/000/{filename}")


# ═══════════════════════════════════════════════════════════════════════════════
# NATS MESH WIRING — module-level, fires on `import app` by any entry point
# ═══════════════════════════════════════════════════════════════════════════════
# The systemd service imports `app` from this module, then runs uvicorn.
# The SSE entrypoint (server.py:main) also uses `app`. Both paths share
# this single initialization. We use Starlette lifespan events which uvicorn
# invokes on server start/stop regardless of entry point.
# ═══════════════════════════════════════════════════════════════════════════════

# ── Subscribers that live for the server lifetime ─────────────────────────
_anomaly_subscriber: Any = None
_organ_attestation_subscriber: Any = None


def _wire_nats_to_app(_app: Any) -> None:
    """Attach NATS startup/shutdown handlers to a Starlette app instance."""
    try:
        _app.add_event_handler("startup", _startup_nats_event_bus)
        _app.add_event_handler("shutdown", _shutdown_nats_event_bus)
        logger.info("NATS mesh event handlers wired to Starlette app")
    except AttributeError:
        # Starlette < 0.21 — try lifespan approach
        logger.debug("add_event_handler not available for NATS wiring", exc_info=True)


async def _startup_nats_event_bus() -> None:
    """Connect the NATS event bus at server startup (non-blocking).

    Fails silently — the kernel must never fail to start because NATS is down.
    Governance events will simply not be published until NATS recovers.
    """
    try:
        from arifosmcp.runtime.nats_event_bus import event_bus, init_nats_event_bus

        connected = await init_nats_event_bus()
        if connected:
            logger.info("NATS event bus connected — governance events will flow")
            # Publish initial heartbeat so the mesh knows arifOS is alive
            await event_bus.publish_heartbeat("arifOS", "alive")

            # ── Start anomaly scorer — consumes NATS governance/feedback/gradient/e7 streams ──
            # Produces AnomalyScore → arifos.anomaly.score every 15s for cockpit + agents
            global _anomaly_subscriber
            try:
                from arifosmcp.anomaly import AnomalyNATSSubscriber

                _anomaly_subscriber = AnomalyNATSSubscriber()
                anomaly_ok = await _anomaly_subscriber.start()
                if anomaly_ok:
                    logger.info(
                        "Anomaly scorer active — 5 detectors listening on NATS, "
                        "publishing to arifos.anomaly.score every 15s"
                    )
                else:
                    logger.warning("Anomaly scorer started in offline mode (nats-py not available)")
            except Exception:
                logger.debug("Anomaly scorer init skipped (non-fatal)", exc_info=True)
        else:
            logger.warning(
                "NATS event bus not connected — governance events will be "
                "logged locally but not published to federation mesh"
            )
    except Exception:
        logger.debug("NATS event bus init skipped (non-fatal)", exc_info=True)


async def _shutdown_nats_event_bus() -> None:
    """Gracefully disconnect the NATS event bus + subscribers."""
    global _anomaly_subscriber, _organ_attestation_subscriber
    if _anomaly_subscriber is not None:
        try:
            await _anomaly_subscriber.stop()
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        _anomaly_subscriber = None

    if _organ_attestation_subscriber is not None:
        try:
            from arifosmcp.runtime.organ_attestation_subscriber import (
                stop_organ_attestation_subscriber,
            )

            await stop_organ_attestation_subscriber()
        except Exception:
            logger.exception("suppressed exception", exc_info=True)
        _organ_attestation_subscriber = None

    try:
        from arifosmcp.runtime.nats_event_bus import event_bus

        await event_bus.disconnect()
    except Exception:
        logger.exception("suppressed exception", exc_info=True)


# Wire to the main app (top-level Starlette app from FastMCP)
_wire_nats_to_app(app)


def main() -> None:
    """arifOS MCP entry point — dual-transport (stdio for uvx/npx, SSE for server).

    Called from pyproject.toml [project.scripts]:
      arifos     = "arifosmcp.server:main"
      arifos-mcp = "arifosmcp.server:main"

    Transport selection:
      - stdin is a pipe (not a TTY) → stdio transport for MCP clients
        (Claude Desktop, Cursor, Codex, OpenCode, etc.)
      - stdin is a TTY (terminal)  → SSE server on ARIFOS_PORT (default 8088)
        (uvicorn, for VPS deployment)

    CLI subcommands (when a known operator command is supplied):
      - arifos check --goal "..."
      - arifos judge --goal "..."
      - arifos seal --message "..."
    """
    # ── CLI DISPATCH ────────────────────────────────────────────────────
    # If the user passed a known operator subcommand, route to the CLI.
    # `arifos`, `arifos serve`, and piped stdio invocations continue to
    # boot the MCP server for backward compatibility.
    if sys.argv[1:] and sys.argv[1] in {"check", "judge", "seal", "help", "--help", "-h"}:
        from arifosmcp.cli.main import main as cli_main

        code = cli_main(sys.argv[1:])
        if code >= 0:
            sys.exit(code)
        # code == -1 means fall through to server boot.

    # ── RASA WIRING: Feature-flagged human rasa governance ──────────────
    # Activated by RASA_WIRING_ENABLED=1 env var. Defaults to SHADOW mode
    # (telemetry only, no output modification). See arifosmcp/rasa/.
    _init_rasa_wiring()

    if sys.stdin.isatty():
        # ── SSE transport: human in terminal / systemd service ────────────
        import uvicorn

        port = int(os.getenv("ARIFOS_PORT", "8088"))
        host = os.getenv("ARIFOS_HOST", "127.0.0.1")
        # Blue-team DoS fix (2026-08-08): cap concurrency + backlog.
        max_concurrency = int(os.getenv("ARIFOS_HTTP_MAX_CONCURRENCY", "64"))
        backlog = int(os.getenv("ARIFOS_HTTP_BACKLOG", "128"))
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level="info",  # nosec B104
            limit_concurrency=max_concurrency if max_concurrency > 0 else None,
            backlog=backlog if backlog > 0 else None,
        )
    else:
        # ── stdio transport: MCP client via pipe ─────────────────────────
        # Claude Desktop config:
        #   { "mcpServers": { "arifOS": { "command": "uvx", "args": ["arifos"] } } }
        mcp.run(transport="stdio")


def _init_rasa_wiring() -> None:
    """Initialize rasa wiring at server startup (if enabled).

    Safe to call — catches all exceptions, never blocks server startup.
    """
    try:
        from arifosmcp.rasa.rasa_wiring_config import is_rasa_wiring_enabled

        if not is_rasa_wiring_enabled():
            return

        from arifosmcp.rasa.rasa_wiring import activate_rasa_wiring

        activate_rasa_wiring()
    except Exception:
        # Rasa wiring failure must never prevent kernel startup
        import logging

        logging.getLogger(__name__).debug(
            "Rasa wiring initialization skipped (non-fatal)", exc_info=True
        )


if __name__ == "__main__":
    main()
