"""A retired FI code must lead to the agent it always meant.

arif_init kept its own code table and it disagreed with AGENT_REGISTRY: a caller
sending "fi-002" was shown the card of opencode instead of claude-code.
"""

import json

from arifosmcp.boot.capability_surface import AGENT_REGISTRY
from arifosmcp.runtime.public_registry import build_server_json
from arifosmcp.tools.session import RETIRED_FI_CODES


def test_codes_agree_with_the_agent_registry():
    registry = {key[:6].lower(): key[7:].removesuffix("-cli") for key in AGENT_REGISTRY}
    shared = set(registry) & set(RETIRED_FI_CODES)
    assert {"fi-001", "fi-002", "fi-005", "fi-006"} <= shared
    for code in shared:
        assert RETIRED_FI_CODES[code].removesuffix("-cli") == registry[code]


def test_each_code_names_a_different_agent():
    assert len(set(RETIRED_FI_CODES.values())) == len(RETIRED_FI_CODES)


def test_public_tool_descriptions_teach_plain_names():
    assert "FI-0" not in json.dumps(build_server_json("https://mcp.arif-fazil.com"))
