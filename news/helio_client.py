"""Phase 3 — helio access, exclusively through the helio MCP server.

Python is the MCP *client*: it spawns `node dist/index.js` over stdio and calls
its tools. All auth stays inside that server process — we only hand it its env
(`HELIO_PAT`, `HELIO_API_BASE_URL`), never call helio's REST API directly.

Requires the delete tools added to the MCP server (create-fresh / delete-old
cleanup). The PAT is read from the environment or a gitignored `.env`; it never
lives in code or in config/outlets.yaml.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

# Mirrors the backend's ChartAppearance.Default. Required in full on every
# appearance PATCH (see set_chart_type) — the backend has no partial decoder for
# it, so sending just {"chartType": …} 400s.
CHART_APPEARANCE = {
    "seriesColors": ["#5470c6", "#91cc75", "#fac858", "#ee6666",
                     "#73c0de", "#3ba272", "#fc8452", "#9a60b4"],
    "legend": {"show": True, "position": "top"},
    "tooltip": {"enabled": True},
    # `label` omitted (Option[String]) so charts show their own column names
    # rather than a hardcoded "X Axis"/"Y Axis".
    "axisLabels": {"x": {"show": True}, "y": {"show": True}},
    "chartType": "line",
}


# Caller-side retry of a rate-limited tool call (see HelioClient.call). Same bounds
# as helio-mcp's own scripts/rateLimitRetry.ts.
_MAX_RATE_LIMIT_RECALLS = 3
_MAX_RATE_LIMIT_SLEEP_S = 180
_RETRY_AFTER = re.compile(r"retry after (\d+(?:\.\d+)?)s")
# Tools where a 429 can surface AFTER a write already landed, so re-sending the
# whole call could duplicate it: add_outputs_from_shape issues several writes, and
# create_pipeline POSTs the pipeline and THEN reads its Outputs back (helio-mcp
# pipelinesHandlers.ts), so a 429 on that read means the pipeline already exists.
# A 429 on a call's only write is refused before the route runs, so re-sending is
# safe. run_pipeline also reads after its write, but a re-send only re-runs the
# pipeline, which is tolerable, so it stays recallable.
_NOT_SAFE_TO_RECALL = {"add_outputs_from_shape", "create_pipeline"}
# helio-mcp's update_dashboard_layout conflict result (layoutConflict.ts).
_LAYOUT_CONFLICT_VERSION = re.compile(r'"currentLayoutVersion":\s*(\d+)')


def _rate_limit_wait_seconds(text: str) -> int | None:
    """Seconds to wait (Retry-After + 1) if `text` is a helio-mcp rate-limit
    error result carrying a retry-after, else None."""
    if "HelioRateLimitError" not in text:
        return None
    m = _RETRY_AFTER.search(text)
    return None if m is None else math.ceil(float(m.group(1))) + 1


def _load_pat_env() -> dict[str, str]:
    """HELIO_PAT + HELIO_API_BASE_URL from os.environ, falling back to ./.env."""
    env = {k: os.environ[k] for k in ("HELIO_PAT", "HELIO_API_BASE_URL") if k in os.environ}
    if _ENV_PATH.exists():
        for line in _ENV_PATH.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    missing = [k for k in ("HELIO_PAT", "HELIO_API_BASE_URL") if k not in env]
    if missing:
        raise RuntimeError(
            f"Missing helio auth env {missing}. Set them in the environment or in "
            f"{_ENV_PATH} (gitignored). The PAT never goes in config or code."
        )
    return env


# Output kinds whose binding spec declares NO slots at all — `OutputBindingSpec.Table`
# and `.Markdown` are both built with empty required AND optional slot vectors, so a
# table binds every projected column and column *selection* is a display concern
# (`config.columnOrder`), not a field mapping. Sending any slot key for these kinds
# is a hard 400 from `validateFieldMapping` ("Valid slots: " — the list is empty).
SLOTLESS_OUTPUT_KINDS = {"table", "markdown"}


def _output_config(panel_type: str, mapping: dict | None, config: dict | None) -> dict:
    """Build an Output `config`, folding a legacy `columns` mapping into
    `columnOrder` for the kinds that accept no slots."""
    cfg = dict(config or {})
    slots = dict(mapping or {})
    if panel_type in SLOTLESS_OUTPUT_KINDS:
        columns = slots.pop("columns", "")
        if columns and not cfg.get("columnOrder"):
            cfg["columnOrder"] = [c.strip() for c in columns.split(",") if c.strip()]
        slots = {}
    if slots:
        cfg["fieldMapping"] = slots
    return cfg


class HelioClient:
    """Thin async wrapper over the helio MCP tools, with the helpers run.py needs.
    Use via `async with HelioClient.session(config) as helio:`."""

    def __init__(self, session: ClientSession):
        self._s = session

    @classmethod
    @asynccontextmanager
    async def session(cls, config: dict):
        helio = config.get("helio", {})
        params = StdioServerParameters(
            command=os.environ.get("HELIO_MCP_CMD", helio.get("mcp_command", "node")),
            args=helio.get("mcp_args", []),
            env={**os.environ, **_load_pat_env()},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield cls(session)

    async def call(self, tool: str, args: dict | None = None) -> dict | list | str:
        """Call a tool and parse its JSON text result. Raises on tool error.

        A rate-limited call is re-sent after the backend's Retry-After. helio-mcp
        (HEL-1349/1381) waits out a 429 itself only while the total wait fits a 30s
        budget per tool call; past that it returns a `HelioRateLimitError` result
        whose text carries `retry after <N>s` (a documented contract, see
        helio-mcp/scripts/rateLimitRetry.ts). The fixed 60s window means N is often
        35-60s, so without this the run dies on the first busy window."""
        slept = 0
        recalls = 0
        while True:
            res = await self._s.call_tool(tool, args or {})
            text = "".join(c.text for c in res.content if getattr(c, "type", "") == "text")
            if not res.isError or recalls >= _MAX_RATE_LIMIT_RECALLS:
                break
            wait = (_rate_limit_wait_seconds(text)
                    if tool not in _NOT_SAFE_TO_RECALL else None)
            if wait is None or slept + wait > _MAX_RATE_LIMIT_SLEEP_S:
                break
            print(f"· helio rate limited on {tool}; waiting {wait}s and retrying",
                  file=sys.stderr)
            slept += wait
            recalls += 1
            await asyncio.sleep(wait)
        if res.isError:
            raise RuntimeError(f"helio MCP tool {tool} failed: {text}")
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text

    async def tool_names(self) -> set[str]:
        return {t.name for t in (await self._s.list_tools()).tools}

    # ── reads ────────────────────────────────────────────────────────────────
    async def workspace_context(self) -> dict:
        return await self.call("get_workspace_context")

    async def get_dashboard(self, dashboard_id: str) -> dict:
        return await self.call("get_dashboard", {"dashboardId": dashboard_id})

    # ── build a bound data panel from an enricher SourceData ──────────────────
    async def build_bound_panel(self, dashboard_id: str, prefix: str, title: str,
                                sd, background: str = "") -> str:
        """source → single-call pipeline+output → place_outputs. Returns panel id.

        `background`, if given, tints the finished panel (sentiment coloring —
        good news green, bad news red). Applied as a partial appearance patch so
        it does not disturb a chart panel's chart-type appearance.

        HEL-940/HEL-910: panels no longer carry a binding (`dataTypeId`/
        `fieldMapping`/subtype config) — that all lives on the Output now.
        `create_pipeline`'s single call creates the pipeline AND its Output
        (`outputs[]`) in one round trip (replaces the old create_pipeline →
        add_pipeline_step* → run_pipeline → create_panel → bind_panel chain);
        `place_outputs` replaces create_panel + bind_panel for the data-bound
        case."""
        source = await self.call("create_data_source", {
            "name": f"{prefix}-src-{sd.key}",
            "columns": sd.columns,
            "rows": sd.rows,
        })
        source_id = source["id"]
        # Apply the enricher's transform steps (default: an identity select so the
        # pipeline has explicit output columns). A series enricher supplies real
        # steps here — e.g. groupBy month + avg — so helio does the aggregation.
        steps = _chain(sd.pipeline_steps())
        # v1.5 subtype config (collection layout, chart display options,
        # table column order) now lives on the Output's own config, alongside
        # fieldMapping — not on the panel.
        output_config = _output_config(sd.panel_type, sd.mapping, sd.panel_config())
        output_spec = {
            "kind": sd.panel_type,
            "name": _type_name(prefix, sd.key),
            "config": output_config,
        }
        if steps:
            output_spec["nodeStepClientId"] = steps[-1]["clientId"]
        pipe = await self.call("create_pipeline", {
            "name": f"{prefix}-pipe-{sd.key}",
            "roots": [{"sourceId": source_id}],
            "steps": steps,
            "outputs": [output_spec],
        })
        pipeline_id = pipe["id"]
        await self.call("run_pipeline", {"pipelineId": pipeline_id})
        output_id = pipe["outputs"][0]["id"]

        placed = await self.call("place_outputs", {
            "dashboardId": dashboard_id,
            "items": [{"outputId": output_id, "title": title}],
        })
        panel_id = placed["panels"][0]["id"]
        chart_type = sd.chart_type if sd.panel_type == "chart" else None
        await self._apply_appearance(panel_id, chart_type=chart_type,
                                     background=background)
        return panel_id

    async def _apply_appearance(self, panel_id: str, *, chart_type: str | None = None,
                                background: str = "") -> None:
        """Set a panel's chart type and/or background tint in ONE appearance PATCH.

        The single-item appearance PATCH is a partial merge (HEL-362,
        `PanelAppearance.applyPatchJson`): omitted fields keep their stored
        values, and a partial `chart` object is accepted. Sending the full
        CHART_APPEARANCE with the tint in one call is still correct, and keeps
        each panel's appearance to a single write."""
        appearance: dict = {}
        if chart_type:
            appearance["chart"] = {**CHART_APPEARANCE, "chartType": chart_type}
        if background:
            appearance["background"] = background
        if not appearance:
            return
        await self.call("update_panel_appearance",
                        {"panelId": panel_id, "appearance": appearance})

    async def add_text_panel(self, dashboard_id: str, title: str, content: str,
                             markdown: bool = True) -> str:
        panel = await self.call("create_content_panel", {
            "dashboardId": dashboard_id,
            "type": "markdown" if markdown else "text",
            "title": title,
            "config": {"content": content},
        })
        return panel["id"]

    async def add_image_panel(self, dashboard_id: str, title: str, image_url: str,
                              fit: str = "cover", caption: str = "") -> str:
        """An image panel is unbound content — no source/pipeline needed, the
        browser fetches the URL straight from the outlet's CDN. `fit` ∈
        contain|cover|fill; `cover` fills the panel without letterboxing.
        `caption` (v1.5) renders as a strip beneath the photo — we use it for the
        credit line (headline + outlet)."""
        config: dict = {"imageUrl": image_url, "imageFit": fit}
        if caption:
            config["caption"] = caption
        panel = await self.call("create_content_panel", {
            "dashboardId": dashboard_id,
            "type": "image",
            "title": title,
            "config": config,
        })
        return panel["id"]

    async def create_csv_source(self, name: str, content: str) -> str:
        """Create a CSV data source from inline text. Returns the source id.
        Unlike build_bound_panel's inline `create_data_source` (JSON rows),
        this is for raw tabular data a helio pipeline will aggregate — see
        build_shape_pipeline/build_steps_pipeline."""
        source = await self.call("create_csv_data_source", {"name": name, "content": content})
        return source["id"]

    async def build_shape_pipeline(self, source_id: str, prefix: str, key: str,
                                   shape_id: str, params: dict, *,
                                   output_kind: str = "table") -> str:
        """Instantiate a smart pipeline shape (time-series/single-row/top-n/...)
        against an existing source, run it, return the Output id.

        HEL-940/HEL-910: `create_pipeline_from_shape` was retired — it always
        created a brand-new pipeline. The replacement, `add_outputs_from_shape`,
        expands the shape onto an EXISTING pipeline, so this now creates a
        bare pipeline (no steps/outputs of its own) first, then expands the
        shape onto it, passing `output_kind` so the Output is created with
        the RIGHT kind up front — an Output's `kind` is immutable once
        created (same convention as a panel's `type`), so the caller's
        intended panel kind (chart/metric/table/...) must be supplied here,
        not patched in later via bind_new_panel. Caller still does its own
        place_outputs (see bind_new_panel) — this only builds and runs the
        pipeline, same division of labor as build_bound_panel's chain."""
        pipe = await self.call("create_pipeline", {
            "name": f"{prefix}-pipe-{key}",
            "roots": [{"sourceId": source_id}],
        })
        expanded = await self.call("add_outputs_from_shape", {
            "pipelineId": pipe["id"], "shapeId": shape_id, "params": params,
            "outputName": _type_name(prefix, key), "outputKind": output_kind,
        })
        await self.call("run_pipeline", {"pipelineId": pipe["id"]})
        return expanded["output"]["id"]

    async def build_steps_pipeline(self, source_id: str, prefix: str, key: str,
                                   steps: list[dict], *, output_kind: str = "table") -> str:
        """Build a pipeline from hand-rolled steps, for shapes that don't fit
        (e.g. filter-then-aggregate — no shape combines the two). Returns the
        Output id. HEL-940/HEL-910: single-call create_pipeline now takes
        `steps`/`outputs` inline; `output_kind` is fixed at creation (see
        build_shape_pipeline's docstring for why it can't be patched later)."""
        client_steps = _chain(steps)
        pipe = await self.call("create_pipeline", {
            "name": f"{prefix}-pipe-{key}",
            "roots": [{"sourceId": source_id}],
            "steps": client_steps,
            "outputs": [{
                "kind": output_kind,
                "name": _type_name(prefix, key),
                "nodeStepClientId": client_steps[-1]["clientId"],
            }],
        })
        await self.call("run_pipeline", {"pipelineId": pipe["id"]})
        return pipe["outputs"][0]["id"]

    async def bind_new_panel(self, dashboard_id: str, title: str, panel_type: str,
                             output_id: str, mapping: dict, *,
                             config: dict | None = None, chart_type: str | None = None) -> str:
        """update_output (to set fieldMapping/subtype config) + place_outputs
        (+ appearance for a chart) against an already-run pipeline's Output.
        The tail half of build_bound_panel, for callers (build_shape_pipeline/
        build_steps_pipeline) that built their own pipeline instead of taking
        a SourceData. Returns the panel id. `panel_type` here is retained only
        for the caller's own bookkeeping/chart_type dispatch — it MUST already
        match the Output's `kind` (set at creation via build_shape_pipeline/
        build_steps_pipeline's `output_kind`, since kind is immutable).

        HEL-940/HEL-910: a panel placement carries only `outputId` now —
        `fieldMapping`/subtype `config` live on the Output itself, so this
        PATCHes the Output (update_output) before placing it, rather than
        PATCHing the panel (the old bind_panel)."""
        output_config = _output_config(panel_type, mapping, config)
        await self.call("update_output", {"outputId": output_id, "config": output_config})
        placed = await self.call("place_outputs", {
            "dashboardId": dashboard_id,
            "items": [{"outputId": output_id, "title": title}],
        })
        panel_id = placed["panels"][0]["id"]
        if chart_type:
            await self._apply_appearance(panel_id, chart_type=chart_type)
        return panel_id

    async def place_output(self, dashboard_id: str, output_id: str, title: str, *,
                           chart_type: str | None = None) -> str:
        """Place an existing (persistent) Output on a board — no pipeline work.
        Used for the history views in news.timeseries, whose Outputs outlive
        the daily panel cleanup."""
        placed = await self.call("place_outputs", {
            "dashboardId": dashboard_id,
            "items": [{"outputId": output_id, "title": title}],
        })
        panel_id = placed["panels"][0]["id"]
        if chart_type:
            await self._apply_appearance(panel_id, chart_type=chart_type)
        return panel_id

    # ── dashboard lifecycle ───────────────────────────────────────────────────
    async def set_layout(self, dashboard_id: str, items: list[dict]) -> None:
        """Position panels on the grid via update_dashboard_layout (no-op if the
        MCP server predates that tool).

        HEL-1457/HEL-1524: layout writes are compare-and-set, and the tool REQUIRES
        `expectedLayoutVersion`. Every panel create bumps the version, so it is read
        fresh here, right before the write, after this board's panels exist.

        A concurrent save (e.g. an open browser tab) makes the write a
        `layout_conflict`; helio-mcp never retries it but returns the current
        version. Our layout fully replaces the breakpoint, so it is re-sent once
        at that version; a second conflict is raised."""
        if "update_dashboard_layout" not in await self.tool_names():
            return
        version = await self._layout_version(dashboard_id)
        for attempt in (1, 2):
            try:
                await self.call("update_dashboard_layout",
                                {"dashboardId": dashboard_id, "items": items,
                                 "expectedLayoutVersion": version})
                return
            except RuntimeError as e:
                m = _LAYOUT_CONFLICT_VERSION.search(str(e))
                if attempt == 2 or '"layout_conflict"' not in str(e) or m is None:
                    raise
                version = int(m.group(1))

    async def _layout_version(self, dashboard_id: str) -> int:
        page = await self.call("list_dashboards")
        items = page.get("items", []) if isinstance(page, dict) else []
        for d in items:
            if d.get("id") == dashboard_id:
                return int(d.get("layoutVersion", 0))
        raise RuntimeError(f"dashboard {dashboard_id} not in list_dashboards")

    async def ensure_dashboard(self, name: str) -> str:
        page = await self.call("list_dashboards")
        items = page.get("items", []) if isinstance(page, dict) else []
        for d in items:
            if d.get("name") == name:
                return d["id"]
        return (await self.call("create_dashboard", {"name": name}))["id"]

    async def clear_dashboard_panels(self, dashboard_id: str) -> int:
        """HEL-626: `get_dashboard`'s panels now always carry a stable, real
        `id` (helio-mcp composes it from the dashboard record + /export
        snapshot and documents `id` as "the panel's real, non-remapped id" —
        no more falling back to an export snapshot's remapped `snapshotId`)."""
        dash = await self.get_dashboard(dashboard_id)
        panels = dash.get("panels", []) if isinstance(dash, dict) else []
        for p in panels:
            pid = p.get("id")
            if pid:
                await self.call("delete_panel", {"panelId": pid})
        return len(panels)

    async def cleanup_news_resources(self, type_prefix: str = "news_out_") -> dict:
        """Delete previous runs' news pipelines (cascades their Outputs) and
        sources. Matches any `news-*…-src-*` source, and any pipeline whose
        name starts with `news-` or produced a `news_out_*`-prefixed Output,
        so it also sweeps ad-hoc/probe resources. Idempotent.

        HEL-940/HEL-910: the DataType model (and `delete_data_type`) was
        retired outright by HEL-904 — a pipeline's Outputs are deleted by
        deleting the pipeline (`delete_pipeline` cascades its Outputs), not
        as a separate DataType-delete pass. `list_outputs`/`workspace_context`
        no longer carry a `dataTypes` field.

        Best-effort per resource: a source/pipeline a panel *outside* today's
        boards still binds to (a stray manual/scratch dashboard, say) 409s on
        delete — that must not abort cleanup for the rest of the workspace,
        since the board-building work this run already did is real and worth
        keeping."""
        deleted = {"sources": 0, "pipelines": 0}
        # Flat list tools, not get_workspace_context: that one fans out ~4
        # requests per pipeline (250+ on this workspace), which alone exhausts
        # helio's 120 req/60s window. And when its first lists are 429'd it can
        # crash the whole helio-mcp process (an un-awaited outputs fetch rejects
        # unhandled), killing the session for the rest of the run.
        pipelines = await self.call("list_pipelines")
        pipelines = pipelines if isinstance(pipelines, list) else []
        news_output_pipelines = {
            o.get("pipelineId") for o in await self._list_all("list_outputs")
            if (o.get("name") or "").startswith(type_prefix)
        }
        for p in pipelines:
            name = p.get("name", "")
            if name.startswith("news-") or p.get("id") in news_output_pipelines:
                try:
                    await self.call("delete_pipeline", {"pipelineId": p["id"]})
                    deleted["pipelines"] += 1
                except RuntimeError as e:
                    print(f"· cleanup: skipped pipeline {p['id']} ({name}): {e}",
                          file=sys.stderr)
        # Re-read: deleting a pipeline does not delete its source. Sweep any
        # `news-*…-src-*` source separately (covers sources whose pipeline
        # already failed to create, or was deleted in a prior partial run).
        for s in await self._list_all("list_data_sources"):
            name = s.get("name", "")
            if name.startswith("news-") and "-src-" in name:
                try:
                    await self.call("delete_data_source", {"dataSourceId": s["id"]})
                    deleted["sources"] += 1
                except RuntimeError as e:
                    print(f"· cleanup: skipped source {s['id']} ({name}): {e}",
                          file=sys.stderr)
        return deleted

    async def _list_all(self, tool: str) -> list[dict]:
        """Every entry of a paged list tool ({items, total, limit, offset})."""
        out: list[dict] = []
        while True:
            page = await self.call(tool, {"limit": 200, "offset": len(out)})
            batch = page.get("items", []) if isinstance(page, dict) else []
            out += batch
            total = page.get("total") if isinstance(page, dict) else None
            if not batch or total is None or len(out) >= total:
                return out


def _chain(steps: list[dict]) -> list[dict]:
    """Turn an ordered list of `{type, config}` transforms into create_pipeline's
    `steps[]` shape, explicitly CHAINED.

    HEL-913/HEL-914: in the transactional create-pipeline request a step whose
    `parentStepId` is absent hangs off the pipeline ROOT, not off the previous
    step in the array (`PipelineService.buildStepsAction`). Leaving it absent for
    every step therefore builds N parallel one-step branches instead of one
    N-step trunk — e.g. the monthly-series enricher's aggregate → sort would sort
    the RAW rows and never see `avg_value`. Each step past the first names its
    predecessor's `clientId`.
    """
    chained: list[dict] = []
    for i, step in enumerate(steps):
        spec = {
            "clientId": f"step{i}",
            "type": step["type"],
            "config": step.get("config", {}),
        }
        if i:
            spec["parentStepId"] = f"step{i - 1}"
        chained.append(spec)
    return chained


def _type_name(prefix: str, key: str) -> str:
    """helio DataType name — identifier-ish, `news_out_`-prefixed for cleanup, and
    stamped with the board prefix so the same data key (e.g. a ticker) built on two
    different boards doesn't collide on one shared output-type name."""
    stem = f"{prefix}-{key}".replace("news-", "", 1).replace("-", "_")
    return "news_out_" + stem
