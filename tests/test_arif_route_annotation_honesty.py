"""arif_route annotations must not claim read-only: with organ_tool it bridges to other organs and spends session budget.
Found by FI-002 MCP audit 2026-12-13 (TDQS: readOnlyHint=true contradicted the description 'Read-only unless organ_tool is supplied')."""
from arifosmcp.constitutional_map import _TOOL_ANNOTATIONS


def test_arif_route_is_not_declared_read_only_or_idempotent():
    a = _TOOL_ANNOTATIONS["arif_route"]
    assert a["readOnlyHint"] is False
    assert a["idempotentHint"] is False
    assert a["openWorldHint"] is True


def test_arif_route_is_not_declared_destructive():
    # bridge dispatch is a read-only allowlist; claiming destructive would over-block legitimate routing
    assert _TOOL_ANNOTATIONS["arif_route"]["destructiveHint"] is False
