from datetime import datetime, timedelta, timezone

from news.projects import memory

T0 = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
STEP = 300


def _series(values, start=T0):
    return [(start + timedelta(seconds=STEP * i), v) for i, v in enumerate(values)]


# ── find_spikes ──────────────────────────────────────────────────────────────

def test_find_spikes_one_run_with_start_end_peak():
    pts = _series([0.8, 0.92, 0.95, 0.91, 0.85, 0.8])
    spikes = memory.find_spikes(pts, 0.9, STEP)
    assert len(spikes) == 1
    s = spikes[0]
    # first over-threshold point is the END of its window, so the spike starts one period earlier
    assert s.start == T0
    assert s.end == T0 + timedelta(seconds=STEP * 3)
    assert s.minutes == 15
    assert s.peak == 0.95
    assert not s.ongoing


def test_find_spikes_merges_short_dips_but_splits_long_gaps():
    # dip of one 5-min point (<= 10 min) merges; dip of three points splits
    pts = _series([0.95, 0.85, 0.93, 0.8, 0.8, 0.8, 0.94])
    spikes = memory.find_spikes(pts, 0.9, STEP, merge_gap_minutes=10)
    assert len(spikes) == 2
    assert spikes[0].minutes == 15


def test_find_spikes_threshold_is_strictly_above():
    assert memory.find_spikes(_series([0.9, 0.9]), 0.9, STEP) == []


def test_find_spikes_marks_ongoing_when_latest_point_is_over():
    spikes = memory.find_spikes(_series([0.8, 0.95, 0.97]), 0.9, STEP)
    assert spikes[-1].ongoing


def test_find_spikes_min_minutes_drops_blips():
    pts = _series([0.95, 0.8, 0.8, 0.8, 0.92, 0.93, 0.94, 0.8])
    spikes = memory.find_spikes(pts, 0.9, STEP, min_minutes=10)
    assert len(spikes) == 1 and spikes[0].minutes == 15


def test_find_spikes_empty_series():
    assert memory.find_spikes([], 0.9, STEP) == []


# ── spikes_markdown ──────────────────────────────────────────────────────────

URL = "https://console.cloud.google.com/monitoring/alerting?project=p"


def test_markdown_lists_newest_first_in_local_time_with_link():
    day_long = memory.Spike(start=T0 - timedelta(days=5), end=T0 - timedelta(days=4) + timedelta(hours=6),
                            peak=0.973)
    short = memory.Spike(start=T0 + timedelta(minutes=20), end=T0 + timedelta(minutes=40), peak=0.93)
    md = memory.spikes_markdown([day_long, short], threshold=0.9, lookback_days=14, console_url=URL)
    lines = md.splitlines()
    assert lines[0].startswith("**2 spikes over 90%** in the last 14 days, 1 lasting over a day.")
    assert f"]({URL})" in lines[0]
    # 20:20 UTC on Dec 3 = 12:20 PM PT
    assert lines[2] == "- **Dec 3, 12:20 PM** · peaked 93% · 20 min"
    assert lines[3].startswith("- **Nov 28, 12:00 PM → Nov 29, 6:00 PM** · peaked 97% · 1 d 6 h")
    assert "Updated" not in md


def test_markdown_quiet_period():
    md = memory.spikes_markdown([], threshold=0.9, lookback_days=14, console_url=URL)
    assert md.startswith("No spikes over 90% in the last 14 days.")


def test_markdown_ongoing_and_overflow():
    spikes = [memory.Spike(start=T0 + timedelta(hours=i), end=T0 + timedelta(hours=i, minutes=10),
                           peak=0.91) for i in range(10)]
    spikes[-1].ongoing = True
    md = memory.spikes_markdown(spikes, threshold=0.9, lookback_days=14, console_url=URL, max_items=8)
    lines = md.splitlines()
    assert lines[2].endswith("still above")
    assert lines[-1] == "- …and 2 earlier"


# ── memory_csv ───────────────────────────────────────────────────────────────

def test_memory_csv_percent_rows_oldest_first():
    csv_text = memory.memory_csv(list(reversed(_series([0.5, 0.923]))))
    assert csv_text.splitlines() == [
        "sampledAt,memoryPct",
        "2026-12-03T20:00:00+00:00,50.0",
        "2026-12-03T20:05:00+00:00,92.3",
    ]
