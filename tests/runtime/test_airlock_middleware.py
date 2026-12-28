import json
import pytest
from arifosmcp.transport import AirlockASGIMiddleware as ExportedAirlockASGIMiddleware
from arifosmcp.transport.airlock import (
    AirlockASGIMiddleware,
    process_request,
    record_airlock_result,
    reset_airlock_metrics,
    get_airlock_metrics,
)
from arifosmcp.transport.canonical_envelope import CanonicalEnvelope
from arifosmcp.transport.dialects.streamable_http import streamable_http_adapter
from arifosmcp.transport.errors import TransportFaultCode, build_transport_error_envelope


def test_transport_package_reexports_real_middleware():
    assert ExportedAirlockASGIMiddleware is AirlockASGIMiddleware


def test_streamable_http_canary_tools_do_not_require_session():
    result = streamable_http_adapter(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "arif_ping", "arguments": {}},
        }
    )
    assert result.transport_error is None
    assert result.envelope is not None
    assert result.envelope.tool_name == "arif_ping"
    assert result.envelope.tool_args == {}


def test_unexposed_legacy_name_is_naming_fault_not_session_fault():
    """A name absent from the live public surface must not be answered with a
    session fault. Regression: `arif_session_init` (legacy, still taught by our
    own docs and scripts/init_live_demo.py) returned ARIF_SESSION_NOT_FOUND, so
    an external auditor concluded the kernel had a bootstrap paradox — "init
    requires the session init creates". Measured 2026-10-01.
    """
    for legacy in ("arif_session_init", "session_init", "forge_session_init", "zzz"):
        result = streamable_http_adapter(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": legacy, "arguments": {}},
            }
        )
        assert result.transport_error is None, f"{legacy}: naming fault reported as session fault"
        assert result.envelope is not None, f"{legacy}: must fall through to dispatch"
        assert result.envelope.tool_name == legacy


def test_exposed_read_verb_still_requires_session():
    """The naming-fault fix must not un-gate registered verbs."""
    result = streamable_http_adapter(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "arif_observe", "arguments": {}},
        }
    )
    assert result.transport_error is not None
    assert result.transport_error["error"]["data"]["code"] == "ARIF_SESSION_NOT_FOUND"


def test_session_fault_message_does_not_overclaim_scope():
    """Only read-class verbs are blocked pre-session under partial_enforce, so
    the envelope must not claim a session is needed for "all remote operations".
    """
    result = streamable_http_adapter(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {"name": "arif_observe", "arguments": {}},
        }
    )
    message = result.transport_error["error"]["message"]
    assert "all remote operations" not in message
    assert "arif_init" in message, "must still name the fix"


def test_transport_error_preserves_jsonrpc_id():
    error = build_transport_error_envelope(
        TransportFaultCode.ARIF_SESSION_NOT_FOUND,
        "missing session",
        request_id="rpc-123",
    )
    assert error["jsonrpc"] == "2.0"
    assert error["id"] == "rpc-123"


def test_protocol_mismatch_returns_dict_not_exception():
    """Regression: bare AirlockError in transport_error crashed metrics → MCP 500."""
    result = process_request(
        {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "initialize",
            "protocol_version": "99.99.99",
        }
    )
    assert result.envelope is None
    assert isinstance(result.transport_error, dict)
    assert result.transport_error["id"] == 42
    assert "error" in result.transport_error
    reset_airlock_metrics()
    record_airlock_result(result, mode="shadow")  # must not raise
    metrics = get_airlock_metrics()
    assert metrics["transport_errors"] == 1
    assert metrics["last_error"]["code"] == "ARIF_PROTOCOL_VERSION_MISMATCH"


class MockASGIApp:
    def __init__(self):
        self.scope = None

    async def __call__(self, scope, receive, send):
        self.scope = scope
        # Consume receive
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'{"jsonrpc": "2.0", "result": {"ok": true}, "id": 1}',
            }
        )


@pytest.mark.anyio
async def test_airlock_middleware_off(monkeypatch):
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "off")
    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }

    async def mock_receive():
        return {
            "type": "http.request",
            "body": b'{"jsonrpc": "2.0", "method": "arif_ping", "params": {}, "id": 1}',
            "more_body": False,
        }

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive, mock_send)
    assert app.scope is not None
    assert "airlock_envelope" not in app.scope


@pytest.mark.anyio
async def test_airlock_middleware_shadow(monkeypatch):
    reset_airlock_metrics()
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [
            (b"content-type", b"application/json"),
            (b"mcp-session-id", b"test-session-123"),
        ],
    }

    async def mock_receive():
        return {
            "type": "http.request",
            "body": b'{"jsonrpc": "2.0", "method": "arif_ping", "params": {}, "id": 1}',
            "more_body": False,
        }

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive, mock_send)
    assert app.scope is not None
    assert "airlock_envelope" in app.scope
    env = app.scope["airlock_envelope"]
    assert isinstance(env, CanonicalEnvelope)
    assert env.tool_name == "arif_ping"
    assert env.session_state["transport"]["mcp_session_id"] == "test-session-123"
    metrics = get_airlock_metrics()
    assert metrics["total_requests"] == 1
    assert metrics["normalized_ok"] == 1


@pytest.mark.anyio
async def test_airlock_middleware_enforce_success(monkeypatch):
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "enforce")
    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [
            (b"content-type", b"application/json"),
            (b"mcp-session-id", b"enforce-sess"),
        ],
    }

    async def mock_receive():
        return {
            "type": "http.request",
            "body": b'{"jsonrpc": "2.0", "method": "arif_ping", "params": {}, "id": 1}',
            "more_body": False,
        }

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive, mock_send)
    assert app.scope is not None
    assert "airlock_envelope" in app.scope
    env = app.scope["airlock_envelope"]
    assert env.tool_name == "arif_ping"
    assert env.session_state["transport"]["mcp_session_id"] == "enforce-sess"


@pytest.mark.anyio
async def test_airlock_middleware_enforce_block(monkeypatch):
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "enforce")
    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }

    async def mock_receive():
        return {
            "type": "http.request",
            "body": b'{"jsonrpc": "2.0", "method": "arif_ping", "dialect": "unknown-dialect", "id": 1}',
            "more_body": False,
        }

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive, mock_send)
    assert app.scope is None
    assert len(responses) == 2
    assert responses[0]["type"] == "http.response.start"
    assert responses[0]["status"] == 200

    body = json.loads(responses[1]["body"].decode())
    assert "error" in body
    assert body["error"]["data"]["code"] == "ARIF_TRANSPORT_MISMATCH"
    assert body["id"] == 1


@pytest.mark.anyio
async def test_airlock_middleware_partial_blocks_read_like_errors(monkeypatch):
    reset_airlock_metrics()
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "partial_enforce")
    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }

    async def mock_receive():
        return {
            "type": "http.request",
            "body": b'{"jsonrpc": "2.0", "method": "arif_ping", "dialect": "unknown-dialect", "id": 7}',
            "more_body": False,
        }

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive, mock_send)
    assert app.scope is None
    assert (b"x-arifos-airlock", b"partial-block") in responses[0]["headers"]
    body = json.loads(responses[1]["body"].decode())
    assert body["id"] == 7
    metrics = get_airlock_metrics()
    assert metrics["blocked"] == 1
    assert metrics["partial_enforced"] == 1


@pytest.mark.anyio
async def test_airlock_middleware_receive_timeout(monkeypatch):
    import asyncio

    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    monkeypatch.setenv("ARIF_AIRLOCK_RECEIVE_TIMEOUT", "0.05")

    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }

    async def mock_receive_stalled():
        await asyncio.sleep(0.5)
        return {"type": "http.request", "body": b"", "more_body": False}

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive_stalled, mock_send)
    assert app.scope is None
    assert len(responses) == 2
    assert responses[0]["status"] == 408
    assert (b"x-arifos-airlock", b"timeout") in responses[0]["headers"]


@pytest.mark.anyio
async def test_airlock_middleware_client_disconnect(monkeypatch):
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = MockASGIApp()
    middleware = AirlockASGIMiddleware(app)

    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }

    async def mock_receive_disconnect():
        return {"type": "http.disconnect"}

    responses = []

    async def mock_send(message):
        responses.append(message)

    await middleware(scope, mock_receive_disconnect, mock_send)
    assert app.scope is None
    assert len(responses) == 0


class RecordingASGIApp:
    """ASGI stub that records received body + scope and returns a programmable JSON body."""

    def __init__(self, response_payload: dict | None = None):
        self.received_bodies: list[bytes] = []
        self.received_scopes: list[dict] = []
        self.response_payload = response_payload or {"jsonrpc": "2.0", "result": {"ok": True}, "id": 1}

    async def __call__(self, scope, receive, send):
        self.received_scopes.append(scope)
        msg = await receive()
        self.received_bodies.append(msg.get("body", b""))
        body = json.dumps(self.response_payload).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})


def _make_receive(payload: bytes):
    sent = False

    async def _recv():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    return _recv


def _make_send(bucket: list[dict]):
    async def _send(message: dict) -> None:
        bucket.append(message)

    return _send


def _header_map(headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers}


@pytest.mark.anyio
async def test_airlock_malformed_json_does_not_crash_500(monkeypatch):
    """Malformed JSON POST must not raise unhandled JSONDecodeError inside Airlock."""
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = RecordingASGIApp()
    middleware = AirlockASGIMiddleware(app)
    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"content-type", b"application/json")],
    }
    responses = []
    await middleware(scope, _make_receive(b"{not-valid-json"), _make_send(responses))
    assert len(responses) == 2
    assert responses[0]["status"] == 200


@pytest.mark.anyio
async def test_airlock_non_ascii_session_header_does_not_crash_500(monkeypatch):
    """Non-ASCII mcp-session-id header must not raise UnicodeEncodeError on response echo."""
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = RecordingASGIApp(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"content": [{"type": "text", "text": json.dumps({"session_id": "SEAL-1234567890abcdef"})}]},
        }
    )
    middleware = AirlockASGIMiddleware(app)
    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [
            (b"content-type", b"application/json"),
            (b"mcp-session-id", "café-fixation".encode("utf-8")),
        ],
    }
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "arif_init", "arguments": {}}}
    ).encode("utf-8")
    responses = []
    await middleware(scope, _make_receive(payload), _make_send(responses))
    assert len(responses) == 2
    assert responses[0]["status"] == 200


@pytest.mark.anyio
async def test_airlock_rejects_client_fixated_session_id(monkeypatch):
    """Client-invented Mcp-Session-Id not minted by initialize must NEVER bind an arifOS session."""
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = RecordingASGIApp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps({"session_id": "SEAL-abcdef0123456789"})}]},
        }
    )
    middleware = AirlockASGIMiddleware(app)

    # Attacker tries to fixate 'attacker-chosen-id' directly on arif_init without initialize
    init_body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "arif_init", "arguments": {}}}
    ).encode("utf-8")
    res1 = []
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [
                (b"content-type", b"application/json"),
                (b"mcp-session-id", b"attacker-chosen-id"),
            ],
        },
        _make_receive(init_body),
        _make_send(res1),
    )
    assert "attacker-chosen-id" not in middleware._tx_sessions
    assert "mcp-session-id" not in _header_map(res1[0]["headers"])

    # Subsequent call with attacker-chosen-id must NOT receive injected session_id
    obs_body = json.dumps(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "arif_observe", "arguments": {}}}
    ).encode("utf-8")
    res2 = []
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [
                (b"content-type", b"application/json"),
                (b"mcp-session-id", b"attacker-chosen-id"),
            ],
        },
        _make_receive(obs_body),
        _make_send(res2),
    )
    forwarded = json.loads(app.received_bodies[-1].decode("utf-8"))
    assert "session_id" not in forwarded["params"]["arguments"]


@pytest.mark.anyio
async def test_airlock_fifo_eviction_prevents_global_wipe_dos(monkeypatch):
    """Unauthenticated noise headers must not evict bound sessions, and cap uses bounded FIFO/LRU, not clear()."""
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = RecordingASGIApp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps({"session_id": "SEAL-legit111122223333"})}]},
        }
    )
    middleware = AirlockASGIMiddleware(app)

    # 1. Legitimate client calls initialize -> server mints transport ID
    r_init = []
    await middleware(
        {"type": "http", "path": "/mcp", "method": "POST", "headers": [(b"content-type", b"application/json")]},
        _make_receive(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()),
        _make_send(r_init),
    )
    legit_tx = _header_map(r_init[0]["headers"])["mcp-session-id"]

    # 2. Legitimate client calls arif_init with server-minted ID -> bound
    r_bind = []
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"content-type", b"application/json"), (b"mcp-session-id", legit_tx.encode("ascii"))],
        },
        _make_receive(
            json.dumps(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "arif_init", "arguments": {}}}
            ).encode()
        ),
        _make_send(r_bind),
    )
    assert middleware._tx_sessions.get(legit_tx) == "SEAL-legit111122223333"

    # 3. Flood 1005 noise requests with random client-invented headers -> legit session survives
    for i in range(1005):
        await middleware(
            {
                "type": "http",
                "path": "/mcp",
                "method": "POST",
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"mcp-session-id", f"flood-{i}".encode("ascii")),
                ],
            },
            _make_receive(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/list", "params": {}}).encode()),
            _noop_send,
        )
    assert middleware._tx_sessions.get(legit_tx) == "SEAL-legit111122223333"
    assert len(middleware._tx_sessions) == 1

    # 4. Minting 1005 new initialize sessions evicts oldest only (never clears table to 0/1)
    for i in range(1005):
        await middleware(
            {"type": "http", "path": "/mcp", "method": "POST", "headers": [(b"content-type", b"application/json")]},
            _make_receive(json.dumps({"jsonrpc": "2.0", "id": i, "method": "initialize", "params": {}}).encode()),
            _noop_send,
        )
    assert len(middleware._tx_sessions) == 1000


async def _noop_send(_msg):
    return None


@pytest.mark.anyio
async def test_airlock_server_minted_initialize_binds_and_forwards_session(monkeypatch):
    """Happy path: initialize mints ASCII ID, arif_init binds SEAL-*, tools/call injects session_id without clobbering explicit args."""
    monkeypatch.setenv("ARIF_AIRLOCK_MODE", "shadow")
    app = RecordingASGIApp(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"content": [{"type": "text", "text": json.dumps({"session_id": "SEAL-bound999988887777"})}]},
        }
    )
    middleware = AirlockASGIMiddleware(app)

    # initialize even with a client-supplied header mints a fresh server ID (no fixation)
    r_init = []
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"content-type", b"application/json"), (b"mcp-session-id", b"client-guess")],
        },
        _make_receive(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()),
        _make_send(r_init),
    )
    minted = _header_map(r_init[0]["headers"])["mcp-session-id"]
    assert minted != "client-guess"
    assert len(minted) == 32 and minted.isascii()

    # arif_init binds minted -> SEAL-bound999988887777
    r_bind = []
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"content-type", b"application/json"), (b"mcp-session-id", minted.encode("ascii"))],
        },
        _make_receive(
            json.dumps(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "arif_init", "arguments": {}}}
            ).encode()
        ),
        _make_send(r_bind),
    )
    assert _header_map(r_bind[0]["headers"])["mcp-session-id"] == minted

    # tools/call omitting session_id receives injected SEAL-bound999988887777 + updated content-length
    raw_call = json.dumps(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "arif_observe", "arguments": {"query": "hi"}}}
    ).encode()
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(raw_call)).encode("ascii")),
                (b"mcp-session-id", minted.encode("ascii")),
            ],
        },
        _make_receive(raw_call),
        _noop_send,
    )
    fwd_body = app.received_bodies[-1]
    fwd = json.loads(fwd_body.decode("utf-8"))
    assert fwd["params"]["arguments"]["session_id"] == "SEAL-bound999988887777"
    assert _header_map(app.received_scopes[-1]["headers"])["content-length"] == str(len(fwd_body))

    # tools/call carrying explicit session_id is never rewritten
    explicit_call = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "arif_observe", "arguments": {"session_id": "SEAL-explicit00001111"}},
        }
    ).encode()
    await middleware(
        {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"content-type", b"application/json"), (b"mcp-session-id", minted.encode("ascii"))],
        },
        _make_receive(explicit_call),
        _noop_send,
    )
    fwd2 = json.loads(app.received_bodies[-1].decode("utf-8"))
    assert fwd2["params"]["arguments"]["session_id"] == "SEAL-explicit00001111"


