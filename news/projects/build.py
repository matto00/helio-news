"""Per-project pulse boards: fetch Linear + git activity, upload raw CSVs,
let helio's pipelines compute every statistic, add one LLM narrative panel.
Called from news/run.py's apply_plan, inside the same HelioClient session
the news boards use — see the design spec for why this shape (not the news
pipeline's triage/extract/critic/planner chain)."""

from __future__ import annotations

import sys
from datetime import datetime, timezone

from ..agents import Ollama
from ..helio_client import HelioClient
from ..providers import gcp_monitoring, linear
from .. import logs, timeseries
from . import gitlog, memory, metrics, narrative


# Row tones for the oldest-open table. First match wins, so the stricter rule
# goes first.
OLDEST_TONES = [
    {"op": "gt", "value": 90, "tone": "error", "column": "ageDays", "target": "row",
     "label": "over 90 days"},
    {"op": "gt", "value": 30, "tone": "warning", "column": "ageDays", "target": "row",
     "label": "over 30 days"},
]


def _velocity_config(completed: int, lookback_days: int) -> dict:
    """A reference line at the lookback window's average tickets per week, so a
    slow or busy week reads against the norm."""
    weeks = max(lookback_days / 7, 1)
    avg = round(completed / weeks, 1)
    return {"referenceLines": [{"value": avg, "label": f"{lookback_days}d avg"}]}


def _slug(name: str) -> str:
    return "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")


async def build_project_boards(config: dict, helio: HelioClient, board_ids: dict[str, str]) -> None:
    """board_ids maps project name -> an already-ensured, already-cleared
    dashboard id (news/run.py's apply_plan folds project names into its
    existing board_ids setup so cleanup_news_resources() catches
    project-pulse resources in the same sweep as the news boards)."""
    pcfg = config.get("projects", {})
    if not pcfg.get("enabled"):
        return
    for item in pcfg.get("items", []):
        name = item.get("name", "<unnamed>")
        try:
            dashboard_id = board_ids.get(item.get("name", ""))
            if dashboard_id is None:
                print(f"· project '{name}' skipped: no matching board id", file=sys.stderr)
                continue
            await _build_one_project(config, helio, item, dashboard_id)
            print(f"· project '{name}' board refreshed", file=sys.stderr)
        except Exception as e:
            print(f"· project '{name}' skipped: {type(e).__name__}: {e}", file=sys.stderr)


async def _build_one_project(config: dict, helio: HelioClient, item: dict, dashboard_id: str) -> None:
    pcfg = config.get("projects", {})
    lookback_days = int(pcfg.get("lookback_days", 90))
    narrative_days = int(pcfg.get("narrative_days", 7))
    top_n = int(pcfg.get("backlog_top_n", 5))
    team = item["linear_team"]
    repo_path = item["repo_path"]
    prefix = f"news-proj-{_slug(item['name'])}"

    completed = linear.fetch_completed(team, lookback_days)
    open_tickets = linear.fetch_open(team)
    if completed is None or open_tickets is None:
        raise RuntimeError("LINEAR_API_KEY not set")

    now = datetime.now(timezone.utc)
    completed_src = await helio.create_csv_source(
        f"{prefix}-src-completed", metrics.completed_csv(completed))
    open_src = await helio.create_csv_source(
        f"{prefix}-src-open", metrics.open_csv(open_tickets, now))

    # velocity trend
    velocity_type = await helio.build_shape_pipeline(
        completed_src, prefix, "velocity", "time-series",
        {"timeField": "completedAt", "granularity": "week",
         "measures": [{"fn": "count", "field": "id", "alias": "ticketsCompleted"}]},
        output_kind="chart")
    velocity_panel_id = await helio.bind_new_panel(
        dashboard_id, "Velocity", "chart", velocity_type,
        {"xAxis": "completedAt", "yAxis": "ticketsCompleted"},
        config=_velocity_config(len(completed), lookback_days), chart_type="bar")

    # avg cycle time — helio does the date arithmetic (seconds_between) and the
    # metric renders it with the duration format ("3d 4h"). Unstarted tickets
    # have a blank startedAt → null → skipped by avg.
    cycle_type = await helio.build_steps_pipeline(
        completed_src, prefix, "cycletime",
        [{"type": "compute", "config": {
            "column": "cycleSeconds", "type": "number",
            "expression": "seconds_between($completedAt, $startedAt)"}},
         {"type": "aggregate", "config": {"groupBy": [], "aggregations": [
             {"alias": "avgCycleSeconds", "field": "cycleSeconds", "fn": "avg"}]}}],
        output_kind="metric")
    cycle_time_panel_id = await helio.bind_new_panel(
        dashboard_id, "Avg Cycle Time", "metric", cycle_type, {"value": "avgCycleSeconds"},
        config={"format": "duration"})

    # open bugs / open tickets / throughput — persistent history views over the
    # project's daily pulse log (news.logs), so they carry a sparkline, a
    # "vs 7d" delta and a trend that survives the daily cleanup.
    # Fail-soft: a history problem drops these three panels, not the board.
    pulse = logs.pulse_log(_slug(item["name"]))
    today = now.date()
    pulse_panels: dict[str, str] = {}
    try:
        pulse_outputs = await timeseries.ensure_log(
            helio, pulse, [logs.pulse_row(today, completed, open_tickets)], today,
            backfill=lambda: logs.pulse_backfill(today, completed, lookback_days))
        pulse_panels = {b["title"]: b["id"] for b in
                        await timeseries.place_views(helio, dashboard_id, pulse, pulse_outputs)}
    except Exception as e:
        print(f"· project '{item['name']}' history views skipped: {type(e).__name__}: {e}",
              file=sys.stderr)

    # oldest open tickets
    oldest_type = await helio.build_shape_pipeline(
        open_src, prefix, "oldest", "top-n",
        {"measure": "ageDays", "direction": "desc", "n": top_n},
        output_kind="table")
    oldest_panel_id = await helio.bind_new_panel(
        dashboard_id, "Oldest Open Tickets", "table", oldest_type, {"columns": "title,ageDays"},
        config={"conditionalFormats": OLDEST_TONES})

    # narrative
    commits = gitlog.fetch_recent_subjects(repo_path, narrative_days)
    narrative_titles = [
        c["title"] for c in completed
        if metrics.age_days(c.get("completedAt"), now) is not None
        and metrics.age_days(c.get("completedAt"), now) <= narrative_days
    ]
    oc = config.get("ollama", {})
    models = config.get("models", {})
    effort = config.get("reasoning", {})
    ollama = Ollama(oc.get("host", "http://localhost:11434"),
                    oc.get("timeout_seconds", 180), oc.get("num_ctx"))
    # Isolated from the 4 pipeline-bound panels above: if the narrative pass
    # fails (ollama down, network issue, etc.) after they've already been
    # created, fall back to quiet-period text rather than raising and leaving
    # those panels un-laid-out (the outer except in build_project_boards would
    # otherwise catch this, log "skipped", and never reach set_layout below).
    try:
        summary = narrative.project_summary_pass(
            ollama, models.get("projects_summary", "gpt-oss:latest"), item["name"],
            narrative_titles, commits, effort.get("projects_summary"))
    except Exception:
        summary = ""
    narrative_panel_id = await helio.add_text_panel(
        dashboard_id, "What Shipped",
        summary or "_Quiet period — nothing shipped._")

    # Optional backend memory-alerts row (only for items with a `memory:`
    # block). Built after the core panels and isolated in its own
    # try/except inside _build_memory_section, so a Cloud Monitoring problem
    # can never cost the board its Linear panels.
    memory_panels = await _build_memory_section(helio, item, dashboard_id, prefix)
    mem_h = 7 if memory_panels else 0

    # Fixed layout — project-pulse always builds the same panels in a known,
    # fixed role (unlike the news pipeline's variable per-story panel set), so
    # a static 12-column grid needs no model sizing pass. Narrative spans the
    # top as a header row; memory alerts (when configured) sit right under it,
    # since a spike is the one thing on this board that can need action;
    # velocity takes the left column below; the two metrics sit side by side
    # top-right; oldest-open spans beneath them at the same combined width;
    # throughput and open tickets share the bottom row. Verified no overlaps
    # by hand.
    top = 5 + mem_h
    items = [{"panelId": narrative_panel_id, "x": 0, "y": 0, "w": 12, "h": 5}]
    if len(memory_panels) == 2:
        items += [{"panelId": memory_panels[0], "x": 0, "y": 5, "w": 6, "h": mem_h},
                  {"panelId": memory_panels[1], "x": 6, "y": 5, "w": 6, "h": mem_h}]
    elif memory_panels:
        items.append({"panelId": memory_panels[0], "x": 0, "y": 5, "w": 12, "h": mem_h})
    items += [
        {"panelId": velocity_panel_id, "x": 0, "y": top, "w": 6, "h": 9},
        {"panelId": cycle_time_panel_id, "x": 6, "y": top, "w": 3, "h": 4},
        {"panelId": pulse_panels.get("Open Bugs"), "x": 9, "y": top, "w": 3, "h": 4},
        {"panelId": oldest_panel_id, "x": 6, "y": top + 4, "w": 6, "h": 6},
        {"panelId": pulse_panels.get("Throughput (7-day rolling)"), "x": 0, "y": top + 10, "w": 9, "h": 8},
        {"panelId": pulse_panels.get("Open Tickets"), "x": 9, "y": top + 10, "w": 3, "h": 8},
    ]
    items = [i for i in items if i["panelId"]]
    await helio.set_layout(dashboard_id, items)


async def _build_memory_section(helio: HelioClient, item: dict, dashboard_id: str,
                                prefix: str) -> list[str]:
    """Backend memory alerts: a markdown list of recent spikes over the alert
    threshold (when, how high, how long) plus a daily-peak chart. Returns the
    panel ids it created ([] when the item has no `memory:` block). Never
    raises: a failure becomes a one-line markdown panel saying so, because a
    silently missing section would read as "no spikes"."""
    mcfg = item.get("memory")
    if not mcfg:
        return []
    title = "Backend Memory Alerts"
    gcp_project = mcfg["gcp_project"]
    service = mcfg["service"]
    threshold = float(mcfg.get("threshold", 0.9))
    lookback_days = int(mcfg.get("lookback_days", 14))
    alignment = int(mcfg.get("alignment_seconds", 300))
    console_url = f"https://console.cloud.google.com/monitoring/alerting?project={gcp_project}"
    try:
        points = gcp_monitoring.fetch_memory_utilization(
            gcp_project, service, lookback_days, alignment)
    except Exception as e:
        print(f"· memory alerts for '{item.get('name')}' failed: {type(e).__name__}: {e}",
              file=sys.stderr)
        return [await helio.add_text_panel(
            dashboard_id, title,
            f"_Couldn't read backend memory from Cloud Monitoring this morning "
            f"({type(e).__name__}). Check the news.service log._")]
    if points is None:
        return [await helio.add_text_panel(
            dashboard_id, title,
            "_Memory alerts need Google Cloud access on the machine that runs "
            "helio-news. See \"Backend memory alerts\" in the README._")]

    spikes = memory.find_spikes(points, threshold, alignment,
                                int(mcfg.get("merge_gap_minutes", 10)),
                                int(mcfg.get("min_minutes", 0)))
    list_panel = await helio.add_text_panel(dashboard_id, title, memory.spikes_markdown(
        spikes, threshold=threshold, lookback_days=lookback_days, console_url=console_url,
        tz_name=mcfg.get("timezone", "America/Los_Angeles"),
        max_items=int(mcfg.get("max_items", 8))))
    if not points:
        return [list_panel]
    try:
        src = await helio.create_csv_source(f"{prefix}-src-memory", memory.memory_csv(points))
        peak_type = await helio.build_shape_pipeline(
            src, prefix, "memorypeak", "time-series",
            {"timeField": "sampledAt", "granularity": "day",
             "measures": [{"fn": "max", "field": "memoryPct", "alias": "peakMemoryPct"}]},
            output_kind="chart")
        chart_panel = await helio.bind_new_panel(
            dashboard_id, "Backend Memory, Daily Peak (%)", "chart", peak_type,
            {"xAxis": "sampledAt", "yAxis": "peakMemoryPct"}, chart_type="line")
    except Exception as e:
        # The list already says what matters; lose only the chart.
        print(f"· memory chart for '{item.get('name')}' skipped: {type(e).__name__}: {e}",
              file=sys.stderr)
        return [list_panel]
    return [list_panel, chart_panel]
