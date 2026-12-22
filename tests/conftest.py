"""Shared test fixtures for the news pipeline."""

import pytest

from news import cache


@pytest.fixture(autouse=True)
def isolated_cache_root(tmp_path, monkeypatch):
    """Isolate cache for every test to prevent side effects on real state/cache/.

    This fixture automatically applies to all tests, ensuring that any test
    calling run.main() or other functions that interact with cache will not
    affect the deployed checkout's cached entries. Returns the root path for
    the rare test that needs to touch it directly (e.g. to plant an
    unexpected entry ahead of a sweep).
    """
    root = tmp_path / "cache"
    monkeypatch.setattr(cache, "CACHE_ROOT", root)
    return root


@pytest.fixture(autouse=True)
def isolated_skip_dates(tmp_path, monkeypatch):
    """Point run.SKIP_DATES at an empty temp path, so a day listed in the real
    state/skip-dates can't make run.main() exit early mid-test."""
    from news import run
    monkeypatch.setattr(run, "SKIP_DATES", tmp_path / "skip-dates")
