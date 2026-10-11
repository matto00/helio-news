import asyncio
from datetime import date
from types import SimpleNamespace

from news import logs, timeseries
from news.timeseries import Log, View, merge_rows
from tests.test_output_config_keys import KNOWN_KEYS

DAY = date(2026, 10, 11)


# ── merge_rows ───────────────────────────────────────────────────────────────

def test_new_day_is_a_pure_append():
    existing = [["2026-10-10", 1]]
    rows, append_only = merge_rows(existing, [["2026-10-11", 2]], DAY, keep_days=30)
    assert rows == [["2026-10-10", 1], ["2026-10-11", 2]]
    assert append_only


def test_same_day_rerun_replaces_that_days_rows():
    existing = [["2026-10-10", 1], ["2026-10-11", 9], ["2026-10-11", 8]]
    rows, append_only = merge_rows(existing, [["2026-10-11", 2]], DAY, keep_days=30)
    assert rows == [["2026-10-10", 1], ["2026-10-11", 2]]
    assert not append_only


def test_rows_older_than_the_window_age_out():
    existing = [["2026-10-01", 1], ["2026-10-02", 1], ["2026-10-10", 1]]
    rows, append_only = merge_rows(existing, [["2026-10-11", 2]], DAY, keep_days=10)
    assert [r[0] for r in rows] == ["2026-10-02", "2026-10-10", "2026-10-11"]
    assert not append_only


def test_never_exceeds_helios_500_row_cap():
    existing = [["2026-10-10", i] for i in range(500)]
    rows, append_only = merge_rows(existing, [["2026-10-11", 0]], DAY, keep_days=30)
    assert len(rows) == 500 and rows[-1] == ["2026-10-11", 0]
    assert not append_only


# ── ensure_log against a fake helio ──────────────────────────────────────────

class _Helio:
    def __init__(self, sources=(), outputs=(), rows=()):
        self.sources, self.outputs = list(sources), list(outputs)
        self.rows = [{"data": r} for r in rows]
        self.calls = []
        self.last_run = {}

    async def call(self, tool, args=None):
        self.calls.append((tool, args))
        if tool == "list_data_sources":
            return self.sources
        if tool == "list_outputs":
            return {"items": self.outputs}
        if tool == "create_data_source":
            return {"id": "src-new"}
        if tool == "create_pipeline":
            return {"id": f"pipe-{args['name']}", "outputs": [{"id": f"out-{args['name']}"}]}
        if tool == "get_dataset_rows":
            return {"rows": self.rows, "total": len(self.rows)}
        if tool in ("append_dataset_rows", "replace_dataset_rows"):
            return {"rows": [], "deniedPipelines": [], "updatedAt": "2026-10-11T21:00:00Z"}
        if tool == "get_pipeline":
            return {"lastRunAt": self.last_run.get(args["pipelineId"], "2026-10-11T21:00:05Z")}
        return {}

    def tools(self):
        return [t for t, _ in self.calls]


_LOG = Log(key="t", columns=[{"name": "date", "type": "string"}], keep_days=30,
           views=[View(key="v", title="V", kind="metric", config={"fieldMapping": {"value": "n"}})])


def test_first_run_creates_backfilled_log_and_runs_the_new_view():
    helio = _Helio()
    outputs = asyncio.run(timeseries.ensure_log(
        helio, _LOG, [["2026-10-11", 3]], DAY,
        backfill=lambda: [["2026-10-09", 1], ["2026-10-11", 99]]))

    create = dict(helio.calls)["create_data_source"]
    assert create["name"] == "newshist-src-t"
    # today's stale backfill row is dropped; today's real row is appended after
    assert create["rows"] == [["2026-10-09", 1]]
    assert outputs == {"v": "out-newshist-pipe-t-v"}
    assert "run_pipeline" in helio.tools()


def test_existing_log_reuses_view_and_appends():
    helio = _Helio(sources=[{"id": "src-1", "name": "newshist-src-t"}],
                   outputs=[{"id": "o-1", "name": "newshist_out_t_v", "pipelineId": "p-1"}],
                   rows=[["2026-10-10", 1]])
    outputs = asyncio.run(timeseries.ensure_log(helio, _LOG, [["2026-10-11", 3]], DAY))

    assert outputs == {"v": "o-1"}
    tools = helio.tools()
    assert "create_data_source" not in tools and "create_pipeline" not in tools
    assert ("append_dataset_rows", {"dataSourceId": "src-1", "rows": [["2026-10-11", 3]]}) \
        in helio.calls
    assert "run_pipeline" not in tools     # the write's auto-run covers it


def test_nothing_to_write_makes_no_write():
    helio = _Helio(sources=[{"id": "src-1", "name": "newshist-src-t"}],
                   outputs=[{"id": "o-1", "name": "newshist_out_t_v", "pipelineId": "p-1"}],
                   rows=[["2026-10-10", 1]])
    asyncio.run(timeseries.ensure_log(helio, _LOG, [], DAY))
    assert not {"append_dataset_rows", "replace_dataset_rows"} & set(helio.tools())


def test_history_names_never_match_the_daily_cleanup():
    for log in (logs.SHAPE, logs.runs_log(7), logs.pulse_log("helio")):
        assert not log.source_name.startswith("news-")
        for v in log.views:
            assert not log.pipeline_name(v).startswith("news-")
            assert not log.output_name(v).startswith("news_out_")


def test_every_view_config_passes_helios_key_check():
    for log in (logs.SHAPE, logs.runs_log(7), logs.pulse_log("helio")):
        for v in log.views:
            unknown = set(v.config) - KNOWN_KEYS[v.kind]
            assert not unknown, f"{log.key}/{v.key}: {sorted(unknown)}"


# ── row builders / backfills ─────────────────────────────────────────────────

def test_shape_rows_count_stories_per_domain_and_sentiment():
    stories = [SimpleNamespace(domain="tech", sentiment="good"),
               SimpleNamespace(domain="tech", sentiment="good"),
               SimpleNamespace(domain="politics", sentiment="bad")]
    assert logs.shape_rows(DAY, stories) == [
        ["2026-10-11", "politics", "bad", 1], ["2026-10-11", "tech", "good", 2]]


_JOURNAL = """\
2026-10-10T07:00:04-07:00 archlinux systemd[1]: Starting helio-news daily aggregation → helio dashboard...
2026-10-10T07:00:15-07:00 archlinux python[1]: · fetched 374 fresh articles
2026-10-10T07:22:55-07:00 archlinux python[1]: · gemma produced 10 stories
2026-10-10T07:27:43-07:00 archlinux systemd[1]: Failed to start helio-news daily aggregation → helio dashboard.
2026-10-11T07:00:00-07:00 archlinux systemd[1]: Starting helio-news daily aggregation → helio dashboard...
2026-10-11T07:00:07-07:00 archlinux python[2]: · fetched 312 fresh articles
2026-10-11T07:20:39-07:00 archlinux systemd[1]: news.service: Deactivated successfully.
"""


def test_runs_backfill_parses_the_journal():
    rows = logs.runs_backfill(_JOURNAL)
    assert rows[0][:3] == ["2026-10-10", "failed", 1659]
    assert rows[0][4:6] == [374, 10]
    assert rows[1][:2] == ["2026-10-11", "ok"] and rows[1][4] == 312


def test_pulse_row_counts_yesterdays_completions_and_open_bugs():
    completed = [{"completedAt": "2026-10-10T12:00:00.000Z"},
                 {"completedAt": "2026-10-09T12:00:00.000Z"}]
    open_t = [{"labels": {"nodes": [{"name": "Bug"}]}}, {"labels": {"nodes": []}}]
    assert logs.pulse_row(DAY, completed, open_t) == ["2026-10-11", 2, 1, 1]


def test_pulse_backfill_leaves_open_counts_null():
    completed = [{"completedAt": "2026-10-09T12:00:00.000Z"}]
    rows = logs.pulse_backfill(DAY, completed, lookback_days=3)
    assert rows == [["2026-10-08", None, None, 0], ["2026-10-09", None, None, 0],
                    ["2026-10-10", None, None, 1]]


def test_source_lookup_pages_past_the_first_page():
    class _Paged(_Helio):
        async def call(self, tool, args=None):
            if tool == "list_data_sources":
                self.calls.append((tool, args))
                everything = [{"id": f"s{i}", "name": f"other-{i}"} for i in range(250)] + \
                             [{"id": "src-1", "name": "newshist-src-t"}]
                off = args["offset"]
                return {"items": everything[off:off + 200], "total": len(everything)}
            return await super().call(tool, args)

    helio = _Paged(outputs=[{"id": "o-1", "name": "newshist_out_t_v"}], rows=[["2026-10-10", 1]])
    asyncio.run(timeseries.ensure_log(helio, _LOG, [["2026-10-11", 3]], DAY))
    assert "create_data_source" not in helio.tools()


def test_a_view_whose_auto_run_was_dropped_is_run_explicitly(monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(timeseries.asyncio, "sleep", no_sleep)
    two = Log(key="t", columns=_LOG.columns, keep_days=30, views=[
        View(key="a", title="A", kind="metric", config={}),
        View(key="b", title="B", kind="metric", config={})])
    helio = _Helio(sources=[{"id": "src-1", "name": "newshist-src-t"}],
                   outputs=[{"id": "o-a", "name": "newshist_out_t_a", "pipelineId": "p-a"},
                            {"id": "o-b", "name": "newshist_out_t_b", "pipelineId": "p-b"}],
                   rows=[["2026-10-10", 1]])
    helio.last_run["p-b"] = "2026-10-11T20:55:00Z"     # before the write: missed
    asyncio.run(timeseries.ensure_log(helio, two, [["2026-10-11", 3]], DAY))
    runs = [a["pipelineId"] for t, a in helio.calls if t == "run_pipeline"]
    assert runs == ["p-b"]
