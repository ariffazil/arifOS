<a id="current-verified-state"></a>

<!-- SOT-MANIFEST
last_verified: 2026-12-30T15:42:29+00:00
live_commit: b4d5a1e74 (Merge PR #1181 [PROVISIONAL · unwitnessed · W³ red] fix(vault): local witness DS)
source_commit: b4d5a1e74
built_commit: b4d5a1e74750
deployment_drift_status: aligned (source = built = deployed (drift: false))
tools_exposed_via_mcp: 9 (verified by live health registry on 2026-12-30T15:42:29+00:00)
truth_rule: live :8088/health + tools/list beat any static count in prose — re-run before you quote this file
generated_by: scripts/update_readme_sot.py re-stamps live_commit, source_commit, built_commit, deployment_drift_status, tools_exposed_via_mcp and last_verified; every other machine value in this README lives in the generated block above
-->

<p align="center">
  <img src="docs/assets/arifos-hero.png" alt="arifOS — agent proposes, arifOS judges, human authority, A-FORGE executes, reality and receipt" width="100%">
</p>

# arifOS

### Intelligence proposes. Authority decides. Reality verifies.

**A permit-to-work system for AI agents.**

An AI agent wants to deploy a change. It has the tools, it understands the task, and
every check is green. Who gave it permission?

arifOS evaluates a proposed action against thirteen constitutional rules before a
connected executor may act. A human keeps the final veto.

[See it run](#see-it-run) · [Connect an agent](#the-governed-agent-lifecycle) · [Inspect the evidence](CURRENT_VERIFIED_STATE.md) · [Source](https://github.com/ariffazil/arifOS)

<details>
<summary><strong>Contents</strong></summary>

- [See it run](#see-it-run) · [In 30 seconds](#in-30-seconds)
- [Why arifOS exists](#why-arifos-exists)
- [What arifOS is](#what-arifos-is) · [Where it runs](#where-it-runs)
- [Who maintains this](#who-maintains-this) · [The human remains sovereign](#the-human-remains-sovereign)
- [One federation, distinct responsibilities](#one-federation-distinct-responsibilities)
- [How the federation works](#how-the-federation-works)
- [The constitution](#the-constitution) · [Constitutional verdicts](#constitutional-verdicts)
- [For AI agents](#for-ai-agents) · [Agent entry points](#agent-entry-points) · [Agent-to-agent interoperability](#agent-to-agent-interoperability) · [The governed agent lifecycle](#the-governed-agent-lifecycle) · [Quick start](#quick-start)
- [Reality before claims](#reality-before-claims) · [What is not yet proven](#what-is-not-yet-proven)
- [Repository guide](#repository-guide) · [Branch policy and contributing](#branch-policy-and-contributing) · [Federation Identity](#-federation-identity)

</details>

**A constitutional governance kernel for human-directed AI agents.**

**Ships** [![PyPI](https://img.shields.io/pypi/v/arifos?style=flat-square)](https://pypi.org/project/arifos/) [![Python](https://img.shields.io/pypi/pyversions/arifos?style=flat-square)](https://pypi.org/project/arifos/) [![Downloads](https://img.shields.io/pypi/dm/arifos?style=flat-square)](https://pypi.org/project/arifos/) [![License](https://img.shields.io/github/license/ariffazil/arifOS?style=flat-square)](LICENSE)

**Listed** [![Glama](https://glama.ai/mcp/servers/ariffazil/arifos/badges/score.svg)](https://glama.ai/mcp/servers/ariffazil/arifos) [![MCP Registry](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fregistry.modelcontextprotocol.io%2Fv0%2Fservers%2Fio.github.ariffazil%252Farifos%2Fversions%2Flatest&query=%24.server.version&label=MCP%20Registry&style=flat-square)](https://registry.modelcontextprotocol.io/v0/servers?search=io.github.ariffazil/arifos) [![ClaudeRules](https://clauderules.net/api/badge/io-github-ariffazil-arifos)](https://clauderules.net/mcp/io-github-ariffazil-arifos) [![Public MCP endpoint](https://img.shields.io/website?url=https%3A%2F%2Fmcp.arif-fazil.com%2Fhealth&label=public%20MCP&style=flat-square)](https://mcp.arif-fazil.com/mcp)

**Checked by machines** [![CI](https://img.shields.io/github/actions/workflow/status/ariffazil/arifOS/01-unified-ci.yml?branch=main&label=CI&style=flat-square)](https://github.com/ariffazil/arifOS/actions/workflows/01-unified-ci.yml) [![MCP conformance](https://img.shields.io/github/actions/workflow/status/ariffazil/arifOS/06-mcp-conformance.yml?branch=main&label=MCP%20conformance&style=flat-square)](https://github.com/ariffazil/arifOS/actions/workflows/06-mcp-conformance.yml) [![Secrets gate](https://img.shields.io/github/actions/workflow/status/ariffazil/arifOS/03-secrets-gate.yml?branch=main&label=secrets%20gate&style=flat-square)](https://github.com/ariffazil/arifOS/actions/workflows/03-secrets-gate.yml) [![Tool surface](https://img.shields.io/github/actions/workflow/status/ariffazil/arifOS/98-tool-surface.yml?branch=main&label=tool%20surface&style=flat-square)](https://github.com/ariffazil/arifOS/actions/workflows/98-tool-surface.yml) [![Vault integrity](https://img.shields.io/github/actions/workflow/status/ariffazil/arifOS/07-vault-integrity.yml?branch=main&label=vault%20integrity&style=flat-square)](https://github.com/ariffazil/arifOS/actions/workflows/07-vault-integrity.yml)

**Honest state** [![Floors](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/floors.json&style=flat-square)](CURRENT_VERIFIED_STATE.md) [![Kernel](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/kernel.json&style=flat-square)](CURRENT_VERIFIED_STATE.md) [![Vault](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/vault.json&style=flat-square)](CURRENT_VERIFIED_STATE.md) [![Actor binding](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/actor-binding.json&style=flat-square)](#what-is-not-yet-proven)

<sub>Each badge is read live from a registry, a CI run or a generated state file. Red and grey badges stay visible on purpose: they show what is failing or not yet measured.</sub>

[Project site](https://arifos.arif-fazil.com) · [Federation contract](FEDERATION_CONTRACT.md) · [Agent instructions](AGENTS.md) · [Verified state](CURRENT_VERIFIED_STATE.md) · [Contributing](CONTRIBUTING.md)

## Start here

| Connect in 60 seconds | Read next |
|---|---|
| **Try it.** Point any MCP client at `https://mcp.arif-fazil.com/mcp`. Connecting is not authorization; a governed session begins at `arif_init`. Config: `{"mcpServers":{"arifos":{"url":"https://mcp.arif-fazil.com/mcp"}}}` | **[See it run](#see-it-run)** — one `curl`, no install |
| **Agent?** Read [AGENTS.md](AGENTS.md), then [FEDERATION_CONTRACT.md](FEDERATION_CONTRACT.md), then [What is not yet proven](#what-is-not-yet-proven). | **[What arifOS is](#what-arifos-is)** · **[The constitution](#the-constitution)** — thirteen floors |
| **Human?** The one question this answers: *may this action proceed?* Verdicts: SEAL · SABAR · HOLD · VOID. | **[Constitutional verdicts](#constitutional-verdicts)** · **[Where it runs](#where-it-runs)** |
| **Skeptic?** Start at [What is not yet proven](#what-is-not-yet-proven) and [CURRENT_VERIFIED_STATE.md](CURRENT_VERIFIED_STATE.md). Unmeasured is not pass. | **[Repository guide](#repository-guide)** · **[Federation Identity](#-federation-identity)** |

## See it run

One command, no install, no login:

```bash
curl -fsS https://mcp.arif-fazil.com/health
```

On **2027-01-01** that endpoint returned these values *together*:

| Constitutional checks | Service | Execution readiness |
|---|---|---|
| `partial` — 12 of 13 floors pass, F6 unmeasured | `green` | `held` |

A component can be healthy inside a system that is still not ready to act — and a
governed system can withhold authority even when every check reads green. That gap
between *measured* and *permitted* is the whole point: passing a check and holding
the right to act are not the same thing.

This shows the distinction is real and live. It does not yet prove that a *specific*
action was blocked — that needs a decision receipt and an independent executor
witness, which is not yet published (see [What is not yet proven](#what-is-not-yet-proven)).

## In 30 seconds

| | |
|---|---|
| **The problem** | An AI agent that can do something is not thereby allowed to do it. |
| **What arifOS does** | Checks a proposed action against thirteen rules and answers `SEAL`, `SABAR`, `HOLD` or `VOID` before anything runs. |
| **Who decides** | A human. No agent can override the final veto (F13). |
| **Try it** | Point any MCP client at `https://mcp.arif-fazil.com/mcp`. Connecting does not authorize anything. |
| **What is not proven yet** | Independent verification, signed actors and some receipts. Read [the gaps](#what-is-not-yet-proven) before relying on it. |

## Why arifOS exists

AI can increasingly reason, write software, operate computers, coordinate other agents and act in the physical and digital world. Knowing how to do something does not establish the right to do it.

arifOS separates intelligence from authority, proposals from execution, and claims from reality. It gives AI agents a constitutional framework in which they can collaborate and act inside defined boundaries, while humans keep final authority over consequential decisions.

The goal is not unrestricted autonomy. It is useful, accountable autonomy.

**Capability is not authority. Intelligence is not sovereignty.**

## What arifOS is

arifOS is a constitution with a codebase attached. It is the judging kernel of the arifOS Federation: before a consequential action runs, it evaluates the proposal against thirteen constitutional floors and returns one of four verdicts: authorized, paused, partially allowed or blocked. A floor is a rule that must hold. A strong result in one area cannot compensate for a violated mandatory constraint in another. Every governed action leaves a record in the append-only ledger, VAULT999.

Its design separates five responsibilities:

- Understanding what the human wants.
- Gathering evidence and developing proposals.
- Deciding whether an action is authorized.
- Executing the authorized action.
- Verifying what actually happened.

No agent may authorize its own consequential action.

arifOS runs as a Model Context Protocol (MCP) server, so any agent that speaks MCP can call it, whatever model or framework it runs on. The public endpoint answers `tools/list` with 9 tools: arif_init, arif_observe, arif_think, arif_route, arif_memory, arif_judge, arif_forge, arif_seal and the reporting lane arif_report (checked 2026-12-13). Eight of them are the canonical governance verbs. The live list, not this sentence, is the source of truth.

### Where it runs

| Surface | What it is | Last checked |
|---|---|---|
| `:8088` | Kernel interface on its own host: `/health`, `/tools`, `/mcp`, `/status` | 2026-12-13: `/health` answered; status `degraded`, 12 of 13 floors measured, 1 unmeasured |
| `:8100` | VAULT999 internal viewer (declared in `AGENTS.md`) | 2026-12-13: no listener on this host |
| `https://mcp.arif-fazil.com/mcp` | Public MCP endpoint | 2026-12-13: `initialize` and `tools/list` answered |
| `https://mcp.arif-fazil.com/tools.json` | Tool inventory as JSON | 2026-12-13: answered |
| `https://mcp.arif-fazil.com/llms.txt` and `llms-full.txt` | Summaries written for language models | 2026-12-13: answered |
| `https://mcp.arif-fazil.com/.well-known/mcp/server.json` | MCP registry manifest | 2026-12-13: answered |
| `https://mcp.arif-fazil.com/tools` | Tool inventory page | 2026-12-13: sign-in required |
| `https://arifos.arif-fazil.com` | Project site | 2026-12-13: answered |
| **Tools (live default wire)** | 9 | Verified by live `tools/list` on 2026-12-13 |

Port and tool counts of other components live in federation configuration and in each component's own repository, not here. A live endpoint beats any number in this file, including this table.

## Who maintains this

**Muhammad Arif bin Fazil (ARIF)** is the human author, architect and maintainer. He designed and directed the system. AI agents contributed as transcribers and builders under his instruction; they are not credited as creators.

### The human remains sovereign

The federation exists to serve human purposes, not to replace human authority. The final human veto is protected by the thirteenth and strongest constitutional floor, F13. No model, agent, algorithm or federation component may override it.

## One federation, distinct responsibilities

The federation is a collaboration of specialized components. Each has one purpose and a boundary it must not cross.

| Component | The question it answers | Its boundary |
|---|---|---|
| Human sovereign (ARIF) | What matters, and what may ultimately happen? | Decides. The veto is final. |
| [arifOS](https://github.com/ariffazil/arifOS) | May this action proceed? | Judges. Never carries out engineering changes itself. |
| [AAA](https://aaa.arif-fazil.com) | What deserves attention, and who should handle it? | Displays, routes and queues. Never judges, never executes. |
| [A-FORGE](https://github.com/ariffazil/A-FORGE) | How is an authorized action carried out? | Executes only under a SEAL verdict. Never authorizes itself. |
| [GEOX](https://github.com/ariffazil/GEOX) | What does physical reality tell us? | Computes evidence about the Earth. Never authorizes drilling or capital. |
| [WEALTH](https://wealth.arif-fazil.com) | What are the economic consequences and capital risks? | Computes. Never moves capital or authorizes trades. |
| [WELL](https://github.com/ariffazil/WELL) | How are the people and the machines holding up? | Reflects vitality. Never diagnoses or judges fitness. |
| [HERMES](https://hermes.arif-fazil.com) | Does meaning survive the crossing between the world and the federation? | Relays and translates signals at the boundary. Owns no constitutional plane. |
| [FRAME](https://github.com/ariffazil/FRAME) | What can actually be witnessed and verified? | Observes. Its output is evidence, never a verdict. |
| [CHRON](https://chron.arif-fazil.com) | What did we expect, what happened, and what should change? | Tracks consequences through time and scores predictions against outcomes. |
| FED | Which AI capability fits this task? | Advises on inference routing. Grants no authority. |
| [arifFlow](https://github.com/ariffazil/arifFLOW) | Did the work leave an honest trace? | Metabolizes receipts. Never adjudicates. |
| VAULT999 | What governed record must be preserved? | Append-only ledger inside arifOS, written only through `arif_seal`. |

These are not competing authorities. GEOX, WEALTH and WELL supply domain intelligence. HERMES carries meaning at the boundary. FRAME supplies observational evidence. CHRON follows consequences. FED advises on inference. AAA coordinates attention. arifOS judges. A-FORGE executes. The human decides.

[FEDERATION_CONTRACT.md](FEDERATION_CONTRACT.md) is the ratified source for these boundaries. Whether a component is running, and what it can do right now, is a separate question that each component's own repository and live endpoint must answer. A name above links to the component's public page; source is public for some components and private for others.

## How the federation works

1. A human expresses an intention.
2. Agents clarify it, gather evidence and consult the domain intelligence that applies. They form a proposal that states its uncertainty, its possible consequences and the permissions it needs.
3. arifOS evaluates the proposal against the constitution.
4. An authorized proposal may be handed to A-FORGE, which executes inside the approved scope.
5. Execution produces evidence. FRAME witnesses what is observable. CHRON compares expectation with reality. arifFlow processes the operational receipts. VAULT999 keeps the governed record.
6. What was learned informs the next decision.

```mermaid
flowchart TD
    H[Human purpose and authority] --> HE[HERMES · meaning across the boundary]
    HE --> A[AAA · attention and coordination]
    A --> P[Agents · evidence and proposal]
    P --> J[arifOS · constitutional judgment]
    J -->|SEAL| X[A-FORGE · scoped execution]
    J -->|HOLD, SABAR or VOID| R[Review, restrict or stop]
    X --> W[Observable reality]
    X --> S[arif_seal · permanent record in VAULT999]
    W --> F[FRAME · witness]
    W --> C[CHRON · consequence over time]
    X --> M[arifFlow · operational receipts]
    F --> L[Verified evidence]
    C --> L
    M --> L
    L --> A
    R --> A
```

This diagram is a responsibility model, not a measured network topology. The loop closes only when the outcome has been checked against reality.

The execution half of this loop, with each link, how to check it and its observed status, is in the A-FORGE README: [The loop with arifOS](https://github.com/ariffazil/A-FORGE#the-loop-with-arifos). On 2026-12-13 two links had code behind them, two were not proven and one was unknown from the repository.

## The constitution

Every governed action is evaluated against thirteen constitutional floors. The verdicts are ordered and non-compensatory: a stronger verdict always dominates a weaker one.

| Floor | Name | In plain words |
|---|---|---|
| F1 | AMANAH | Keep commitments and prefer what can be undone. Irreversible steps stop for human approval. |
| F2 | TRUTH | A claim must rest on evidence strong enough to carry it. |
| F3 | TRI-WITNESS | Important conclusions should hold up under three witnesses: human, AI and measurement of the world. |
| F4 | CLARITY | Every output should leave things clearer than it found them. |
| F5 | PEACE² | Power must not be used destructively. |
| F6 | EMPATHY | Protect the weakest stakeholder. |
| F7 | HUMILITY | No false certainty. Confidence stays capped. |
| F8 | GENIUS | Complex actions must clear a reasoning-quality bar. |
| F9 | ANTIHANTU | No deception, no manipulation, no claims of consciousness. |
| F10 | ONTOLOGY | An AI is an AI. No soul and no feelings are attributed to it. |
| F11 | AUDITABILITY | Every decision is logged and open to inspection. |
| F12 | RESILIENCE | Withstand injection and manipulation. |
| F13 | SOVEREIGN | The human veto is final. |

The principles are written in the [Kernel Canon](GENESIS/000_KERNEL_CANON.md), a historical record that uses earlier tool names (see the [historical notice](HISTORICAL_NOTICE.md)). The current names and rules are in the machine contract, [AGENTS.md](AGENTS.md) §7, and in the code. The constitution is not rewritten by an agent to make a proposed action easier to authorize.

## Constitutional verdicts

| Verdict | Meaning |
|---|---|
| `SEAL` | The action is authorized inside its approved scope. |
| `SABAR` | Only the explicitly permitted partial or restricted work may proceed. |
| `HOLD` | Pause until the evidence, the conditions or the authority improve. |
| `VOID` | The action is blocked. |

`888_HOLD` is not a fifth verdict. It is the HOLD that specifically waits for a human decision.

Only a `SEAL` verdict from `arif_judge` permits governed execution. A successful API response is not proof that an action was authorized, and an authorization is not proof that the action completed.

## For AI agents

An agent joining the federation should understand its role before it acts. Read, in this order:

1. [AGENTS.md](AGENTS.md): repository and machine instructions, including which actions are prohibited and which are safe to take alone.
2. [FEDERATION_CONTRACT.md](FEDERATION_CONTRACT.md): ownership and authority boundaries.
3. [CURRENT_VERIFIED_STATE.md](CURRENT_VERIFIED_STATE.md) and [CLAIM_REGISTRY.yaml](CLAIM_REGISTRY.yaml): what is measured and what is not yet proven.
4. The federation discovery card: `https://aaa.arif-fazil.com/.well-known/agent.json`.
5. The kernel endpoint: `https://mcp.arif-fazil.com/mcp`.

Rules that hold everywhere in the federation:

- Do not infer authorization from documentation, tool availability, agent registration or a successful connection.
- Use live discovery to establish capability, and bind a governed session with `arif_init` before requesting an action.
- Keep observed facts, derived results, interpretations, specifications and unknowns apart.
- Do not turn read-only observation into execution or permanent records.
- Report evidence, not certainty.

### Agent entry points

Each component keeps its own endpoint. Every row was checked on 2026-12-13. Connectivity proves reachability, nothing more.

| Component | Entry point | Result |
|---|---|---|
| arifOS | `https://mcp.arif-fazil.com/mcp` | `tools/list` answered |
| GEOX | `https://geox.arif-fazil.com/mcp` | answered |
| WEALTH | `https://wealth.arif-fazil.com/mcp` | answered |
| WELL | `https://well.arif-fazil.com/mcp` | answered |
| HERMES | `https://hermes.arif-fazil.com/mcp` | answered |
| FRAME | `https://frame.arif-fazil.com/mcp` | answered |
| CHRON | `https://chron.arif-fazil.com/mcp` | answered |
| AAA (A2A discovery) | `https://aaa.arif-fazil.com/.well-known/agent.json` | answered |
| arifFlow | `https://arifflow.arif-fazil.com` | status endpoint answered |
| A-FORGE | internal only; reach governed execution through the kernel endpoint above | external calls are refused by design |
| FED | internal only | no public endpoint |

### Agent-to-agent interoperability

The federation uses two protocols for two different jobs.

**Agent-to-Agent protocol (A2A).** It lets agents find each other, delegate tasks, exchange status and hand over work products. AAA owns the federation's single discovery document, `https://aaa.arif-fazil.com/.well-known/agent.json`. Other components do not publish competing copies, and on arifOS hosts the paths `/.well-known/agent.json` and `/.well-known/agent-card.json` are reserved for AAA.

**Model Context Protocol (MCP).** It lets a compatible agent discover and invoke tools, read resources and use prompts. arifOS exposes its governance verbs through MCP, and each component maintains its own tool interface.

Neither protocol grants constitutional authorization. A2A discovers and coordinates. MCP connects capabilities. arifOS governs consequential actions. Real interoperability is established by conformance tests and successful end-to-end exchanges, not by this page.

### The governed agent lifecycle

| Stage | Verb | What it does |
|---|---|---|
| 000 | `arif_init` | Establish a session and state its intent. |
| 111 | `arif_observe` | Gather evidence. |
| 333 | `arif_think` | Reason and shape a proposal. |
| 444 | `arif_route` | Find the component responsible. |
| 555 | `arif_memory` | Retrieve or govern knowledge. Writes are mutations. |
| 666 | `arif_judge` | Return a constitutional verdict. |
| 777 | `arif_forge` | Request governed execution. |
| 999 | `arif_seal` | Append a permanent record to VAULT999. |

`arif_report` carries reports between agents and has no stage number. The stage numbers are the machine contract's, taken from the code (`arifosmcp/constitutional_map.py`, surfaced in `tools_sot.yaml`). If this page and the code disagree, the code wins.

Not every task needs every stage.

### Quick start

Install the published package and check a running kernel:

```bash
pip install arifos
curl -s http://127.0.0.1:8088/health
```

The remote MCP endpoint is `https://mcp.arif-fazil.com/mcp`. A typical client configuration:

```json
{
  "mcpServers": {
    "arifos": { "url": "https://mcp.arif-fazil.com/mcp" }
  }
}
```

Client configuration varies by MCP implementation; the machine contract in [AGENTS.md](AGENTS.md) §7 has snippets. Installing, connecting and listing tools do not authorize any change to system state.

For local development:

```bash
git clone https://github.com/ariffazil/arifOS.git
cd arifOS

# development install: default light tier (120 packages, no torch)
uv sync --frozen

uv run python3 -m pytest tests/test_phase0_standalone.py tests/test_mcp_inspector.py \
    tests/test_surface_lock.py tests/test_unified_memory.py tests/test_registry.py \
    tests/test_psi_shadow.py -q

# full test-suite, only when a test needs it: heavy tier
# (about 400 packages including torch, about 7 GB on disk; exactly what CI runs)
uv sync --frozen --all-extras
```

Agents: start with plain `uv sync --frozen` and add `--all-extras` only when a test fails for lack of it. A worktree bootstrapped with `--all-extras` is the largest single cause of disk exhaustion on shared build machines. CI creates a model-registry stub before running the tests (`.github/workflows/01-unified-ci.yml`). Package counts measured with `uv sync --frozen --dry-run` on this tree, 2026-12-12.

## Reality before claims

arifOS separates intended architecture from demonstrated behavior. A documented capability may not be operational. An operational capability may not be authorized. An authorized action may still fail. A successful execution may not produce the intended real-world outcome.

So the federation keeps apart:

- Source code and deployed runtime.
- Self-measurement and independent observation.
- Execution status and constitutional verdict.
- Operational telemetry and permanent audit records.
- Predicted outcomes and verified outcomes.

Unmeasured is not pass. Unknown is not false. A claim grows stronger through evidence, not repetition.

## What is not yet proven

<details>
<summary><strong>Show the measured gaps</strong> — unmeasured is not pass</summary>

Independent reconstruction: no external verifier bound. Actor binding: observed calls unsigned.
Receipt fidelity: HOLD persisted as ok:true on the invocation-telemetry surface. Sink agreement:
one event omitted from organ counters. Unmeasured is not pass. Sources:
[`CURRENT_VERIFIED_STATE.md`](CURRENT_VERIFIED_STATE.md) · [`CLAIM_REGISTRY.yaml`](CLAIM_REGISTRY.yaml).

The existence of governance mechanisms does not show that every execution path is enforced correctly. Live observations carry a date and a scope. An older independent audit is not replaced by a newer self-reported health reading: the generated block at the end of this page keeps both.

</details>

## Repository guide

| Location | Purpose |
|---|---|
| `GENESIS/` | Protected constitutional canon |
| `arifosmcp/` | The MCP runtime: server, tools and contracts |
| `arifos/`, `arifos_av/`, `core/`, `adapters/`, `governance/`, `contracts/`, `schemas/`, `registry/`, `federation/` | Code packages, interface and data contracts, registries, federation configuration |
| `tests/`, `conformance/`, `specs/`, `eval/`, `proof/` | Tests, protocol conformance suites, specifications, evaluation material, proofs |
| `docs/` | Documentation (`docs/history/` archives, `docs/operations/` runbooks) |
| `static/` | Served web surfaces |
| `scripts/`, `commands/`, `tools/` | Generators and operational tooling |
| `deploy/`, `ops/`, `config/` | Deployment and operations configuration |
| `server.json`, `tools_sot.yaml`, `kernel-sot.yaml`, `llms.txt` | Machine-readable manifests and summaries |
| `AGENTS.md`, `AGENT_START.md`, `AGENT_BOOTSTRAP.md`, `CURRENT_VERIFIED_STATE.md`, `CLAIM_REGISTRY.yaml` | Agent instructions and measured state |
| `memory/`, `vault/`, `.well-known/`, `.arifos/`, `.megamemory/` | Runtime and governance state |
| `_retired/` | Retired material, kept and never deleted (`_retired/README.md`) |
| Everything else (`app/`, `boundary/`, `calibration/`, `cards/`, `doctrine/`, `formal/`, `okf/`, `proposals/`, `theory/`, `VISION_ORGAN/` and similar) | Working areas: read the files inside |

## Branch policy and contributing

- `main` is the canon line. Changes land by pull request; [CONTRIBUTING.md](CONTRIBUTING.md) lists the requirements.
- `archive/*` branches are preserved history, including `archive/main-2026-12`, the main line as it stood before 2026-12-09. They are never deleted and never force-pushed.
- Tag `pre-zen-20261210` marks the tree as it stood before the 2026-12-10 housekeeping run.
- Protected constitutional material is not changed through ordinary implementation work, and changes to the constitutional floors need explicit sovereign approval.
- No agent should conceal a failed test, an unresolved dependency or an uncertain outcome.

License: AGPL-3.0, see [LICENSE](LICENSE). Citation: [CITATION.cff](CITATION.cff). Security contact: [SECURITY.md](SECURITY.md).

<!-- FEDERATION-STANDARD v2026-12-13 START :: 333-AGI audit :: source: organs.yaml + git + live probes -->
## 🔗 Federation Identity
| Field | Value |
|---|---|
| Organ | `arifos` · CORE · governance_kernel |
| Ports | 8088 (/mcp) |
| Unit | arifos.service |
| Authority ceiling | JUDGE_ONLY |
| Public MCP | https://mcp.arif-fazil.com/mcp (canonical; live alias: https://arifos.arif-fazil.com/mcp) |
| Federation overview | The "One federation, distinct responsibilities" section of this README: the public front door to every component |
| Agent discovery (A2A) | https://aaa.arif-fazil.com/.well-known/agent.json — AAA owns the federation's single discovery card |
| Flow graph | [FEDERATION_CONTRACT.md](./FEDERATION_CONTRACT.md) §4 authority chain · §2 organ map (ratified, public). The AAA mirror `github.com/ariffazil/AAA/FEDERATION.md` is not publicly readable (observed 2026-11-18; repository private, re-checked 2026-12-13) |
<!-- FEDERATION-STANDARD v2026-12-13 END -->

---

**DITEMPA BUKAN DIBERI**: forged, not given.

Intelligence serves humanity. Authority precedes execution. Reality remains the final test.

> **Vocabulary note (added 2026-12-29, FI-017 live probe):** `/health` reports
> `authority_ceiling: SOVEREIGN` in the kernel-band vocabulary - deliberate
> since commit 41aee668a (2026-07-17); the same payload shows session authority
> OBSERVE_ONLY, execution_readiness held, final_authority ARIF, F13 pass. The
> FEDERATION-STANDARD block above reports `JUDGE_ONLY` in the federation-role
> vocabulary (organs.yaml: arifOS judges, A-FORGE executes, the human veto is
> final; aligned 2026-08-19, commit 560ddd929). Two vocabularies for one field,
> not a permission change: observed runtime behavior matches JUDGE_ONLY. Which
> vocabulary the field should carry is a sovereign decision, not a docs edit.

<!-- GENERATED:CURRENT-STATE:BEGIN · source: scripts/generate_current_state.py · never hand-edit -->
> ### ⚠️ Current verified state — generated, never hand-edited
>
> **Runtime self-measurement** (`http://127.0.0.1:8088/health @2026-12-31T01:36:43Z`): kernel **degraded** · floors **12/13 measured pass** · vault999 stale · release `arifos-b4d5a1e74750` · drift `DRIFT` · 9 tools exposed. Per-floor provenance: `.well-known/current-state.json`.
>
> **Independent audit** (2026-10-11, live re-probe by FI-008 + claim-level hand audit; receipts: `AAA/forge_work/grant-arifos-reality-reforge-2026-10-11/`): floors **2 pass · fail F2, F11, F12, F13 · 7 unmeasured = 13 distinct** (raw key-count 10 includes L11/L12/L13, L-prefix aliases of the failing F11/F12/F13) · actor binding not verified (observed calls unsigned) · receipt fidelity broken on invocation-telemetry surface (HOLD persisted as ok:true) · independent reconstruction: no external verifier bound.
>
> **These are two different witness objects.** Self-measurement ≠ independent audit;
> unmeasured is not pass. If this block conflicts with the live endpoint, the endpoint
> wins — re-run `python scripts/generate_current_state.py`.
>
> **Badges:** [actor-binding](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/actor-binding.json) · [floors](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/floors.json) · [kernel](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/kernel.json) · [vault](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ariffazil/arifOS/main/.well-known/badges/vault.json)
>
> Machine state: [`.well-known/current-state.json`](./.well-known/current-state.json) ·
> Badge feed: [`.well-known/badges/`](./.well-known/badges/) ·
> Known gaps: [What Is Not Yet Proven](#what-is-not-yet-proven)
<!-- GENERATED:CURRENT-STATE:END -->
