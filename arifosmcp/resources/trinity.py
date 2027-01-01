"""
arifos://trinity — AAA Trinity Lane Definitions
═══════════════════════════════════════════════
AGI proposes. ASI judges. APEX authorizes. FORGE executes.
Separation of powers is architectural, not aspirational.
"""

from __future__ import annotations

from fastmcp import FastMCP
from arifosmcp.resources._gate import VerifiedTextResource

TRINITY_TEXT = """\
---arifos_meta
resource_class: constitution
authority_level: SOVEREIGN_CANON
owner: ARIF_FAZIL
version: 2026.06.21
mutation_allowed: false
requires_actor_verified: true
requires_session: true
lease_required: false
blast_radius: HIGH
evidence_level: CANONICAL
staleness_policy: fail_closed
last_attested: 2026-06-22T00:00:00Z
truth_level: 1
---end_arifos_meta

arifOS AAA Trinity — Separation of Powers

┌─────────────────────────────────────────────────────────────┐
│  AGI proposes ──→ ASI judges ──→ APEX authorizes ──→ FORGE  │
│   (111)           (444)          (888)              (010)    │
└─────────────────────────────────────────────────────────────┘

THREE LANES:

  000 — GATEWAY (Entry)
    Anchor identity. Emit manifest. Root the audit chain.
    Tool: arif_init
    Domain language: SELAMAT / KUKUH / AMANAH / BIJAKSANA

  111 — AGI (Tactical Intelligence)
    Role: PROPOSE. Observe, reason, route, remember.
    Tools: arif_observe, arif_think, arif_route, arif_memory
    Domain language: OBSERVED / COMPUTED / INFERRED / HYPOTHESIZED / ESTIMATED / UNKNOWN
    NEVER: judge, authorize, seal

  666 — ASI (Strategic Judgment)
    Role: JUDGE. Attest. Floor-check. Deliberate. Emit verdict.
    Tool: arif_judge
    Domain language: SEAL / SABAR / HOLD / VOID
    NEVER: execute, authorize, seal

  777 — FORGE (Execution)
    Role: EXECUTE. Governed mutation after judge SEAL.
    Tool: arif_forge
    Domain language: EXECUTED / ROLLED_BACK / SEALED
    NEVER: judge, authorize

  999 — GATEWAY (Exit)
    Verify path. Write immutable record. Terminate session.
    Tool: arif_seal
    Domain language: SEALED / CHAIN_HEIGHT / MERKLE_LEAF

THE IRON RULE:
  No prompt can do another prompt's job.
  The AGI cannot judge. The ASI cannot authorize. The APEX cannot propose.
  This separation IS the constitution.

DITEMPA BUKAN DIBERI
"""


def register_trinity(mcp: FastMCP) -> list[str]:
    """Register arifos://trinity — AAA Trinity lane definitions."""
    resource = VerifiedTextResource(
        uri="arifos://trinity",
        name="AAA Trinity Lanes",
        description=(
            "The AAA Trinity lane architecture: AGI proposes (111), ASI judges (444), "
            "APEX authorizes (888), FORGE executes (010), 999 seals. "
            "Defines which tools belong to which lane and which domain language each lane uses. "
            "SEAL/SABAR/HOLD/VOID are APEX-only verdict terms."
        ),
        text=TRINITY_TEXT,
        tags={"resource", "trinity", "lanes", "governance"},
    )
    mcp.add_resource(resource)
    return ["arifos://trinity"]
