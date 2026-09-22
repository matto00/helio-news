from datetime import date

import pytest

from news import cache, run


@pytest.fixture(autouse=True)
def tmp_cache_root(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_ROOT", tmp_path / "cache")


@pytest.fixture(autouse=True)
def no_pipeline(monkeypatch):
    """main() must not run the real pipeline in a unit test."""
    monkeypatch.setattr(run, "load_config", lambda: {})
    monkeypatch.setattr(run, "build_plan", lambda config: (_ for _ in ()).throw(
        SystemExit("build_plan reached")))


def test_startup_sweeps_other_days():
    cache.put("abc", {"ok": True}, day=date(2026, 1, 1))
    with pytest.raises(SystemExit):
        run.main([])
    assert cache.get("abc", day=date(2026, 1, 1)) is None


def test_startup_keeps_todays_entries():
    cache.put("abc", {"ok": True})
    with pytest.raises(SystemExit):
        run.main([])
    assert cache.get("abc") == {"ok": True}


def test_fresh_drops_todays_entries():
    cache.put("abc", {"ok": True})
    with pytest.raises(SystemExit):
        run.main(["--fresh"])
    assert cache.get("abc") is None
