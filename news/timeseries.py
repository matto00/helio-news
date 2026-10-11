"""Persistent history logs — the part of helio-news that is NOT rebuilt daily.

Everything else on the boards is create-fresh / delete-old: a story's panels are
about today's story and mean nothing tomorrow. But helio keeps run history per
*Output* (sparklines, "vs 7d" deltas, compare overlays) and deleting a pipeline
cascades its Outputs' history away — so anything meant to show change over
time has to live in resources that survive the daily cleanup.

A *log* is one helio dataset source that gains a day's rows each run (one row,
or one per category), trimmed to a sliding window because helio rejects — does
not evict — an append past 500 rows. Each *view* over a log is a persistent
pipeline + Output; the daily row write auto-runs them, and each run is one more
history point. Panels are placed fresh each day like every other panel (a
panel is only a placement; deleting it leaves the Output and its history).

Naming: `newshist-src-<log>`, `newshist-pipe-<log>-<view>`, Outputs
`newshist_out_<log>_<view>`. None of those match `cleanup_news_resources`'
`news-` / `news_out_` patterns, so the daily sweep leaves them alone.

The same day written twice (a re-run) replaces that day's rows rather than
duplicating them, so the log stays one-entry-per-day however often a morning
is retried.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date, timedelta

PREFIX = "newshist"
MAX_ROWS = 500          # helio DatasetMaxRows: an append past it is a 400


@dataclass
class View:
    key: str                       # stable id fragment — renaming it orphans the old view
    title: str
    kind: str                      # chart | metric | table
    config: dict                   # full Output config (fieldMapping included)
    steps: list[dict] = field(default_factory=list)
    chart_type: str | None = None  # panel appearance; chart views only


@dataclass
class Log:
    key: str
    columns: list[dict]            # first column is always the ISO `date`
    keep_days: int
    views: list[View]

    @property
    def source_name(self) -> str:
        return f"{PREFIX}-src-{self.key}"

    def pipeline_name(self, view: View) -> str:
        return f"{PREFIX}-pipe-{self.key}-{view.key}"

    def output_name(self, view: View) -> str:
        return f"{PREFIX}_out_{self.key}_{view.key}".replace("-", "_")


def merge_rows(existing: list[list], today: list[list], day: date,
               keep_days: int) -> tuple[list[list], bool]:
    """The log's row set after writing `today` for `day`.

    Returns (rows, append_only): `append_only` is True when nothing already
    stored had to go (no same-day rows to supersede, nothing aged out, room
    under the cap) — the caller can then append just `today` instead of
    replacing everything."""
    cutoff = (day - timedelta(days=keep_days - 1)).isoformat()
    iso = day.isoformat()
    kept = [r for r in existing if r and cutoff <= str(r[0]) < iso]
    # A later date than `day` in the log (clock skew, a manual write) is kept
    # out too; the log is a past-to-present record.
    rows = kept + today
    if len(rows) > MAX_ROWS:
        rows = rows[-MAX_ROWS:]
    append_only = len(kept) == len(existing) and len(rows) == len(existing) + len(today)
    return rows, append_only


def trim_backfill(rows: list[list], day: date, keep_days: int) -> list[list]:
    rows, _ = merge_rows(rows, [], day, keep_days)
    return rows


async def ensure_log(helio, log: Log, today_rows: list[list], day: date,
                     backfill=None) -> dict[str, str]:
    """Create the log + its views if missing, write today's rows, and return
    {view.key: output_id}. `backfill` (callable → rows) seeds a NEW log with
    whatever past days can be reconstructed; it is never called again."""
    ctx = await helio.workspace_context()
    source = next((s for s in ctx.get("dataSources", [])
                   if s.get("name") == log.source_name), None)
    created = source is None
    if created:
        seed = trim_backfill(backfill() if backfill else [], day, log.keep_days)
        source = await helio.call("create_data_source", {
            "name": log.source_name, "columns": log.columns, "rows": seed})
        print(f"· history: created log '{log.key}' ({len(seed)} backfilled rows)",
              file=sys.stderr)
    source_id = source["id"]

    pipelines = {p.get("name"): p for p in ctx.get("pipelines", [])}
    outputs: dict[str, str] = {}
    fresh: list[str] = []
    for view in log.views:
        pipe = pipelines.get(log.pipeline_name(view))
        if pipe and pipe.get("outputs"):
            output_id = pipe["outputs"][0]["id"]
            # Re-assert the config each run so a change here reaches prod;
            # an unchanged key is tolerated by helio's write validation.
            await helio.call("update_output", {"outputId": output_id, "config": view.config})
        else:
            output_id, pipeline_id = await _create_view(helio, log, view, source_id)
            fresh.append(pipeline_id)
        outputs[view.key] = output_id

    existing = await _read_rows(helio, source_id)
    rows, append_only = merge_rows(existing, today_rows, day, log.keep_days)
    if append_only and not today_rows:
        # Nothing to add and nothing aged out: no write, no extra history point.
        for pipeline_id in fresh:
            await helio.call("run_pipeline", {"pipelineId": pipeline_id})
        return outputs
    if append_only:
        res = await helio.call("append_dataset_rows",
                               {"dataSourceId": source_id, "rows": today_rows})
    else:
        res = await helio.call("replace_dataset_rows",
                               {"dataSourceId": source_id, "rows": rows})
    # The write auto-runs every eligible view (one history point each). A view
    # helio declined to auto-run, or one created just now, is run explicitly.
    denied = {d.get("pipelineId") for d in res.get("deniedPipelines", []) or []} \
        if isinstance(res, dict) else set()
    for pipeline_id in set(fresh) | (denied - {None}):
        await helio.call("run_pipeline", {"pipelineId": pipeline_id})
    return outputs


async def _create_view(helio, log: Log, view: View, source_id: str) -> tuple[str, str]:
    from .helio_client import _chain

    steps = _chain(view.steps) if view.steps else []
    spec = {"kind": view.kind, "name": log.output_name(view), "config": view.config}
    if steps:
        spec["nodeStepClientId"] = steps[-1]["clientId"]
    pipe = await helio.call("create_pipeline", {
        "name": log.pipeline_name(view),
        "roots": [{"sourceId": source_id}],
        "steps": steps,
        "outputs": [spec],
    })
    return pipe["outputs"][0]["id"], pipe["id"]


async def _read_rows(helio, source_id: str) -> list[list]:
    rows: list[list] = []
    cursor = None
    while True:
        args = {"dataSourceId": source_id, "limit": 500}
        if cursor is not None:
            args["cursor"] = cursor
        page = await helio.call("get_dataset_rows", args)
        rows += [r.get("data", []) for r in page.get("rows", [])]
        cursor = page.get("nextCursor")
        if cursor is None:
            return rows


async def place_views(helio, dashboard_id: str, log: Log, outputs: dict[str, str]) -> list[dict]:
    """Place every view of `log` on a board; returns the `built` entries the
    board's layout pass consumes."""
    built = []
    for view in log.views:
        pid = await helio.place_output(dashboard_id, outputs[view.key], view.title,
                                       chart_type=view.chart_type)
        built.append({"id": pid, "kind": view.kind, "title": view.title,
                      "importance": 2, "chart_type": view.chart_type,
                      "note": "history"})
    return built


# ── view building blocks ─────────────────────────────────────────────────────

LATEST_ROW = [
    {"type": "sort", "config": {"sortBy": [{"direction": "desc", "field": "date"}]}},
    {"type": "limit", "config": {"count": 1}},
]
