"""
arifOS Resource Gate — verified-actor enforcement for canonical MCP resources.
═══════════════════════════════════════════════════════════════════════════════

Failure class this closes (F13 2026-10-20, continued 2027-01-02):
The public MCP surface (mcp.arif-fazil.com) is unauthenticated. Several
canonical resources declare ``requires_actor_verified: true`` in their
``---arifos_meta`` header, yet were registered as plain ``TextResource``
objects — so the declaration was prose, not enforcement. Any anonymous
caller could read the full body.

The one resource that already enforced this correctly, ``arifos://carry-forward``
(``runtime/fastmcp_ext/resources.py``), does so inside its handler via
``_caller_is_verified_actor()``. This module makes that same gate available to
any resource whose header declares it, at the point of registration, so the
declaration and the behaviour cannot drift.

Verification is cryptographic only: a verified ACT (``act_v1`` with ``av=true``
and ``auth != OBSERVE_ONLY``). A caller who merely types a name into ``actor_id``
is not a verified actor.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastmcp.resources.types import ResourceContent, ResourceResult, TextResource

# Matches the governance field in the ---arifos_meta preamble.
_GATE_FIELD_RE = re.compile(r"^requires_actor_verified:\s*(true|false)\s*$", re.MULTILINE)

REDACTION_NOTE = (
    "This resource declares requires_actor_verified: true. Its body is sovereign "
    "or high-blast-radius context and is not served to unverified callers. Call "
    "arif_init with an Ed25519 actor_signature to obtain a verified ACT, then "
    "re-request with header: Authorization: Bearer <session_token>."
)


def _caller_is_verified_actor() -> bool:
    """Delegate to the canonical verifier (lazy import avoids an import cycle)."""
    try:
        from arifosmcp.runtime.fastmcp_ext.resources import _caller_is_verified_actor as _verify

        return bool(_verify())
    except Exception:
        # Fail closed: an unusable verifier must never widen access.
        return False


def _header_declares_gate(text: str | None) -> bool:
    """True when the resource's own ---arifos_meta header declares the gate."""
    match = _GATE_FIELD_RE.search(text or "")
    return bool(match and match.group(1) == "true")


class VerifiedTextResource(TextResource):
    """A TextResource whose body is served only to a verified actor.

    When ``requires_actor_verified`` is true (set explicitly, or inherited from a
    header that declares it) an unverified caller receives a typed redaction
    envelope instead of the body. ``_meta`` is preserved so provenance survives.
    """

    requires_actor_verified: bool = False

    def _gate_active(self) -> bool:
        return self.requires_actor_verified or _header_declares_gate(self.text)

    @property
    def gate_active(self) -> bool:
        return self._gate_active()

    async def read(self) -> ResourceResult:
        if self._gate_active() and not _caller_is_verified_actor():
            payload: dict[str, Any] = {
                "uri": str(self.uri),
                "redacted": True,
                "reason": "verified_actor_required",
                "requires_actor_verified": True,
                "note": REDACTION_NOTE,
            }
            return ResourceResult(
                contents=[
                    ResourceContent(
                        content=json.dumps(payload, ensure_ascii=False, indent=2),
                        mime_type="application/json",
                    )
                ]
            )
        return await super().read()
