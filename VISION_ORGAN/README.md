# VISION_ORGAN — federation vision capability package

**Status:** CAPABILITY PACKAGE (federated capability family) — **NOT a constitutional organ.**
**Placement ruling:** F13 zen directive 2026-12-14 — *"federate the vision intelligence capabilities
skills and tools in the entire system … update github repo arifOS"*.
**Owner lane:** 333-AGI (CTO) · contract authority: arifOS floors · truth pane: `mata` ·
routing door: `aaa-capability-compiler`.

## 1. What this is / is not

| | |
|---|---|
| **IS** | the generation→QA shadow pipeline (scene contract → generate → atomic quality gate → ledger), the provider-neutral `vision.invoke` contract (design), and the evidence bridge into the federation |
| **IS NOT** | a source of authority. Vision observes. It never adjudicates, never publishes, never self-certifies |
| **IS NOT** | the owner of vision *understanding* — that is the shared primitive lane (`mimo-vision`, `zai-vision`, `media-ingest`, `image-analyzer`, Hermes PRMT) behind the MATA truth pane |
| **IS NOT** | an organ: no port, no floor jurisdiction, no ring. The directory name predates this ruling and is kept because `fed.perception.event.v1`'s `source.organ` enum carries it |

## 2. Placement — the answer to "GEOX? A-FORGE? Hermes?"

**None of them owns vision. Each consumes it.** Ownership lives in the layer, not the organ:

| Layer (never mixed) | Function | Owner |
|---|---|---|
| **PERCEIVE** | pixels → transcript/evidence (`see` · `watch` · OCR · media read) | shared primitives: `mimo-vision` / `zai-vision` / `media-ingest` / `image-analyzer`. Inbound chat images terminate at the HERMES gateway via PRMT transcript — zero raw image bytes in reasoning context (SCAR-VIS-001) |
| **ATTEST** | evidence envelope: typed observations + epistemic label + trust + provenance | `fed.perception.event.v1` (pinned in `schemas/`) — every visual claim crossing an organ boundary leaves as an **event**, never as prose |
| **INTERPRET** | domain judgment on the evidence | **GEOX** (geological: reflectors, faults, structure) · **WEALTH** (charts) · **WELL** (body mirror) · physique doctrine (`aaa-human-physique-topology`) |
| **EXECUTE** | artifacts, generation dispatch, renders | **A-FORGE** (`rtc-loop`, `forge-vision-densify`, VSS parser/verifier) |
| **ROUTE** | which lane serves a task | **AAA** `aaa-capability-compiler` (one front door) + `mata` pane (capability truth, HARAM-3: no lane claim without a live probe <24h) |
| **GOVERN** | evidence admissibility, identity rules, decision | **arifOS** floors (F2/F6/F9/F11) · 888-APEX for irreversible · **ARIF decides** |

**Zen verdict:** *Vision observes · GEOX/WEALTH/WELL interpret · A-FORGE executes · arifOS governs · ARIF decides.*

## 3. Federation bridge (the wiring)

1. **Evidence envelope.** `ledger/vision-jobs.jsonl` rows and any vision claim crossing an organ
   boundary carry `fed.perception.event.v1` — see `schemas/fed-perception-event.example.json`,
   enforced by `tests/test_vision_fed_perception_event.py`. `trust.content_is_untrusted` is
   **const true**: visual content is Level-5 data, never instruction.
2. **Shared perception contract** (one instrument — closes the MATA-flagged drift of 2026-09-13):
   all image/video understanding lanes agree on formats, size caps and the image-token formula
   documented in `/root/AAA/knowledge-graph/MATA.md`. GEOX's `geox_vision_mimo_inference` consumes
   this contract; the contract is fixed here, the GEOX-side wiring is its own owner's change.
3. **PRMT transcript law** — reasoning models receive transcripts, never image bytes (SCAR-VIS-001).
4. **Identity rules** — real-person edits obey the 6 Iron Rules (`canon/VISION_EXECUTION_NEXT.md`,
   Phase C): *"Hang jangan ubah muka manusia."*
5. **Quality gate** — structural compliance only (PASS/FAIL/UNCERTAIN per the failure taxonomy);
   never an aesthetic score, never auto-approve, never external publish. Shadow mode stays ON
   until 888/F13 opens a ring.

## 4. Registration law status (`organ-capability-map`)

| Artifact | State |
|---|---|
| (1) skill/package in all homes | ✅ this package + `mata` + `mimo-vision` + `forge-vision-densify` … (42-skill family, inventoried in `visual-intelligence-federation-compile.md`) |
| (2) distillation-map row | ✅ 2026-12-14 — VISION family row in `/root/docs/organ-capability-distillation.md` (owner 333-AGI) |
| (3) AAA registry row if Ring ≥2 | ⛔ N/A today — no Ring ≥2 vision routing exists; register before any paid/decision-gated vision routing is added |

## 5. Design patterns adopted (external survey 2026-12-14)

1. **Evidence-carrying perception** (ECA — arxiv.org/html/2605.19192): model language *proposes*;
   certified predicates *authorize*. Maps onto our VSS assertion-ledger and the const-true trust
   field. Hallucination-to-action conversion (H2AC) is the failure it blocks.
2. **One catalog front door keyed by identity + origin** (MCP SEP-2640): all vision skills/tools
   resolve through `aaa-capability-compiler`, never per-organ ad-hoc surfaces.
3. **Typed parts + `stripped_reason` + accept/abstain** (OTel GenAI semconv; C2PA Well-Formed /
   Valid / Trusted states): uncertainty is a **decision field on the envelope**, not prose.

**Anti-patterns refused:** (a) a green surface read as capability evidence — a passing
`models`/`tools/list` or a "Trusted" badge proves routing or signing, not served capability
(SCAR-VIS-002; measured 24.5pp declared-vs-bound binding gap — zenodo.org/records/22649163);
(b) interpretation leaking into admissibility — semantic plausibility deciding what pixels "must"
say (forced-completion OCR, stable-but-wrong consensus). Perception canaries therefore use paired
fixtures with semantic predictability removed (`mata` §canaries), and `epistemic` never admits a
"TRUTH" value.

## 6. Scars bound — SCAR-VIS-001..008

`/root/AAA/canon/SCAR_RECORDS/scar-006-vision-intelligence-complete.md`: 413 payload collapse ·
`supports_vision` premature poisoning · split failure domain / billing brick · and five more.
Read before extending any vision lane.

## 7. Open follow-ups (named owner — nothing floats)

| Item | Owner | Note |
|---|---|---|
| promote `visual-intelligence-federation-compile.md` BERASAS → ACTIVE_CANONICAL | **F13 (lg:444)** | the compile has existed since 2026-10-08; promotion is a canon act, not a code act |
| GEOX adapter rides the shared perception contract | GEOX owner (CSO lane / 555) | contract fixed here (§3.2); wiring is a GEOX-side change |
| `vision.invoke` DESIGN-ONLY → live tool surface | AAA/FED tool-surface governance | stateless contract since 2026-09-04; adding a tool is T2, not a README line |
| AAA registry row if Ring ≥2 vision routing is added | 333-AGI | registration-law artifact (3) |

*DITEMPA BUKAN DIBERI ⚒️ — vision observes, it does not judge.*
