"""stock:<TICKER>[:<range>] — price data via yfinance (Yahoo, no API key).

Stocks are NOT a daily fixture — a ticker only earns a panel when the day's news
is actually moving it (see `agents.STOCK_*`). When it does, the planner picks the
horizon that fits the story:

  stock:TICKER:1d     intraday, 5-minute bars      → "what today's news did"
  stock:TICKER:1w     ~1 week of daily closes
  stock:TICKER:1mo    ~1 month of daily closes     (default)
  stock:TICKER:trend  day / week / month % change  → bar chart, the whole arc
  stock:TICKER        latest price + day change    (metric)

yfinance handles Yahoo's cookie/crumb auth + backoff, which raw HTTP to Yahoo or
stooq no longer survives headlessly. Returns None (panel dropped) on any failure
or a private/blank ticker, so a bad symbol never breaks the run.
"""

from __future__ import annotations

# range key → (yfinance period, interval, x-axis label, how many points to keep)
RANGES = {
    "1d":  ("1d",  "5m",  "time",  78),
    "1w":  ("5d",  "1d",  "date",  5),
    "1mo": ("2mo", "1d",  "date",  30),
}
DEFAULT_RANGE = "1mo"

# Sessions back for each trend bucket (~5 trading days a week, ~21 a month).
TREND_BUCKETS = (("Day", 1), ("Week", 5), ("Month", 21))


def _history(ticker: str, period: str, interval: str):
    import yfinance as yf

    return yf.Ticker(ticker).history(period=period, interval=interval)


def _series(ticker: str, rng: str) -> list[tuple[str, float]]:
    period, interval, _, keep = RANGES[rng]
    df = _history(ticker, period, interval)
    fmt = "%H:%M" if interval.endswith("m") else "%Y-%m-%d"
    out: list[tuple[str, float]] = []
    for idx, close in zip(df.index, df["Close"]):
        if close == close:  # drop NaN
            out.append((idx.strftime(fmt), float(close)))
    return out[-keep:]


def _prev_close(ticker: str, session: str) -> float | None:
    """The last daily close strictly before `session` (YYYY-MM-DD) — the
    baseline an intraday chart is read against."""
    df = _history(ticker, "5d", "1d")
    prior = [float(c) for idx, c in zip(df.index, df["Close"])
             if c == c and idx.strftime("%Y-%m-%d") < session]
    return prior[-1] if prior else None


def _session_day(ticker: str) -> str | None:
    df = _history(ticker, "1d", "5m")
    return df.index[-1].strftime("%Y-%m-%d") if len(df.index) else None


def _closes(ticker: str) -> list[float]:
    df = _history(ticker, "3mo", "1d")
    return [float(c) for c in df["Close"] if c == c]


def _pct(now: float, then: float) -> float:
    return round((now - then) / then * 100, 2) if then else 0.0


def build(arg, panel, story):
    from . import SourceData, T_STR, T_NUM

    # arg is "TICKER" or "TICKER:range" (resolve() only splits off the prefix).
    ticker, _, rng = (arg or "").strip().partition(":")
    ticker = ticker.upper()
    rng = rng.lower() or (DEFAULT_RANGE if panel.type == "chart" else "")
    if not ticker or ticker == "PRIVATE":
        return None

    # ── trend: day/week/month % change as a bar chart ────────────────────────
    if rng == "trend":
        closes = _closes(ticker)
        if len(closes) < 2:
            return None
        latest = closes[-1]
        rows = []
        for label, back in TREND_BUCKETS:
            if len(closes) > back:
                rows.append([label, _pct(latest, closes[-1 - back])])
        if not rows:
            return None
        return SourceData(
            key=f"stock-{ticker}-trend",
            columns=[{"name": "period", "type": T_STR},
                     {"name": "change_pct", "type": T_NUM}],
            rows=rows,
            mapping={"xAxis": "period", "yAxis": "change_pct"},
            panel_type="chart",
            chart_type="bar",
            annotation="Source: Yahoo Finance",
        )

    # ── metric: latest price + day change ────────────────────────────────────
    if panel.type == "metric":
        closes = _closes(ticker)
        if len(closes) < 2:
            return None
        latest, prev = closes[-1], closes[-2]
        return SourceData(
            key=f"stock-{ticker}-metric",
            # `unit` is a fieldMapping SLOT, so its value must name a real
            # column (HEL-907 grounds mapping values against the projected
            # schema) — a bare literal "USD" is a 400. Carry the unit as a
            # one-value column instead.
            columns=[{"name": "label", "type": T_STR},
                     {"name": "price", "type": T_NUM},
                     {"name": "change_pct", "type": T_NUM},
                     {"name": "unit", "type": T_STR}],
            rows=[[ticker, round(latest, 2), _pct(latest, prev), "USD"]],
            mapping={"value": "price", "label": "label", "unit": "unit"},
            panel_type="metric",
        )

    # ── chart: a price line over the chosen window ───────────────────────────
    if rng not in RANGES:
        rng = DEFAULT_RANGE
    series = _series(ticker, rng)
    if len(series) < 2:
        # Intraday is empty on weekends/holidays — fall back rather than drop.
        if rng == "1d":
            rng = "1mo"
            series = _series(ticker, rng)
        if len(series) < 2:
            return None
    xlabel = RANGES[rng][2]
    # Intraday reads against yesterday's close: a line at it shows at a glance
    # whether the news took the stock up or down on the day.
    ref_lines = None
    if rng == "1d":
        try:
            session = _session_day(ticker)
            prev = _prev_close(ticker, session) if session else None
        except Exception:
            prev = None
        if prev is not None:
            ref_lines = [{"value": round(prev, 2), "label": "prev close"}]
    return SourceData(
        key=f"stock-{ticker}-{rng}",
        columns=[{"name": xlabel, "type": T_STR},
                 {"name": "close", "type": T_NUM}],
        rows=[[d, round(c, 2)] for d, c in series],
        mapping={"xAxis": xlabel, "yAxis": "close"},
        panel_type="chart",
        chart_type="line",
        chart_options={"smooth": True, "areaFill": True, "showPoints": False},
        annotation="Source: Yahoo Finance",
        reference_lines=ref_lines,
    )


def watchlist_heatmap(config: dict, sessions: int = 20):
    """Board-level: every watchlist ticker's daily % move over the last
    `sessions` trading days, as a ticker × day heatmap — the market's recent
    temperature at a glance, regardless of whether today's news named a stock.
    None when fewer than two tickers return data."""
    from . import SourceData, T_STR, T_NUM

    tickers = [e["ticker"] for e in config.get("watchlist", {}).get("companies", [])
               if e.get("ticker") and str(e["ticker"]).lower() != "private"]
    rows: list[list] = []
    seen = 0
    for ticker in tickers:
        try:
            df = _history(ticker, "3mo", "1d")
        except Exception:
            continue
        closes = [(idx.strftime("%Y-%m-%d"), float(c))
                  for idx, c in zip(df.index, df["Close"]) if c == c]
        moves = [(d, _pct(c, prev)) for (_, prev), (d, c) in zip(closes, closes[1:])]
        if not moves:
            continue
        seen += 1
        rows += [[d, ticker, pct] for d, pct in moves[-sessions:]]
    if seen < 2:
        return None
    rows.sort(key=lambda r: (r[0], r[1]))      # heatmap columns follow row order
    return SourceData(
        key="watchlist-heatmap",
        columns=[{"name": "date", "type": T_STR}, {"name": "ticker", "type": T_STR},
                 {"name": "change_pct", "type": T_NUM}],
        rows=rows,
        mapping={"xAxis": "date", "series": "ticker", "yAxis": "change_pct"},
        panel_type="chart",
        chart_type="heatmap",
        annotation="Daily % change · Source: Yahoo Finance",
    )
