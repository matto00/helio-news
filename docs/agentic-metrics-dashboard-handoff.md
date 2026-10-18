# Handoff — daily dashboards for agentic-development metrics

**Status:** not started. Requested 2026-09-16; deferred so the operator can pick it up later.

## What is wanted

A daily helio dashboard, built by the helio-news pipeline, surfacing the metrics from the Concertino research artifact — the same data the operator was reading in a terminal and wanted on a dashboard instead.

## Where the data is

**Already extracted and reproducible.** `~/obsidian/concertino/analysis/` holds deterministic scripts and generated JSONL:

| file | contents |
|---|---|
| `data/events-CON.jsonl`, `data/events-HEL.jsonl` | 11,919 normalized run events across both repos |
| `data/runs-CON.jsonl`, `data/runs-HEL.jsonl` | 349 run intervals with harness, models, branch |
| `data/escalations.jsonl` | 376 escalations, classified, joined to resolutions |
| `data/provenance.jsonl` | 1,326 Linear tickets classified by origin |
| `data/linear-{CON,HEL}.jsonl` | raw Linear issue metadata |

`analysis/README.md` documents regeneration and every known limitation. Scripts re-run from `~/Development/{concertino,helio}/.concertino/runs/` plus Linear MCP.

A third source will exist once `~/Development/rama` is running: its `record/log/*.jsonl`, read via `record/lib/read.js`. **That reader preserves schema eras and refuses to coerce fields across them** — do not bypass it by parsing the JSONL directly, and do not flatten eras to make charting easier. The discontinuities are the signal.

## Panels worth building

Ranked by what the analysis actually showed:

1. **Escalation class mix over time, normalized per run.** The core chart. Classes: `mechanical`, `followup-triage`, `budget-gate`, `scope-intent`, `design-product`, `multi-part`. Weekly bins. The finding it carries: judgment-class escalations rose while throughput held flat.
2. **Escalations by raising role** (`script` vs `orchestrator` vs sub-agents). This is what cracked the W35 cliff — the cliff was entirely in the `script` role while orchestrator volume held flat. Any unexplained movement should be decomposed this way first.
3. **Follow-up triage volume.** Currently falling 7x (16 → 1 per week against flat throughput) and unexplained. The most interesting open question in the corpus.
4. **Run throughput and duration**, as the denominator for everything above.
5. **Arm requests and petitions** (Rama only, once it exists). What the agents asked a human to do in the world, and what was refused.

## Cautions carried from the analysis

- **Answer-derived figures are untrustworthy.** 376 raises against 454 resolution events; escalations have no id and ~66% of raise↔resolution pairings are unsafe. Charting latency or answer distribution will produce confident nonsense until CON-188 lands. Chart *raises*, which are reliable.
- **Provenance is not measurable.** The in-run lift is 1.18x / 1.19x over base rate in both repos — chance. Do not build an "agent-originated tickets" panel; it would be measuring nothing. CON-190 fixes this at the source.
- **Instrumentation moves under you.** A metric can change because behavior changed or because emission changed. CON-191 adds `schema.change`; until then, annotate discontinuities manually rather than trusting a smooth line.

## Related tickets

CON-188 (escalation ids, lossless resolution), CON-189 (typed verdicts), CON-190 (ticket provenance), CON-191 (schema change tracking), CON-192 (follow-up survival). Several panels get materially better once these land; 1 and 2 above are buildable today.

## Reading first

`~/obsidian/concertino/00 - Index.md` — in particular the claim-status table, which grades every finding and marks four as withdrawn or refuted. Do not chart a withdrawn claim.
