"""Google Cloud Monitoring time series for project-pulse's memory-alerts
section (news/projects/memory.py). A DIRECT HTTP client against the
Monitoring v3 REST API — same reasoning as providers/linear.py: this runs
unattended under systemd, with no MCP/Claude session to borrow tools from.

Auth, first that works:
  1. Application Default Credentials via `google-auth`, if it's installed —
     a service-account key in GOOGLE_APPLICATION_CREDENTIALS (env or .env),
     or `gcloud auth application-default login`.
  2. `gcloud auth print-access-token` — reuses the gcloud CLI's own login,
     so a machine that already deploys to Cloud Run needs no new setup.
The caller only needs read access to metrics (roles/monitoring.viewer).

Fail-soft on missing credentials (returns None, warns once — matches
linear.py's missing-key behaviour). Network/API errors are NOT swallowed:
they propagate so the caller can show "couldn't read" on the board rather
than a misleading "no spikes"."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

_API = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
_SCOPE = "https://www.googleapis.com/auth/monitoring.read"
_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"
# Bound on the page walk so a pathological token can't spin the daily run.
MAX_PAGES = 20
MEMORY_METRIC = "run.googleapis.com/container/memory/utilizations"
_warned = False


def _env(name: str) -> str | None:
    """`name` from the environment, falling back to ./.env (gitignored)."""
    val = os.environ.get(name)
    if val:
        return val.strip()
    if _ENV_PATH.exists():
        for line in _ENV_PATH.read_text().splitlines():
            line = line.strip()
            if line.startswith(f"{name}=") and "=" in line:
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _adc_token() -> str | None:
    try:
        import google.auth  # optional dependency
        from google.auth.transport.requests import Request
    except ImportError:
        return None
    key_file = _env("GOOGLE_APPLICATION_CREDENTIALS")
    if key_file and "GOOGLE_APPLICATION_CREDENTIALS" not in os.environ:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = key_file
    try:
        creds, _ = google.auth.default(scopes=[_SCOPE])
        creds.refresh(Request())
        return creds.token
    except Exception:
        return None


def _gcloud_token() -> str | None:
    gcloud = _env("GCLOUD_PATH") or shutil.which("gcloud")
    if not gcloud:
        return None
    try:
        result = subprocess.run([gcloud, "auth", "print-access-token"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = result.stdout.strip()
    return token if result.returncode == 0 and token else None


def access_token() -> str | None:
    return _adc_token() or _gcloud_token()


def _rfc3339(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: str) -> datetime:
    # The API returns e.g. "2026-12-03T20:21:00Z" or with fractional seconds.
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fetch_memory_utilization(gcp_project: str, service: str, lookback_days: int,
                             alignment_seconds: int = 300,
                             now: datetime | None = None) -> list[tuple[datetime, float]] | None:
    """p99 container memory utilization (0..1) for one Cloud Run service,
    one point per `alignment_seconds` window, max across revisions/instances —
    the same signal the "container memory > 90%" alert policy watches.
    Returns [(window_end_utc, value)] oldest-first, or None without credentials."""
    global _warned
    token = access_token()
    if not token:
        if not _warned:
            print("· no Google Cloud credentials (gcloud login or "
                  "GOOGLE_APPLICATION_CREDENTIALS) — memory alerts skipped",
                  file=sys.stderr)
            _warned = True
        return None

    end = now or datetime.now(timezone.utc)
    start = end - timedelta(days=lookback_days)
    params = {
        "filter": (f'metric.type="{MEMORY_METRIC}" AND resource.type="cloud_run_revision" '
                   f'AND resource.labels.service_name="{service}"'),
        "interval.startTime": _rfc3339(start),
        "interval.endTime": _rfc3339(end),
        "aggregation.alignmentPeriod": f"{int(alignment_seconds)}s",
        "aggregation.perSeriesAligner": "ALIGN_PERCENTILE_99",
        "aggregation.crossSeriesReducer": "REDUCE_MAX",
        "aggregation.groupByFields": "resource.labels.service_name",
    }
    # x-goog-user-project bills the quota to the monitored project, which a
    # gcloud CLI user token needs (its own client project isn't usable).
    headers = {"Authorization": f"Bearer {token}", "x-goog-user-project": gcp_project}
    points: dict[datetime, float] = {}
    page_token: str | None = None
    for _ in range(MAX_PAGES):
        resp = requests.get(_API.format(project=gcp_project),
                            params={**params, **({"pageToken": page_token} if page_token else {})},
                            headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        for series in data.get("timeSeries", []):
            for p in series.get("points", []):
                value = p.get("value", {}).get("doubleValue")
                if value is None:
                    continue
                at = _parse(p["interval"]["endTime"])
                points[at] = max(points.get(at, 0.0), float(value))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return sorted(points.items())
