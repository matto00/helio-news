"""Every Output config helio-news sends must pass helio's per-kind key check.

HEL-1313 (helio v0.9.x) rejects an Output create/PATCH carrying any config key
outside the kind's known set with a 400 — and one rejected create_pipeline
aborts the whole daily run after cleanup has already emptied every board.
KNOWN_KEYS mirrors `OutputConfigValidation.KnownKeys` in the helio backend
(backend/src/main/scala/com/helio/services/pipelines/OutputConfigValidation.scala);
update it when helio's set changes.
"""

import pytest

from news.enrichers import SourceData, T_STR, T_INT, coverage, facts, history
from news.helio_client import _output_config

_SHARED = {"fieldMapping", "compare", "historyPayloads"}
KNOWN_KEYS = {
    "chart": _SHARED | {"chartType", "aggregation", "chartOptions", "annotation",
                        "referenceLines", "referenceBands"},
    "metric": _SHARED | {"aggregation", "label", "unit", "format", "conditionalFormats"},
    "table": _SHARED | {"columnOrder", "columnFormats", "columnSort", "columnFilters",
                        "pinnedColumns", "conditionalFormats"},
    "collection": _SHARED | {"layout", "format", "conditionalFormats"},
    "timeline": _SHARED | {"sort"},
    "markdown": _SHARED | {"content"},
}


def _sent_config(sd: SourceData) -> dict:
    return _output_config(sd.panel_type, sd.mapping, sd.panel_config())


def _assert_known(sd: SourceData) -> None:
    unknown = set(_sent_config(sd)) - KNOWN_KEYS[sd.panel_type]
    assert not unknown, f"{sd.panel_type} Output would 400 on {sorted(unknown)}"


class _Article:
    def __init__(self, source):
        self.source = source


class _Story:
    slug = "s"
    _facts = [{"label": "Deaths", "value": "12"}, {"label": "Cost", "value": "$4bn"}]
    _articles = [_Article("BBC"), _Article("AP"), _Article("Reuters")]


class _Panel:
    def __init__(self, type_):
        self.type = type_


def test_facts_collection_sends_no_basetype():
    sd = facts.build("numbers", _Panel("collection"), _Story())
    assert sd.panel_type == "collection"
    _assert_known(sd)
    assert _sent_config(sd)["layout"] == "grid"


def test_coverage_table_sends_no_density():
    sd = coverage.build("sources", _Panel("table"), _Story())
    assert sd.panel_type == "table"
    _assert_known(sd)
    assert _sent_config(sd)["columnOrder"] == ["outlet", "articles"]


@pytest.mark.parametrize("sd", [
    SourceData(key="k", columns=[{"name": "a", "type": T_STR}], rows=[["x"]],
               mapping={"columns": "a"}, panel_type="table", column_order=["a"]),
    SourceData(key="k", columns=[{"name": "a", "type": T_STR}, {"name": "n", "type": T_INT}],
               rows=[["x", 1]], mapping={"xAxis": "a", "yAxis": "n"}, panel_type="chart",
               chart_type="bar", chart_options={"orientation": "horizontal"},
               annotation="Source: x"),
    SourceData(key="k", columns=[{"name": "n", "type": T_INT}], rows=[[1]],
               mapping={"value": "n"}, panel_type="metric"),
])
def test_every_panel_kind_sends_only_known_keys(sd):
    _assert_known(sd)


def test_history_timeline_table_sends_only_known_keys():
    # history.build needs a verified multi-day record; exercise its table shape
    # through SourceData directly with the same display options it sets.
    sd = SourceData(key="h", columns=[{"name": "date", "type": T_STR}], rows=[["d"]],
                    mapping={"columns": "date"}, panel_type="table", column_order=["date"])
    _assert_known(sd)
    assert hasattr(history, "build")
