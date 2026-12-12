<a id="current-verified-state"></a>

<!-- SOT-MANIFEST
last_verified: 2026-12-12T03:30:38+00:00
live_commit: e83027d4b (fix(route): mode=status answers organ state with no intent)
source_commit: e83027d4b
built_commit: 8c1a74946443
deployment_drift_status: repo_live_divergence (kernel self-report drift=true (built=8c1a749) — this says nothing about the repo tree above, which is e83027d (deploy pending))
tools_exposed_via_mcp: 9 (verified by live POST /mcp tools/list on 2026-12-12)
truth_rule: live :8088/health + tools/list beat any static count in prose — re-run before you quote this file
generated_by: scripts/update_readme_sot.py re-stamps live_commit, source_commit, built_commit, deployment_drift_status, tools_exposed_via_mcp and last_verified; every other machine value in this README lives in the generated block above
-->

<p align="center">
  <img src="docs/assets/arifos-hero.png" alt="arifOS — agent proposes, arifOS judges, human authority, A-FORGE executes, reality and receipt" width="100%">
</p>

# arifOS

### Authority before execution.

## 1. What arifOS is

arifOS is a constitution with a codebase attached. It is the judging kernel of the arifOS
federation: before an AI agent executes a consequential action, arifOS evaluates the proposal
against thirteen constitutional floors (F1–F13) and returns one of four verdicts — `SEAL`
(authorized), `HOLD` (paused), `SABAR` (partial), `VOID` (blocked). The human sovereign keeps
the final veto (F13). Every governed action leaves a receipt in the append-only ledger
(VAULT999). It runs as an MCP server (`pip install arifos`) so any MCP-capable agent can call it —
**9 tools** on the wire (measured 2026-12-12: the canonical 8 verbs plus the declared coordination
lane `arif_report`; live `tools/list` remains the source of truth).

The verdicts are ordered and non-compensatory: a stronger verdict always dominates a weaker one.

## 2. Author & Architect

**Muhammad Arif bin Fazil (ARIF)** designed and directed this system. AI agents served as
transcribers and builders under his instruction; they are not credited as creators.

## 3. Federation map

arifOS is one organ of a small federation. Division of labour (source: `AGENTS.md`):
arifOS judges · A-FORGE executes · GEOX (earth), WEALTH (capital), WELL (vitality) are domain
organs · FRAME witnesses · arifFlow metabolises · AAA coordinates · the human sovereign decides.

| Surface | What it is | last_verified |
|---|---|---|
| `:8088` | kernel REST/HTTP + MCP interface (`/health`, `/tools`, `/mcp`, `/status`) | 2026-12-10 (declared in `AGENTS.md`; live truth is the endpoint itself) |
| `:8100` | VAULT999 internal viewer | declared in `AGENTS.md`; no listener observed 2026-12-12 |
| `https://mcp.arif-fazil.com/mcp` | public MCP endpoint | 2026-12-10 (declared in `server.json`) |
| `https://arifos.arif-fazil.com` | project homepage | 2026-12-10 (declared in `server.json`) |

Port and tool counts of other organs: **UNKNOWN from this repository** (they live in federation
config, not here). Standing rule from `AGENTS.md`: live `:8088/health` and `tools/list` beat any
static number in prose — including this table.

## 4. Quick start

```bash
# as an MCP client would install it
pip install arifos

# development install — default light tier (120 packages, no torch)
uv sync --frozen

# full test-suite — heavy tier only (≈400 packages incl. torch, ≈7 GB on disk;
# exactly what CI runs: .github/workflows/01-unified-ci.yml)
uv sync --frozen --all-extras
uv run python3 -m pytest tests/test_phase0_standalone.py tests/test_mcp_inspector.py \
    tests/test_surface_lock.py tests/test_unified_memory.py tests/test_registry.py \
    tests/test_psi_shadow.py -q

# health
curl -s http://127.0.0.1:8088/health
```

Agents: start with plain `uv sync --frozen` — add `--all-extras` only when a test fails for
lack of it. A worktree bootstrapped with `--all-extras` is the largest single cause of disk
exhaustion on shared build machines. Package counts measured with `uv sync --frozen
--dry-run` on this tree, 2026-12-12.

CI creates a model-registry stub before running the tests (same workflow). Agent-facing
instructions live in `AGENTS.md`; the machine contract (endpoint, client snippets, session
lifecycle) is its §7.

## 5. Repo layout (from `tree -L 1`)

| Directory | What it holds |
|---|---|
| `GENESIS/` | constitutional canon (`000_KERNEL_CANON.md`) — protected, read-only |
| `arifosmcp/` | the live MCP runtime package (server, tools, contracts) |
| `arifos/`, `arifos_av/`, `core/`, `adapters/`, `governance/`, `contracts/` | code packages |
| `tests/`, `conformance/`, `specs/` | tests, protocol conformance suites, specifications |
| `docs/` | documentation (`docs/history/` archives · `docs/operations/` runbooks) |
| `static/` | served web surfaces (includes protected theory pages) |
| `scripts/`, `commands/`, `tools/` | generators and operational tooling |
| `deploy/`, `ops/`, `config/` | deployment and operations configuration |
| `registry/`, `schemas/`, `federation/` | registries and schema definitions |
| `memory/`, `vault/`, `proof/`, `.well-known/`, `.megamemory/`, `.arifos/` | runtime and governance state (inventory: 2026-12-10 housekeeping run) |
| `eval/`, `examples/` | evaluation material and examples |
| `_retired/` | retired material — never deleted (see `_retired/README.md`) |
| `boundary/`, `calibration/`, `cards/`, `doctrine/`, `formal/`, `okf/`, `proposals/`, `reports/`, `theory/`, `app/`, `supabase/`, `VISION_ORGAN/` | internal working areas — read the files inside |

## 6. Governance pointers

- [`FEDERATION_CONTRACT.md`](FEDERATION_CONTRACT.md) — the federation contract
- [`GENESIS/000_KERNEL_CANON.md`](GENESIS/000_KERNEL_CANON.md) — kernel canon (the constitution)
- [`AGENTS.md`](AGENTS.md) — canonical agent instructions (machine contract + start manifest merged 2026-12-10)
- [`CHANGELOG.md`](CHANGELOG.md) · [`SECURITY.md`](SECURITY.md) · [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`CITATION.cff`](CITATION.cff)

## 7. Branch policy

- `main` is the canon line. Changes land by pull request.
- `archive/*` branches are preserved history — including `archive/main-2026-12`, the main line as
  it stood before 2026-12-09. They are never deleted and never force-pushed.
- Tag `pre-zen-20261210` marks the tree as it stood before the 2026-12-10 housekeeping run.

## 8. License

AGPL-3.0 — see [`LICENSE`](LICENSE).

## What is not yet proven

Independent reconstruction: no external verifier bound. Actor binding: observed calls unsigned.
Receipt fidelity: HOLD persisted as ok:true on the invocation-telemetry surface. Sink agreement:
one event omitted from organ counters. Unmeasured is not pass. Sources:
[`CURRENT_VERIFIED_STATE.md`](CURRENT_VERIFIED_STATE.md) · [`CLAIM_REGISTRY.yaml`](CLAIM_REGISTRY.yaml).

<!-- FEDERATION-STANDARD v2026-10-17 START :: 333-AGI audit :: source: organs.yaml + git + live probes -->
## 🔗 Federation Identity
| Field | Value |
|---|---|
| Organ | `arifos` · CORE · governance_kernel |
| Ports | 8088 (/mcp) |
| Unit | arifos.service |
| Authority ceiling | JUDGE_ONLY |
| Public MCP | https://mcp.arif-fazil.com/mcp (canonical; live alias: https://arifos.arif-fazil.com/mcp) |
| Flow graph | [FEDERATION_CONTRACT.md](./FEDERATION_CONTRACT.md) §4 authority chain · §2 organ map (in-repo; the AAA mirror `github.com/ariffazil/AAA/FEDERATION.md` returned 404, observed 2026-11-18) |
<!-- FEDERATION-STANDARD v2026-10-17 END -->

<!-- GENERATED:CURRENT-STATE:BEGIN · source: scripts/generate_current_state.py · never hand-edit -->
> ### ⚠️ Current verified state — generated, never hand-edited
>
> **Runtime self-measurement:** kernel probe down @2026-12-12T20:36:49Z — no cached value written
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
