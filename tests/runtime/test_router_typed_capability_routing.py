"""Type-aware capability routing: tool vs prompt vs resource (2026-12-30).

Live read-only probe of WEALTH (:18082) on 2026-12-30:
  * prompts/list → 7 prompts, incl. ``wealth_reality_intake_loop`` (required arg: ``query``)
  * tools/list   → 14 tools, NOT incl. ``wealth_reality_intake_loop``

MCP semantics: tools use tools/call, prompts use prompts/get, resources use
resources/read. A prompt dispatched through tools/call is a protocol error, and
the registry spine still lists these prompts under tools → PUBLIC_CANONICAL, so
the capability map must declare the kind explicitly and the resolver must honour
it even when the spine mislabels the name.

DITEMPA BUKAN DIBERI — Forged, Not Given.
"""

from __future__ import annotations

from arifosmcp import router as R

# Mirrors the spine as it is today: the prompt is (wrongly) listed as a
# PUBLIC_CANONICAL tool. The router must still refuse to treat it as a tool.
CALLABLE_MIRRORING_SPINE = {
    "WEALTH": {
        "wealth_reality_intake_loop": {
            "class": "PUBLIC_CANONICAL",
            "desc": "Reality ingestion loop",
            "organ": "WEALTH",
        },
        "capital_market": {"class": "PUBLIC_CANONICAL", "desc": "Market data", "organ": "WEALTH"},
        "capital_health": {"class": "PUBLIC_CANONICAL", "desc": "Health", "organ": "WEALTH"},
    }
}


def _prompt_item() -> R.ResolvedTool:
    items = [
        r
        for r in R.resolve_capability("WEALTH:query", 1, CALLABLE_MIRRORING_SPINE)
        if r.kind == "prompt"
    ]
    assert len(items) == 1
    return items[0]


def test_wealth_prompt_is_declared_as_prompt_not_tool():
    entry = R.CAPABILITY_TOOL_MAP["WEALTH:query"]
    assert "wealth_reality_intake_loop" not in entry["tool_names"]
    assert "wealth_reality_intake_loop" in entry["prompt_names"]


def test_no_capability_declares_one_name_as_both_tool_and_prompt():
    for cap_ref, entry in R.CAPABILITY_TOOL_MAP.items():
        overlap = set(entry.get("tool_names", [])) & set(entry.get("prompt_names", []))
        assert not overlap, f"{cap_ref} declares both: {sorted(overlap)}"


def test_prompt_never_resolves_as_a_tool_even_when_spine_lists_it():
    kinds = {r.tool_name: r.kind for r in R.resolve_capability("WEALTH:query", 1, CALLABLE_MIRRORING_SPINE)}
    assert kinds["wealth_reality_intake_loop"] == "prompt"
    assert kinds["capital_market"] == "tool"
    assert kinds["capital_health"] == "tool"


def test_prompt_dispatches_as_prompts_get_with_arguments():
    req = R.mcp_request_for(_prompt_item(), {"query": "harga emas hari ini"})
    assert req["ok"] is True
    assert req["method"] == "prompts/get"
    assert req["params"] == {
        "name": "wealth_reality_intake_loop",
        "arguments": {"query": "harga emas hari ini"},
    }


def test_prompt_without_required_arguments_fails_closed():
    req = R.mcp_request_for(_prompt_item(), None)
    assert req["ok"] is False
    assert req["error"] == "prompt_requires_arguments"
    assert req["method"] == "prompts/get"
    assert req["missing_arguments"] == ["query"]
    assert "params" not in req


def test_blank_required_argument_also_fails_closed():
    req = R.mcp_request_for(_prompt_item(), {"query": "   "})
    assert req["ok"] is False
    assert req["error"] == "prompt_requires_arguments"


def test_tool_dispatches_as_tools_call():
    item = [
        r
        for r in R.resolve_capability("WEALTH:query", 1, CALLABLE_MIRRORING_SPINE)
        if r.kind == "tool"
    ][0]
    req = R.mcp_request_for(item, {"symbol": "XAUUSD"})
    assert req["ok"] is True
    assert req["method"] == "tools/call"
    assert req["params"] == {"name": item.tool_name, "arguments": {"symbol": "XAUUSD"}}


def test_resource_dispatches_as_resources_read():
    item = R.ResolvedTool(
        capability_ref=R.CapabilityRef(organ="WEALTH", capability="query", stage=1),
        tool_name="wealth://prompts/index",
        tool_class="RESOURCE",
        tool_desc="WEALTH Prompts Index",
        organ="WEALTH",
        selection_reason="declared resource_uris entry",
        kind="resource",
        resource_uri="wealth://prompts/index",
    )
    req = R.mcp_request_for(item)
    assert req["ok"] is True
    assert req["method"] == "resources/read"
    assert req["params"] == {"uri": "wealth://prompts/index"}


def test_format_router_output_exposes_kind_and_mcp_method():
    cap_ref = R.CapabilityRef(organ="WEALTH", capability="query", stage=1)
    prompt_item = R.ResolvedTool(
        capability_ref=cap_ref,
        tool_name="wealth_reality_intake_loop",
        tool_class="PUBLIC_PROMPT",
        tool_desc="Reality ingestion loop",
        organ="WEALTH",
        selection_reason="declared prompt",
        kind="prompt",
        required_arguments=("query",),
    )
    result = R.RouterResult(
        verdict=R.RouterVerdict.READY,
        mission=R.Mission.OBSERVE,
        risk_class="C1",
        pipeline=[
            R.PipelineStage(
                stage=1,
                organ="WEALTH",
                tools=[prompt_item],
                can_parallel=True,
                mutation=False,
            )
        ],
        mutation_allowed=False,
        missing_evidence=[],
        warnings=[],
        errors=[],
        graph_hash="deadbeef",
        generated_at="2026-12-30T00:00:00+00:00",
    )
    out = R.format_router_output(result)
    stage = out["pipeline"][0]
    assert stage["tools"] == ["wealth_reality_intake_loop"]
    assert stage["resolved"] == [
        {
            "name": "wealth_reality_intake_loop",
            "kind": "prompt",
            "mcp_method": "prompts/get",
        }
    ]


def test_router_declares_no_prompt_as_callable_tool():
    violations = R.capability_map_violations()
    assert violations == []
