"""state/skip-dates lets a scheduled run be skipped without touching the timer."""
from datetime import date
from unittest.mock import patch

from news import run


def test_listed_day_is_skipped(tmp_path):
    p = tmp_path / "skip-dates"
    p.write_text("# overnight helio/concertino runs\n2026-12-22  # contention\n")
    assert run.skipped_today(date(2026, 12, 22), p)
    assert not run.skipped_today(date(2026, 12, 23), p)


def test_missing_file_skips_nothing(tmp_path):
    assert not run.skipped_today(date(2026, 12, 22), tmp_path / "absent")


def test_main_exits_before_doing_anything(tmp_path):
    p = tmp_path / "skip-dates"
    p.write_text(date.today().isoformat() + "\n")
    with patch.object(run, "SKIP_DATES", p), \
         patch.object(run._cache, "sweep") as sweep, \
         patch.object(run, "build_plan") as build:
        assert run.main([]) == 0
    sweep.assert_not_called()
    build.assert_not_called()
