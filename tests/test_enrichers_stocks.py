import pandas as pd

from news.enrichers import stocks


class _Panel:
    type = "chart"


def _fake_history(ticker, period, interval):
    if interval == "5m":
        idx = pd.to_datetime(["2026-10-09 09:30", "2026-10-09 09:35", "2026-10-09 09:40"])
        return pd.DataFrame({"Close": [101.0, 102.5, 103.0]}, index=idx)
    idx = pd.to_datetime(["2026-10-07", "2026-10-08", "2026-10-09"])
    return pd.DataFrame({"Close": [98.0, 100.0, 103.0]}, index=idx)


def test_intraday_chart_draws_previous_close(monkeypatch):
    monkeypatch.setattr(stocks, "_history", _fake_history)
    sd = stocks.build("NVDA:1d", _Panel(), None)
    # yesterday's close (10-08), not today's running daily bar
    assert sd.panel_config()["referenceLines"] == [{"value": 100.0, "label": "prev close"}]


def test_daily_chart_has_no_reference_line(monkeypatch):
    monkeypatch.setattr(stocks, "_history", _fake_history)
    sd = stocks.build("NVDA:1mo", _Panel(), None)
    assert "referenceLines" not in sd.panel_config()
