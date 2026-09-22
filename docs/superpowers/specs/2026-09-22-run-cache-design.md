# Same-day run cache — design

**Date:** 2026-09-22
**Status:** approved, not yet implemented

## Problem

A run that fails late throws away everything before the failure. On 2026-09-22
three runs died after 45–70 minutes each — one on a systemd timeout, one on a
single ollama 500 during fact extraction — and each restart re-ran the whole
pipeline from triage. Triage alone is ~10 minutes; a full run is 45–90.

Failures cluster: the day you are debugging one is the day you restart five
times. That is exactly when re-running an hour of identical model calls costs
the most.

## Goal

A restarted run on the same day reuses the model work the previous attempt
finished, and re-does only what failed. On days when nothing fails, the feature
is invisible: no behavior change, no added latency, and the day's files are
swept the next morning.

Non-goals: resuming the helio write, caching enricher calls (web search, stock
quotes — those are the parts worth keeping fresh), and any cross-day reuse.

## Design

### A replay cache, not a resume marker

Nothing records that a run failed or how far it got. Each model call looks
itself up before issuing an HTTP request. A second run therefore walks the same
path as the first and skips the calls already answered. This keeps the mechanism
to one choke point and means a crash anywhere — including during the helio write
— replays the model pipeline from cache in seconds.

### Key and storage

One JSON file per call under `state/cache/<YYYY-MM-DD>/`, named by a SHA-256 of:

- model
- system prompt
- user prompt
- the options dict actually sent (`num_ctx`, `num_predict`, `temperature`)
- `think` (reasoning effort)

Per-hash files match the existing `state/bodies/` convention, stay readable with
`cat`, and need no schema. Writes are single-process and sequential, so a
database buys nothing. The date lives in the directory name, so expiry is a
directory delete rather than per-entry bookkeeping.

Because the key covers the full prompt, editing a system prompt or changing a
`reasoning:` effort level misses naturally and re-runs that pass. No manual
invalidation.

### What is cached

Only a call that returned parseable JSON. Failures, HTTP errors, and the empty
`{}` fallback are never stored, so a resumed run re-attempts precisely the calls
that went wrong. The retry inside `chat_json` is not separately cached; the
successful attempt is stored under the original call's key.

### Article snapshot

The fetch is not stable — today's three attempts pulled 381, 384 and 385
articles. A changed article list changes triage's prompt, which would miss the
cache and cascade into every downstream pass. So the first run of the day writes
its fetched articles to `state/cache/<day>/articles.json` and later runs load it.

Consequence, accepted: a resumed run does not see news that broke since the
failed attempt. `--fresh` is the escape hatch.

### TTL

At startup the run deletes every `state/cache/` subdirectory whose name is not
today's date. Strict one day. Headlines and artifacts worth keeping already live
in `state/history/`; this cache is scratch.

### Flag

`--fresh` deletes today's cache directory before running, for starting a clean
day after a bad one.

## Components

| File | Change |
|------|--------|
| `news/cache.py` | New. Key derivation, paths, get/put, sweep, `--fresh` drop. |
| `news/agents.py` | `Ollama.chat_json` consults the cache, stores on successful parse. |
| `news/fetch.py` | `fetch_all` writes/loads the day's article snapshot. |
| `news/run.py` | `--fresh` flag; sweep at startup. |

## Testing

TDD, using the existing fakes in `tests/`:

- a cache hit returns without any HTTP call
- a miss issues the call and stores the result
- an HTTP failure and an empty `{}` result are not stored
- a changed prompt, model, or effort level produces a different key
- the sweep deletes yesterday's directory and keeps today's
- `--fresh` drops today's directory
- the article snapshot round-trips, and the second fetch does not hit the network

## Risks

- **Stale replay.** A resumed run reuses yesterday's-minute-old judgements about
  today's news. Bounded by the 1-day TTL and `--fresh`.
- **Disk.** A few hundred KB per day, swept the next morning.
- **A poisoned entry.** A call that parsed but returned nonsense is replayed on
  every resume that day. `--fresh` is the answer; not worth more machinery.
