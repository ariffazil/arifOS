"""Wire regression guards for MCP 2026-07-28 (zen pass, 2026-12-11).

G8: `ping` was REMOVED in 2026-07-28 (changelog major change 5). A removed
    method must be rejected like `logging/setLevel` (G9), not answered as a
    normal success.
G2: `tools/list` must carry a non-zero ttlMs so clients can cache the list
    (2026-07-28 minor change 5, CacheableResult). ttlMs=0 forced a full
    refetch on every call.
"""

import json
import pathlib

from arifosmcp.transport import resulttype_asgi as rta

BRIDGE = pathlib.Path(__file__).resolve().parents[2] / "arifosmcp" / "runtime" / "mcp_transport_bridge.py"


def _inject(method: str, result: dict) -> dict:
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
    out = bytearray()
    rta._inject_all(raw, method, out)
    return json.loads(bytes(out))["result"]


def test_tools_list_ttl_is_cacheable():
    scope, ttl = rta._RESULT_CACHE["tools/list"]
    assert scope == "private"
    assert ttl > 0, "ttlMs=0 defeats client caching of tools/list"


def test_tools_list_result_carries_nonzero_ttl():
    res = _inject("tools/list", {"tools": [{"name": "arif_init"}]})
    assert res["resultType"] == "complete"
    assert res["cacheScope"] == "private"
    assert res["ttlMs"] > 0
    assert res["tools"][0]["annotations"]["ttlMs"] > 0


def test_sdk_default_zero_ttl_is_filled_from_policy():
    """Live wire shape: the MCP SDK's ServerRunner fills `ttlMs` from a
    CacheHint whose default is ttl_ms=0 BEFORE the ASGI layer runs. A bare
    `not in` fill never fires, so the policy table was silently defeated and
    result.ttlMs stayed 0 on the live wire (measured 2026-12-11). The policy
    must win over an unfilled SDK default."""
    res = _inject("tools/list", {"tools": [{"name": "arif_init"}], "ttlMs": 0})
    assert res["ttlMs"] > 0, "SDK's unfilled default (0) must not defeat the policy"
    assert res["ttlMs"] == rta._RESULT_CACHE["tools/list"][1]
    assert res["tools"][0]["annotations"]["ttlMs"] > 0


def test_every_cacheable_list_has_positive_ttl():
    for method, (_scope, ttl) in rta._RESULT_CACHE.items():
        assert ttl > 0, f"{method} ttlMs must be > 0"


def test_ping_is_rejected_not_answered_in_2026_branch():
    src = BRIDGE.read_text()
    start = src.index('if method == "ping":')
    block = src[start : start + 900]
    assert '"error"' in block, "removed ping must return a JSON-RPC error"
    assert "-32601" in block
    assert '"result": {}' not in block, "removed ping must not answer as success"


def test_ping_and_setlevel_handled_consistently():
    src = BRIDGE.read_text()
    for m in ('if method == "ping":', 'if method == "logging/setLevel":'):
        start = src.index(m)
        assert "-32601" in src[start : start + 900], f"{m} must reject with -32601"
