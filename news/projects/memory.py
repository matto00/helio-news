"""Backend memory alerts for a project-pulse board: turn a Cloud Monitoring
memory-utilization series into "spikes" (contiguous runs over the alert
threshold) and render them as a markdown list.

Spike detection lives in code, not in a helio pipeline, for the same reason
metrics.py computes cycleTimeDays: it is date arithmetic over consecutive
rows (run boundaries, durations), which helio's steps can't express. The
daily-peak chart beside it is still aggregated by a helio pipeline from the
raw points (memory_csv)."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass
class Spike:
    start: datetime          # start of the first over-threshold window
    end: datetime            # end of the last over-threshold window
    peak: float              # 0..1
    ongoing: bool = False    # still over threshold at the latest point

    @property
    def minutes(self) -> int:
        return int(round((self.end - self.start).total_seconds() / 60))


def find_spikes(points: list[tuple[datetime, float]], threshold: float,
                alignment_seconds: int, merge_gap_minutes: int = 10,
                min_minutes: int = 0) -> list[Spike]:
    """Runs of points above `threshold`, oldest-first. Each point is the END
    of an `alignment_seconds` window. Runs separated by at most
    `merge_gap_minutes` below threshold count as one spike, so a value
    flapping around 90% doesn't split one incident into many. A point
    missing from the series (no data) breaks a run only if the gap exceeds
    the merge window too."""
    period = timedelta(seconds=alignment_seconds)
    gap = timedelta(minutes=merge_gap_minutes)
    spikes: list[Spike] = []
    for at, value in sorted(points):
        if value <= threshold:
            continue
        if spikes and (at - period) - spikes[-1].end <= gap:
            spikes[-1].end = at
            spikes[-1].peak = max(spikes[-1].peak, value)
        else:
            spikes.append(Spike(start=at - period, end=at, peak=value))
    if spikes and points and max(points)[0] == spikes[-1].end:
        spikes[-1].ongoing = True
    return [s for s in spikes if s.minutes >= min_minutes]


def _duration(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def _when(ts: datetime, tz: ZoneInfo) -> str:
    local = ts.astimezone(tz)
    hour = local.strftime("%I").lstrip("0")
    return f"{local.strftime('%b')} {local.day}, {hour}:{local.strftime('%M %p')}"


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def spikes_markdown(spikes: list[Spike], *, threshold: float, lookback_days: int,
                    console_url: str, tz_name: str = "America/Los_Angeles",
                    max_items: int = 8) -> str:
    """Newest-first markdown list: when (local time), how high, how long."""
    tz = ZoneInfo(tz_name)
    limit = _pct(threshold)
    if not spikes:
        return (f"No spikes over {limit} in the last {lookback_days} days. "
                f"[Open alerting in Cloud Monitoring]({console_url})")
    long_ones = sum(1 for s in spikes if s.minutes >= 24 * 60)
    noun = "spike" if len(spikes) == 1 else "spikes"
    header = f"**{len(spikes)} {noun} over {limit}** in the last {lookback_days} days"
    if long_ones:
        header += f", {long_ones} lasting over a day"
    lines = [f"{header}. [Open alerting in Cloud Monitoring]({console_url})", ""]
    newest = sorted(spikes, key=lambda s: s.start, reverse=True)
    for s in newest[:max_items]:
        when = _when(s.start, tz)
        if s.minutes >= 24 * 60:
            when += f" → {_when(s.end, tz)}"
        tail = "still above" if s.ongoing else _duration(s.minutes)
        lines.append(f"- **{when}** · peaked {_pct(s.peak)} · {tail}")
    if len(newest) > max_items:
        lines.append(f"- …and {len(newest) - max_items} earlier")
    return "\n".join(lines)


def memory_csv(points: list[tuple[datetime, float]]) -> str:
    """Raw points as a CSV for helio to bucket into a daily-peak chart."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["sampledAt", "memoryPct"])
    for at, value in sorted(points):
        writer.writerow([at.isoformat(), round(value * 100, 1)])
    return buf.getvalue()
