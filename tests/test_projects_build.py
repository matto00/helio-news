import asyncio
from unittest.mock import patch

import pytest

from news.projects import build


@pytest.fixture(autouse=True)
def _fake_history_views(monkeypatch):
    """The pulse log's persistent views are news.timeseries' job (tested in
    test_timeseries); here they just hand back one placed panel per view."""
    async def ensure_log(helio, log, rows, day, backfill=None):
        helio.pulse_rows.append(rows)
        return {v.key: f"out-{log.key}-{v.key}" for v in log.views}

    async def place_views(helio, dashboard_id, log, outputs):
        out = []
        for v in log.views:
            pid = f"panel-hist-{dashboard_id}-{v.key}"
            helio.history_panels.append((dashboard_id, v.title, pid))
            out.append({"id": pid, "kind": v.kind, "title": v.title})
        return out

    monkeypatch.setattr(build.timeseries, "ensure_log", ensure_log)
    monkeypatch.setattr(build.timeseries, "place_views", place_views)


def _config():
    return {
        "projects": {
            "enabled": True, "lookback_days": 90, "narrative_days": 7, "backlog_top_n": 5,
            "items": [
                {"name": "Helio", "linear_team": "Helio Platform", "repo_path": "/repo/helio"},
                {"name": "Concertino", "linear_team": "Concertino", "repo_path": "/repo/concertino"},
            ],
        },
        "models": {"projects_summary": "gpt-oss:latest"},
        "reasoning": {"projects_summary": "medium"},
        "ollama": {},
    }


class _FakeHelio:
    def __init__(self):
        self.csv_sources_created = []
        self.shape_pipelines_built = []
        self.steps_pipelines_built = []
        self.panels_bound = []
        self.text_panels_added = []
        self.layouts_set = []
        self.configs = {}
        self.pulse_rows = []
        self.history_panels = []

    async def create_csv_source(self, name, content):
        self.csv_sources_created.append((name, content))
        return f"src-{len(self.csv_sources_created)}"

    async def build_shape_pipeline(self, source_id, prefix, key, shape_id, params, *,
                                   output_kind="table"):
        self.shape_pipelines_built.append((source_id, prefix, key, shape_id, params, output_kind))
        return f"output-shape-{len(self.shape_pipelines_built)}"

    async def build_steps_pipeline(self, source_id, prefix, key, steps, *, output_kind="table"):
        self.steps_pipelines_built.append((source_id, prefix, key, steps, output_kind))
        return f"output-steps-{len(self.steps_pipelines_built)}"

    async def bind_new_panel(self, dashboard_id, title, panel_type, output_type_id, mapping,
                             *, config=None, chart_type=None):
        panel_id = f"panel-{len(self.panels_bound) + 1}"
        self.panels_bound.append((dashboard_id, title, panel_type, output_type_id, mapping, chart_type, panel_id))
        self.configs[title] = config
        return panel_id

    async def add_text_panel(self, dashboard_id, title, content, markdown=True):
        panel_id = f"panel-text-{len(self.text_panels_added) + 1}"
        self.text_panels_added.append((dashboard_id, title, content, panel_id))
        return panel_id

    async def set_layout(self, dashboard_id, items):
        self.layouts_set.append((dashboard_id, items))


_COMPLETED = [{"identifier": "HEL-1", "title": "Ship the thing", "priority": 2,
              "createdAt": "2026-08-01T00:00:00.000Z", "startedAt": "2026-08-01T00:00:00.000Z",
              "completedAt": "2026-08-03T00:00:00.000Z", "labels": {"nodes": []}}]
_OPEN = [{"identifier": "HEL-2", "title": "Old bug", "priority": 1,
         "createdAt": "2026-08-01T00:00:00.000Z", "labels": {"nodes": [{"name": "Bug"}]}}]


def test_build_project_boards_builds_seven_panels_per_project():
    helio = _FakeHelio()
    board_ids = {"Helio": "dash-helio", "Concertino": "dash-concertino"}

    with patch("news.projects.build.linear.fetch_completed", return_value=_COMPLETED), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=["HEL-1 Ship the thing"]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value="Shipped one thing."):
        asyncio.run(build.build_project_boards(_config(), helio, board_ids))

    # 2 CSV sources (completed + open) per project x 2 projects
    assert len(helio.csv_sources_created) == 4
    # velocity (shape) + oldest open (shape) = 2 shape pipelines per project
    assert len(helio.shape_pipelines_built) == 4
    # avg cycle time = 1 steps pipeline per project
    assert len(helio.steps_pipelines_built) == 2
    # 3 freshly-built panels (velocity, avg cycle time, oldest open) + 3
    # persistent pulse views (open bugs, open tickets, throughput) + 1
    # narrative = 7 per project, x2 projects
    assert len(helio.panels_bound) == 6
    assert len(helio.history_panels) == 6
    assert len(helio.text_panels_added) == 2
    # one pulse row per project per run
    assert [len(r) for r in helio.pulse_rows] == [1, 1]

    # Source names must match the news-proj-<slug>-src-<key> pattern
    # cleanup_news_resources() sweeps on — a naming typo here would silently
    # orphan resources forever with no error.
    assert [n for n, _ in helio.csv_sources_created][:2] == [
        "news-proj-helio-src-completed", "news-proj-helio-src-open"]
    assert [n for n, _ in helio.csv_sources_created][2:] == [
        "news-proj-concertino-src-completed", "news-proj-concertino-src-open"]

    # The prefix reaching build_shape_pipeline (and, by construction, the
    # pipeline/output-DataType names built from it) must carry the same slug.
    helio_prefixes = {p for _, p, *_ in helio.shape_pipelines_built[:2]}
    assert helio_prefixes == {"news-proj-helio"}
    concertino_prefixes = {p for _, p, *_ in helio.shape_pipelines_built[2:]}
    assert concertino_prefixes == {"news-proj-concertino"}

    # Each project gets exactly one set_layout call positioning all 5 of its
    # own panels (no undefined x/y/w/h in production). The layout's panelIds
    # must be exactly the ids bind_new_panel/add_text_panel actually returned
    # for that project — not some other project's, not fewer than all 5.
    assert len(helio.layouts_set) == 2

    def _expected_panel_ids(dashboard_id):
        bound = {t[-1] for t in helio.panels_bound if t[0] == dashboard_id}
        text = {t[-1] for t in helio.text_panels_added if t[0] == dashboard_id}
        hist = {t[-1] for t in helio.history_panels if t[0] == dashboard_id}
        return bound | text | hist

    for dashboard_id, items in helio.layouts_set:
        assert len(items) == 7
        layout_panel_ids = {item["panelId"] for item in items}
        assert layout_panel_ids == _expected_panel_ids(dashboard_id)
        # every item carries real grid coordinates, not None placeholders
        for item in items:
            assert all(isinstance(item[k], int) for k in ("x", "y", "w", "h"))


def test_project_panels_use_v09_display_config():
    helio = _FakeHelio()
    config = _config()
    config["projects"]["items"] = config["projects"]["items"][:1]
    completed = _COMPLETED * 26          # 26 tickets over 90 days ≈ 2.0 / week

    with patch("news.projects.build.linear.fetch_completed", return_value=completed), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value=""):
        asyncio.run(build.build_project_boards(config, helio, {"Helio": "dash-helio"}))

    assert helio.configs["Velocity"] == {
        "referenceLines": [{"value": 2.0, "label": "90d avg"}]}
    assert helio.configs["Avg Cycle Time"] == {"format": "duration"}
    tones = helio.configs["Oldest Open Tickets"]["conditionalFormats"]
    assert [t["tone"] for t in tones] == ["error", "warning"]   # strictest first
    cycle_steps = next(st for _, _, key, st, _ in helio.steps_pipelines_built
                       if key == "cycletime")
    assert cycle_steps[0]["config"]["expression"] == "seconds_between($completedAt, $startedAt)"


def test_build_project_boards_skips_disabled():
    helio = _FakeHelio()
    config = _config()
    config["projects"]["enabled"] = False

    asyncio.run(build.build_project_boards(config, helio, {"Helio": "dash-helio"}))

    assert helio.csv_sources_created == []


def test_build_project_boards_skips_one_project_on_fetch_failure_not_the_other():
    helio = _FakeHelio()
    board_ids = {"Helio": "dash-helio", "Concertino": "dash-concertino"}

    def fetch_completed(team, lookback):
        if team == "Helio Platform":
            raise RuntimeError("Linear API error: boom")
        return _COMPLETED

    with patch("news.projects.build.linear.fetch_completed", side_effect=fetch_completed), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value=""):
        asyncio.run(build.build_project_boards(_config(), helio, board_ids))

    # Concertino (the second project) still built its 5 panels despite Helio's failure
    assert len(helio.text_panels_added) == 1
    assert helio.text_panels_added[0][0] == "dash-concertino"
    # ...and got its own layout call; Helio never reached set_layout at all
    assert len(helio.layouts_set) == 1
    assert helio.layouts_set[0][0] == "dash-concertino"


def test_build_project_boards_logs_exception_type_not_just_message(capsys):
    """A bare exception message (e.g. a KeyError's repr, just 'title') is
    indistinguishable from a real infra failure in an unattended daily log —
    the type name must be included."""
    helio = _FakeHelio()
    board_ids = {"Helio": "dash-helio", "Concertino": "dash-concertino"}

    def fetch_completed(team, lookback):
        if team == "Helio Platform":
            raise RuntimeError("boom")
        return _COMPLETED

    with patch("news.projects.build.linear.fetch_completed", side_effect=fetch_completed), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value=""):
        asyncio.run(build.build_project_boards(_config(), helio, board_ids))

    err = capsys.readouterr().err
    assert "RuntimeError: boom" in err


def test_build_project_boards_missing_board_id_logs_and_continues(capsys):
    """A project with no matching board id (e.g. it fell out of all_boards
    because its config entry had no 'name') must be skipped with a clear
    diagnostic, not a silent continue — and must not abort the other project."""
    helio = _FakeHelio()
    board_ids = {"Concertino": "dash-concertino"}  # "Helio" missing on purpose

    with patch("news.projects.build.linear.fetch_completed", return_value=_COMPLETED), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value=""):
        asyncio.run(build.build_project_boards(_config(), helio, board_ids))

    err = capsys.readouterr().err
    assert "project 'Helio' skipped: no matching board id" in err
    # Concertino still built despite Helio having no board id
    assert len(helio.text_panels_added) == 1
    assert helio.text_panels_added[0][0] == "dash-concertino"
    assert len(helio.layouts_set) == 1


def test_narrative_failure_falls_back_to_quiet_text_not_a_skipped_board():
    """If the narrative model pass raises after the 4 pipeline-bound panels
    already exist, the project must still finish (fallback text, set_layout
    called with all 5 panels) rather than being caught by the outer
    except and left with orphaned, never-laid-out panels."""
    helio = _FakeHelio()
    board_ids = {"Helio": "dash-helio"}
    config = _config()
    config["projects"]["items"] = config["projects"]["items"][:1]  # just Helio

    with patch("news.projects.build.linear.fetch_completed", return_value=_COMPLETED), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass",
               side_effect=RuntimeError("ollama down")):
        asyncio.run(build.build_project_boards(config, helio, board_ids))

    # narrative panel got the quiet-period fallback text, not left uncreated
    assert len(helio.text_panels_added) == 1
    assert helio.text_panels_added[0][2] == "_Quiet period — nothing shipped._"
    # and the board still got a full 5-panel layout, not abandoned mid-build
    assert len(helio.layouts_set) == 1
    assert len(helio.layouts_set[0][1]) == 7

# ── backend memory alerts row ────────────────────────────────────────────────

from datetime import datetime, timedelta, timezone


def _memory_config():
    config = _config()
    config["projects"]["items"] = [dict(config["projects"]["items"][0], memory={
        "gcp_project": "helio-493120", "service": "helio-backend", "threshold": 0.9,
        "lookback_days": 14, "alignment_seconds": 300})]
    return config


def _run_with_memory(points=None, error=None):
    helio = _FakeHelio()
    fetch = patch("news.projects.build.gcp_monitoring.fetch_memory_utilization",
                  side_effect=error, return_value=points)
    with patch("news.projects.build.linear.fetch_completed", return_value=_COMPLETED), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value="x"), \
         fetch:
        asyncio.run(build.build_project_boards(_memory_config(), helio, {"Helio": "dash-helio"}))
    return helio


def _no_overlaps(items):
    cells = set()
    for it in items:
        assert it["x"] + it["w"] <= 12
        for x in range(it["x"], it["x"] + it["w"]):
            for y in range(it["y"], it["y"] + it["h"]):
                assert (x, y) not in cells, f"overlap at {(x, y)}"
                cells.add((x, y))


def test_memory_row_list_and_chart_placed_under_narrative():
    t0 = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
    points = [(t0 + timedelta(minutes=5 * i), v) for i, v in enumerate([0.8, 0.93, 0.95, 0.8])]
    helio = _run_with_memory(points=points)

    memory_text = [t for t in helio.text_panels_added if t[1] == "Backend Memory Alerts"]
    assert len(memory_text) == 1
    assert "**1 spike over 90%**" in memory_text[0][2]
    assert "news-proj-helio-src-memory" in [n for n, _ in helio.csv_sources_created]
    chart = [b for b in helio.panels_bound if b[1] == "Backend Memory, Daily Peak (%)"]
    assert len(chart) == 1 and chart[0][5] == "line"
    _, items = helio.layouts_set[0]
    assert len(items) == 9  # 7 core panels + memory list + chart
    _no_overlaps(items)
    by_id = {it["panelId"]: it for it in items}
    assert by_id[memory_text[0][3]]["y"] == 5


def test_memory_row_without_credentials_is_a_note_not_a_failure():
    helio = _run_with_memory(points=None)
    note = [t for t in helio.text_panels_added if t[1] == "Backend Memory Alerts"]
    assert len(note) == 1 and "Google Cloud access" in note[0][2]
    _, items = helio.layouts_set[0]
    assert len(items) == 8  # 7 core panels + memory note
    _no_overlaps(items)


def test_memory_fetch_error_keeps_rest_of_board():
    helio = _run_with_memory(error=RuntimeError("403"))
    note = [t for t in helio.text_panels_added if t[1] == "Backend Memory Alerts"]
    assert "Couldn't read backend memory" in note[0][2]
    assert len(helio.panels_bound) == 3  # the bound Linear panels still built
    _no_overlaps(helio.layouts_set[0][1])


def test_no_memory_block_means_no_memory_row():
    helio = _FakeHelio()
    with patch("news.projects.build.linear.fetch_completed", return_value=_COMPLETED), \
         patch("news.projects.build.linear.fetch_open", return_value=_OPEN), \
         patch("news.projects.build.gitlog.fetch_recent_subjects", return_value=[]), \
         patch("news.projects.build.narrative.project_summary_pass", return_value="x"), \
         patch("news.projects.build.gcp_monitoring.fetch_memory_utilization") as fetch:
        asyncio.run(build.build_project_boards(_config(), helio, {"Helio": "dash-helio"}))
    fetch.assert_not_called()
    _no_overlaps(helio.layouts_set[0][1])
