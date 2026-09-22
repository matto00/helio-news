"""Same-day replay cache for model calls.

A run that dies 50 minutes in used to re-run everything from triage. Each
ollama call is stored here under a hash of its request, so a restarted run on
the SAME day skips what the failed attempt already answered and re-does only
what broke. Nothing records that a run failed — the cache is consulted by every
call, so a second run simply walks the same path and finds most of it done.

Entries are scratch, not history: the TTL is one day (`sweep()` at startup),
and anything worth keeping lives in state/history/. A cache failure is never
fatal — it degrades to a miss.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import date
from pathlib import Path

CACHE_ROOT = Path(__file__).resolve().parent.parent / "state" / "cache"


def day_dir(day: date | None = None) -> Path:
    return CACHE_ROOT / (day or date.today()).isoformat()


def key(model: str, system: str, user: str, options: dict, think: str | None) -> str:
    """Hash of everything that can change a response. Options are sorted so an
    unordered dict never splits one logical call across two entries."""
    payload = json.dumps(
        {"model": model, "system": system, "user": user,
         "options": options, "think": think},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get(k: str, day: date | None = None) -> dict | None:
    path = day_dir(day) / f"{k}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def put(k: str, value: dict, day: date | None = None) -> None:
    d = day_dir(day)
    try:
        d.mkdir(parents=True, exist_ok=True)
        # Write-then-rename: a crash mid-write must not leave a torn entry that
        # a later run would read back as a "successful" reply. The pid keeps
        # two concurrent writers from colliding on the same tmp filename.
        tmp = d / f"{k}.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(value), encoding="utf-8")
        tmp.replace(d / f"{k}.json")
    except (OSError, TypeError, ValueError):
        pass


def sweep(day: date | None = None) -> int:
    """Delete every day directory that isn't `day`. Returns the count removed."""
    keep = (day or date.today()).isoformat()
    removed = 0
    try:
        entries = list(CACHE_ROOT.iterdir())
    except OSError:
        return 0
    for child in entries:
        if not child.is_dir() or child.name == keep:
            continue
        try:
            shutil.rmtree(child)
            removed += 1
        except OSError:
            pass
    return removed


def drop_day(day: date | None = None) -> None:
    shutil.rmtree(day_dir(day), ignore_errors=True)
