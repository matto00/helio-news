"""The history logs helio-news keeps (see news.timeseries for the mechanism).

  shape     one row per (date, domain, sentiment): the day's story mix — a
            domain × day heatmap and a sentiment-by-day stacked bar (Overview)
  runs      one row per daily run: duration, volume, boards built, ok/failed —
            a run-health strip that makes a broken morning visible (Overview)
  pulse-<p> one row per day per project: open tickets/bugs and the previous
            UTC day's completions — sparkline/delta metrics plus a 7-day
            rolling throughput line (project boards)

Every value is measured (fetch counts, Linear, the run's own clock); nothing
here is model-produced except the triage's own domain/sentiment labels, which
the boards already show.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from .timeseries import LATEST_ROW, Log, View

T_STR, T_INT, T_NUM = "string", "integer", "double"


def _col(name: str, type_: str, required: bool = True) -> dict:
    return {"name": name, "type": type_, "required": required}


# ── shape of the day ─────────────────────────────────────────────────────────

SHAPE = Log(
    key="shape",
    columns=[_col("date", T_STR), _col("domain", T_STR), _col("sentiment", T_STR),
             _col("stories", T_INT)],
    keep_days=45,           # ≤ ~10 rows/day keeps 45 days well under 500
    views=[
        View(key="heatmap", title="The news, day by day", kind="chart", chart_type="heatmap",
             # a heatmap's columns follow row order
             steps=[{"type": "sort", "config": {"sortBy": [{"direction": "asc", "field": "date"}]}}],
             config={"chartType": "heatmap", "aggregation": None,
                     "fieldMapping": {"xAxis": "date", "series": "domain", "yAxis": "stories"}}),
        View(key="mood", title="Mood of the news", kind="chart", chart_type="bar",
             steps=[{"type": "aggregate", "config": {
                         "groupBy": [{"name": "date", "type": "string"},
                                     {"name": "sentiment", "type": "string"}],
                         "aggregations": [{"alias": "stories", "field": "stories", "fn": "sum"}]}},
                    {"type": "sort", "config": {"sortBy": [{"direction": "asc", "field": "date"}]}}],
             config={"chartType": "bar",
                     "fieldMapping": {"xAxis": "date", "series": "sentiment", "yAxis": "stories"},
                     "chartOptions": {"bar": {"stacking": "stacked"}}}),
    ],
)


def shape_rows(day: date, stories) -> list[list]:
    counts = Counter((s.domain or "general", s.sentiment or "neutral") for s in stories)
    return [[day.isoformat(), d, sent, n] for (d, sent), n in sorted(counts.items())]


def shape_backfill(history_entries_by_day: dict[str, list[dict]]) -> list[list]:
    """Rows for past days from state/history day-files (each entry carries the
    story's domain + sentiment as triaged that morning)."""
    rows: list[list] = []
    for day in sorted(history_entries_by_day):
        counts = Counter((e.get("domain") or "general", e.get("sentiment") or "neutral")
                         for e in history_entries_by_day[day])
        rows += [[day, d, sent, n] for (d, sent), n in sorted(counts.items())]
    return rows


# ── run health ───────────────────────────────────────────────────────────────

SLOW_S, TIMEOUT_S = 2 * 3600, 3 * 3600      # the service's TimeoutStartSec is 3h


def runs_log(boards_total: int) -> Log:
    return Log(
        key="runs",
        columns=[_col("date", T_STR), _col("status", T_STR), _col("duration_s", T_INT),
                 _col("duration_min", T_NUM), _col("articles", T_INT, False),
                 _col("stories", T_INT, False), _col("boards_built", T_INT, False),
                 _col("boards_total", T_INT, False)],
        keep_days=180,
        views=[
            View(key="duration", title="Last run took", kind="metric", steps=LATEST_ROW,
                 config={"fieldMapping": {"value": "duration_s"}, "format": "duration",
                         "compare": "previous_run",
                         "conditionalFormats": [
                             {"op": "gte", "value": TIMEOUT_S, "tone": "error", "label": "timed out"},
                             {"op": "gte", "value": SLOW_S, "tone": "warning", "label": "slow"},
                             {"op": "lt", "value": SLOW_S, "tone": "success"}]}),
            View(key="boards", title="Boards built", kind="metric", steps=LATEST_ROW,
                 config={"fieldMapping": {"value": "boards_built"}, "compare": "previous_run",
                         "conditionalFormats": [
                             {"op": "lt", "value": boards_total, "tone": "error",
                              "label": "partial build"},
                             {"op": "gte", "value": boards_total, "tone": "success"}]}),
            View(key="trend", title="Run time (minutes)", kind="chart", chart_type="bar",
                 steps=[{"type": "sort", "config": {
                     "sortBy": [{"direction": "asc", "field": "date"}]}}],
                 config={"chartType": "bar",
                         "fieldMapping": {"xAxis": "date", "yAxis": "duration_min"},
                         "referenceLines": [
                             {"value": TIMEOUT_S // 60, "label": "timeout", "tone": "error"}],
                         "referenceBands": [
                             {"from": SLOW_S // 60, "to": TIMEOUT_S // 60, "label": "slow",
                              "tone": "warning"}]}),
        ],
    )


def run_row(day: date, status: str, duration_s: int, articles=None, stories=None,
            boards_built=None, boards_total=None) -> list:
    return [day.isoformat(), status, int(duration_s), round(duration_s / 60, 1),
            articles, stories, boards_built, boards_total]


_J_START = re.compile(r"^(\S+) \S+ systemd\[1\]: Starting helio-news")
_J_FETCH = re.compile(r"· fetched (\d+) fresh articles")
_J_STORIES = re.compile(r"· gemma produced (\d+) stories")
_J_END = re.compile(r"^(\S+) \S+ systemd\[1\]: (?:news\.service: Deactivated successfully|"
                    r"Failed to start helio-news|news\.service: Failed with result)")


def runs_backfill(journal: str) -> list[list]:
    """Past runs from `journalctl -u news.service -o short-iso`: one row per
    run (the last run of a day wins — a manual retry supersedes the morning).
    Board counts are unknown for past runs and left null."""
    by_day: dict[str, list] = {}
    start = articles = stories = None
    for line in journal.splitlines():
        if m := _J_START.match(line):
            start, articles, stories = datetime.fromisoformat(m.group(1)), None, None
        elif start and (m := _J_FETCH.search(line)):
            articles = int(m.group(1))
        elif start and (m := _J_STORIES.search(line)):
            stories = int(m.group(1))
        elif start and (m := _J_END.match(line)):
            end = datetime.fromisoformat(m.group(1))
            ok = "Deactivated successfully" in line
            d = start.date()
            by_day[d.isoformat()] = run_row(d, "ok" if ok else "failed",
                                            int((end - start).total_seconds()),
                                            articles, stories)
            start = None
    return [by_day[k] for k in sorted(by_day)]


# ── project pulse ────────────────────────────────────────────────────────────

def pulse_log(slug: str) -> Log:
    return Log(
        key=f"pulse-{slug}",
        columns=[_col("date", T_STR), _col("open_tickets", T_INT, False),
                 _col("open_bugs", T_INT, False), _col("completed", T_INT)],
        keep_days=365,
        views=[
            View(key="openbugs", title="Open Bugs", kind="metric", steps=LATEST_ROW,
                 config={"fieldMapping": {"value": "open_bugs"}, "compare": "7d"}),
            View(key="backlog", title="Open Tickets", kind="metric", steps=LATEST_ROW,
                 config={"fieldMapping": {"value": "open_tickets"}, "compare": "7d"}),
            View(key="throughput", title="Throughput (7-day rolling)", kind="chart",
                 chart_type="line",
                 steps=[{"type": "window", "config": {
                            "partitionBy": [], "orderBy": [{"field": "date", "direction": "asc"}],
                            "function": "rolling_sum", "field": "completed",
                            "outputColumn": "completed_7d", "frameSize": 7, "frameUnit": "days"}},
                        {"type": "sort", "config": {
                            "sortBy": [{"direction": "asc", "field": "date"}]}}],
                 config={"chartType": "line",
                         "fieldMapping": {"xAxis": "date", "yAxis": "completed_7d"},
                         "chartOptions": {"line": {"smooth": True, "showPoints": False}}}),
        ],
    )


def _utc_day(ts: str | None) -> str | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).date().isoformat()


def pulse_row(day: date, completed: list[dict], open_tickets: list[dict]) -> list:
    """Today's row: the open backlog as of now, plus tickets completed on the
    previous full UTC day (so every row's `completed` covers a whole day)."""
    yday = (day - timedelta(days=1)).isoformat()
    done = sum(1 for c in completed if _utc_day(c.get("completedAt")) == yday)
    bugs = sum(1 for t in open_tickets
               if any(lbl.get("name") == "Bug" for lbl in t.get("labels", {}).get("nodes", [])))
    return [day.isoformat(), len(open_tickets), bugs, done]


def pulse_backfill(day: date, completed: list[dict], lookback_days: int) -> list[list]:
    """Past rows from the lookback's completions: `completed` is exact for
    every past day; the open counts can't be reconstructed and stay null."""
    per_day = Counter(_utc_day(c.get("completedAt")) for c in completed)
    rows = []
    for back in range(lookback_days, 0, -1):
        d = day - timedelta(days=back)
        prev = (d - timedelta(days=1)).isoformat()
        rows.append([d.isoformat(), None, None, per_day.get(prev, 0)])
    return rows
