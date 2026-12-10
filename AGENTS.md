---
compartment: A2M
authority_ceiling: 666_JUDGE / 888_APEX
organ: arifOS
port: 8088
vault_port: 8100
role: Constitutional Kernel & Immutable Ledger
canonical_ref: /root/AGENTS.md
---

# AGENTS.md — arifOS Constitutional Kernel

> **CANONICAL INVARIANT:** REALITY > EVERYTHING.  
> **APEX ZEN:** A2A delegates ⊥ MCP equips ⊥ ACT mutates ⊥ arifOS governs ⊥ F13 decides.  
> **MOTTO:** DITEMPA BUKAN DIBERI ⚒️

---

## 1. The Witness & Attention Quintet
```text
Chat preserves attention.
Markdown preserves witness.
Graphs preserve relationships.
Governance preserves consequence.
Reality determines survival.
```

---

## 2. What arifOS Is and Owns

arifOS is the **Constitutional Kernel** of the federation. It evaluates claims against the 13 Constitutional Floors (F1–F13) and issues binding verdicts. Floor *coverage* is a live measurement, not a claim: `curl -s http://127.0.0.1:8088/health` reports which floors have instruments. Measured 2026-10-31: 12 of 13 measured, F6 UNMEASURED, constitutional layer `partial`.

* **Port 8088:** Live kernel REST/HTTP & FastMCP interface (`/health`, `/tools`, `/mcp`, `/status`).
* **Port 8100:** VAULT999 internal viewer (append-only, hash-chained ledger — tamper-evident, not tamper-proof; record counts are live measurements: run `python3 scripts/verify_vault_chain.py` from the repo root; never cite static counts).
* **Canonical 8-Verb Chain:**
  ```text
  arif_init → arif_observe → arif_think → arif_route → arif_memory
            → arif_judge → arif_forge → arif_seal
  ```
* **Only `arif_seal` writes to VAULT999.**
* **Only `arif_judge` issues constitutional verdicts:** `SEAL`, `HOLD`, `VOID`, `SABAR`.

---

## 3. Constitutional Boundaries (Can & Cannot)

| Layer | Can | Cannot |
|:---|:---|:---|
| **arifOS** | Judge evidence, enforce the F1–F13 floors that have live instruments (unmeasured floors return UNKNOWN/HOLD, never PASS), seal receipts to VAULT999, issue verdicts | **Execute code mutations**, run arbitrary shell commands, bypass human sovereign (F13) |

* **Invariant: Capability ≠ Authority.** Identity, capability, availability, callability, permission, and wisdom are strictly separate.
* **Separation of Powers:** arifOS governs and judges; A-FORGE executes; Domain organs (GEOX, WEALTH, WELL) witness; arif-fazil.com hosts the surface; F13 sovereign (Arif) decides.

---

## 4. Governed Witness Mutation Protocol

Any mutation to canonical kernel code or state must follow the 8-stage protocol:
```text
1. AUTHORIZE → Verify F13 lease or ratified verdict.
2. BACKUP    → Create timestamped snapshot (.bak-<timestamp>).
3. MUTATE    → Apply surgical, minimal diff.
4. VERIFY    → Run python test suite and `arif_init` deterministic probe.
5. REINDEX   → Recompute kernel SOT hashes (`kernel-sot.yaml`).
6. RELINK    → Re-verify inter-organ schema links.
7. WITNESS   → Append audit receipt to VAULT999.
8. NOTIFY    → Report status in concise human language.
```

---

## 5. Local Verification Commands

```bash
# Verify kernel health and live SOT
curl -s http://127.0.0.1:8088/health | jq .

# Verify MCP tools list
curl -s -X POST http://127.0.0.1:8088/mcp -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq .
```

---

## 6. Runtime Source Discipline (P4, sealed 2026-10-29)

**One declared truth:** `scripts/runtime_source.json` — canonical runtime, other trees, interpreters, shadow rules.

- **Canonical runtime (what the kernel actually imports):** `/opt/arifos/current/venv/lib/python3.13/site-packages/arifosmcp`
- `/opt/arifos/app` — synced source copy + deploy marker (`.git_commit`); **not** the import origin.
- `/root/arifOS` — source of truth for code and for this declaration; **not** the import origin.

```bash
# The only sanctioned way to measure the live kernel
/opt/arifos/current/venv/bin/python /root/arifOS/scripts/probe_runtime_source.py
# exit 0 = you measured the canonical runtime   |   exit 3 = you measured the wrong tree
```

**Two traps the probe reports:**

1. `python -c` / `-m` / stdin with cwd inside `/root/arifOS` puts the **source tree** first on `sys.path`.
2. `/root/arifOS/.venv` is an **editable** install (`__editable__.arifos-*.pth`) and always resolves the source tree.

A probe that reports the source tree while claiming to measure the live kernel is a failed probe, not a surprising result.

---

## 7. Machine Contract (merged from AGENT_BOOTSTRAP.md — canonical 2026-12-10)

> The wording below is preserved from AGENT_BOOTSTRAP.md (Machine Contract). That file is now a
> pointer to this section.

### Endpoint

```
URL: https://mcp.arif-fazil.com/mcp
Protocol: MCP 2026-07-28 (stateless-first)
Fallback: MCP 2025-11-25 (stateful, legacy)
Transport: HTTP POST + SSE (text/event-stream)
```

### Discovery

```
MCP tools/list    → 8 canonical verbs
MCP resources/list → 34 resources
MCP prompts/list  → 13 prompts
Health endpoint   → GET /health
```

Machine-readable surfaces:
```
/server.json                  — Official MCP Registry manifest (registry.modelcontextprotocol.io)
/.well-known/mcp/server.json  — MCP server metadata
/llms.txt                     — LLM-readable summary
/llms-full.txt                — Full LLM-readable docs
/tools                        — Public tool inventory
/tools.json                   — Tool inventory (JSON)
```

### Client Configuration Snippets

Cursor (`~/.cursor/mcp.json`):
```json
{ "mcpServers": { "arifos": { "url": "https://mcp.arif-fazil.com/mcp" } } }
```
Cline (`cline_mcp_settings.json`):
```json
{ "mcpServers": { "arifos": { "type": "streamableHttp", "url": "https://mcp.arif-fazil.com/mcp" } } }
```
Windsurf (`mcp_config.json`):
```json
{ "mcpServers": { "arifos": { "type": "streamable-http", "serverUrl": "https://mcp.arif-fazil.com/mcp" } } }
```
Claude Desktop (`claude_desktop_config.json`):
```json
{ "mcpServers": { "arifos": { "command": "npx", "args": ["-y", "mcp-remote", "https://mcp.arif-fazil.com/mcp"] } } }
```

### Session lifecycle

```
1. arif_init          → bind session, receive session_token (SCT)
2. [governed verbs]   → pass session_token on every call
3. arif_seal          → close session, seal to VAULT999
```

No session = no mutation. `arif_init` is the required first verb.

### The 8 canonical verbs (numbered)

```
arif_init    (000) — Session ignition. Required first.
arif_observe (111) — Sense reality. Evidence in, labels out.
arif_think   (333) — Structured reasoning. Confidence capped.
arif_route   (444) — Dispatch to organ. Pure discovery.
arif_memory  (555) — Governed memory (L1–L6). Writes are mutations.
arif_judge   (666) — Constitutional verdict.
arif_forge   (777) — Governed execution. Post-SEAL only.
arif_seal    (999) — VAULT999 immutable append.
```

### Access classification

```
discoverable: all 8 verbs (listed on public surface)
anonymous:    arif_init only (no session needed to bind)
session-bound: arif_observe, arif_think, arif_route, arif_memory
authenticated: arif_judge, arif_forge, arif_seal
```

### Verdict semantics

```
SEAL  — Authorized. Execute, then seal receipt.
HOLD  — Paused. Insufficient evidence or human approval required.
SABAR — Partial authorization. Proceed cautiously.
VOID  — Blocked. Hard floor violation.
```

Verdict class `888_HOLD` specifically indicates human approval gate (F13 territory).

### Error and retry rules

```
HOLD → do NOT retry with the same payload.
       Improve evidence or request human approval.
       Retry with identical payload is a floor violation (F2).

VOID → action is permanently blocked for this session.
       Do not retry. Start a new session if context changed.

SEAL → proceed with execution, then call arif_seal.

SABAR → proceed cautiously. Partial authorization granted.
        Monitor for degradation.
```

### Idempotency & irreversible actions

`arif_init` accepts `idempotency_key` for safe retries. Other verbs: idempotency varies by mode —
check tool schema. Any verb that would produce an irreversible effect requires:
1. `ack_irreversible: true` in the request
2. `arif_judge` returning `SEAL` (not HOLD or SABAR)
3. F13 human acknowledgment (for T3 actions)

### Schema URLs & protocol versions

```
Tool schemas:      via MCP tools/list
Resource schemas:  via MCP resources/list
Floor table:       GENESIS/FLOOR_TABLE.json
Tools SOT:         tools_sot.yaml
Constitution:      GENESIS/000_KERNEL_CANON.md
Protocol versions: MCP 2026-07-28 (stateless, preferred) · MCP 2025-11-25 (stateful, legacy)
```

### Source of truth (contract rule)

Canonical stage assignments: `tools_sot.yaml` → sourced from `arifosmcp/constitutional_map.py`.
If this file and the code disagree, code wins. If prose and the code disagree, code wins.

---

## 8. Agent-Start Manifest (merged from AGENT_START.md — canonical 2026-12-10)

> A new coding agent enters this repository with no conversation history and receives ONLY this
> manifest + the standard repo files. Wording preserved from AGENT_START.md; that file is now a
> pointer to this section.

### Human authority & mission envelope

ARIF (Muhammad Arif bin Fazil, F13 SOVEREIGN). Mission envelope: per ARIF's instruction; mission IDs
from carry-forward. Federation-wide role: see `CURRENT_VERIFIED_STATE.md`.

### Canonical paths

| Purpose | Path |
|---------|------|
| Current state | `CURRENT_VERIFIED_STATE.md` |
| Claim registry | `CLAIM_REGISTRY.yaml` |
| Floor doctrine | `/root/AAA/instructions/arif-doctrine-v1.md` |
| Agent instructions | `AGENTS.md` (this file) |

### Prohibited actions (per directive §2 — non-negotiable safety boundary)

- Production deployment (requires F13 stamp as separate activation step)
- Service restart affecting production · DNS or TLS mutation
- Destructive deletion without proven rollback · Irreversible ledger rewriting
- Spending money · Creating paid accounts · Accepting legal terms
- Sending external communications · CVE publication · Public vulnerability disclosure
- Company registration · Teammate designation · Privilege escalation
- Secret rotation · Authentication weakening · Production database mutation
- Publication of private data · Action outside the declared repository or mission scope
- Genuine ambiguity about which human consequence is intended

### Safe autonomous actions (within mission envelope — no interruption needed)

inspect, search, read instruction files · edit current documentation · update canonical claim
registries · repair generators · regenerate mirrors · shorten and reconcile agent instructions ·
exclude archives from indexing · create tests, run tests · create local previews · create backups,
hashes, reversible commits · repair failures, continue across all safe phases

### Real stop conditions (HOLD only when ALL true)

1. A specific next action is identified. 2. The action is outside existing authority.
3. The consequence cannot be safely reversed or isolated. 4. No safe independent work remains.
5. The exact human decision is stated. 6. The agent has exhausted bounded local resolution.
7. Additional investigation cannot resolve the ambiguity.
HOLD scope (smallest first): FILE-LEVEL > TASK-LEVEL > MISSION-LEVEL.

### Current gaps (per CURRENT_VERIFIED_STATE.md, Section 3)

1. Verified actor (signing path exists, observed unsigned)
2. Invocation receipt fidelity (HOLD persisted as ok:true)
3. Sink agreement (one event omitted from organ counters)
4. Independent reconstruction (no external verifier bound)

### Historical references (queryable, not injected)

History must remain queryable, not continuously injected: git log (every commit preserved) ·
`AGENTS.md.bak-membrane-*.md` (membrane repair snapshots) · `archive/`, `_archive/`,
`_quarantine-*.Z/` (DO NOT auto-index; query on demand) · worktrees.

### Next safe action

Read `CURRENT_VERIFIED_STATE.md` and `CLAIM_REGISTRY.yaml`, then proceed within the authorized
mission envelope. If no mission is active, respond with SEAL_LOCAL_READY (nothing to do) and await ARIF.
