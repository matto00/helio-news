from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from news.providers import gcp_monitoring

NOW = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


def test_returns_none_without_credentials():
    with patch.object(gcp_monitoring, "access_token", return_value=None), \
         patch.object(gcp_monitoring.requests, "get") as get:
        assert gcp_monitoring.fetch_memory_utilization("p", "svc", 14, now=NOW) is None
        get.assert_not_called()


def test_parses_pages_merges_series_oldest_first():
    page1 = {"timeSeries": [{"points": [
        {"interval": {"endTime": "2026-12-03T20:10:00Z"}, "value": {"doubleValue": 0.93}},
        {"interval": {"endTime": "2026-12-03T20:05:00Z"}, "value": {"doubleValue": 0.8}},
    ]}], "nextPageToken": "t2"}
    page2 = {"timeSeries": [{"points": [
        {"interval": {"endTime": "2026-12-03T20:10:00.000Z"}, "value": {"doubleValue": 0.95}},
    ]}]}
    with patch.object(gcp_monitoring, "access_token", return_value="tok"), \
         patch.object(gcp_monitoring.requests, "get", side_effect=[_resp(page1), _resp(page2)]) as get:
        pts = gcp_monitoring.fetch_memory_utilization("helio-493120", "helio-backend", 14, now=NOW)

    assert pts == [
        (datetime(2026, 12, 3, 20, 5, tzinfo=timezone.utc), 0.8),
        (datetime(2026, 12, 3, 20, 10, tzinfo=timezone.utc), 0.95),
    ]
    first = get.call_args_list[0]
    assert first.kwargs["headers"]["x-goog-user-project"] == "helio-493120"
    params = first.kwargs["params"]
    assert 'resource.labels.service_name="helio-backend"' in params["filter"]
    assert params["aggregation.perSeriesAligner"] == "ALIGN_PERCENTILE_99"
    assert params["interval.endTime"] == "2026-12-04T00:00:00Z"
    assert get.call_args_list[1].kwargs["params"]["pageToken"] == "t2"
