"""Raw-YAML config and token/cost analytics dashboard routes.

Extracted from ``hermes_cli.web_server``; app state and helpers are late-bound through
:mod:`hermes_cli.web_deps` (cycle-safe, monkeypatch-friendly).
"""

import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

import hermes_yaml as yaml
from fastapi import APIRouter, HTTPException, Query, Request

from hermes_cli.config import get_config_path, read_raw_config
from hermes_cli.web_deps import late
from hermes_cli.web_routers._common import (
    config_write_allowed_or_409, corrupt_store_as_status, http_failure, on_profile_pool,
)
from hermes_cli.web_server_profiles import (
    _approval_mode_of, _aux_task_summary, _aux_usage_rows, _broadcast_gateway_session_info, _is_other_profile, _merge_aux_into_by_model,
)
from hermes_cli.web_models import RawConfigUpdate

router = APIRouter()

# Late-bound so a test's monkeypatch on the owning module wins at call time.
_open_session_db_for_profile = late("_open_session_db_for_profile", "hermes_cli.web_server_sessions")
_session_db_path_for_profile = late("_session_db_path_for_profile", "hermes_cli.web_server_sessions")
_profile_scope = late("_profile_scope", "hermes_cli.web_server_profiles")
save_config = late("save_config", "hermes_cli.config")

# ── Raw YAML config ──────────────────────────────────────────────────────────


@router.get("/api/config/raw")
async def get_config_raw(profile: Optional[str] = None):
    """Raw config.yaml text plus its resolved path.

    ``path`` is resolved inside ``_profile_scope`` so the Config page header
    shows the file the switched profile actually reads/writes — /api/status's
    ``config_path`` is machine-global and always reports the dashboard
    process's own profile, which is wrong under the global profile switcher.
    """
    def _run():
        from hermes_cli.config_backend import supports_file_tooling
        if not supports_file_tooling():
            # The raw editor shows the file's bytes; a non-file backend has no file.
            raise HTTPException(status_code=409, detail="This config backend has no raw config file")
        with _profile_scope(profile):
            path = get_config_path()
        if not path.exists():  # config-reader: ok — file tooling (gated above)
            return {"yaml": "", "path": str(path)}
        return {"yaml": path.read_text(encoding="utf-8-sig"), "path": str(path)}  # config-reader: ok — file tooling (gated above)

    return await on_profile_pool(_run)


@router.put("/api/config/raw")
async def update_config_raw(body: RawConfigUpdate, profile: Optional[str] = None):
    def _run():
        try:
            parsed = yaml.safe_load(body.yaml_text)
        except yaml.YAMLError as e:
            raise HTTPException(status_code=400, detail=f"Invalid YAML: {e}")
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="YAML must be a mapping")
        with _profile_scope(body.profile or profile):
            config_write_allowed_or_409("save configuration")
            # Full-document replacement: the editor owns the whole file; never
            # merge omitted sections back from disk.
            # See #62723.
            approvals_mode_changed = _approval_mode_of(parsed) != _approval_mode_of(read_raw_config())
            save_config(parsed, merge_existing=False)
        # Same indicator refresh as the schema-driven save.
        if approvals_mode_changed and not _is_other_profile(body.profile or profile):
            _broadcast_gateway_session_info()
        return {"ok": True}

    with http_failure("PUT /api/config/raw failed", 500, detail="Internal server error"):
        return await asyncio.to_thread(_run)


# Per-state.db tool/skill tallies (agent/insights_usage_cache.py), keyed by the
# file's identity so a replaced or restored state.db starts cold. Persisted to a
# sidecar beside state.db (cache/usage-tallies.json) so a dashboard restart does
# not put the first Usage open back on a full message scan.
_usage_caches: dict[tuple, Any] = {}
_usage_caches_lock = threading.Lock()


_USAGE_FOREGROUND_BUDGET_S = 2.5


def _make_offlock_usage_cache(store_path: str, db_identity: tuple[int, int]):
    """SessionUsageCache subclass that snapshots under ``self._lock`` and writes the JSON
    sidecar strictly OUTSIDE ``self._lock`` so concurrent readers never stall behind disk I/O."""
    from agent.insights_usage_cache import SessionUsageCache, _CHUNK, _WINDOW_ALL, _WINDOW_WITH_SOURCE

    class _OffLockSaveSessionUsageCache(SessionUsageCache):
        def collect(self, conn, cutoff: float, source: Optional[str] = None) -> tuple[list[dict], list[dict]]:
            pending_payload: Optional[dict[str, Any]] = None
            with self._lock:
                if not self._loaded:
                    self._loaded = True
                    self._load()
                sql, params = (_WINDOW_WITH_SOURCE, (cutoff, source)) if source else (_WINDOW_ALL, (cutoff,))
                window = {row[0]: (row[1], row[2]) for row in conn.execute(sql, params).fetchall()}
                stale = [
                    sid for sid, fp in window.items()
                    if (entry := self._entries.get(sid)) is None or entry.fingerprint != fp
                ]
                if len(self._entries) + len(stale) > self.max_entries:
                    self._entries.clear()
                    stale = list(window)
                for start in range(0, len(stale), _CHUNK):
                    self._tally_chunk(conn, {sid: window[sid] for sid in stale[start:start + _CHUNK]})
                self.last_refreshed = len(stale)
                if stale:
                    self._dirty = True
                if self._dirty and time.monotonic() - self._saved_at >= self.SAVE_INTERVAL_S:
                    self._saved_at = time.monotonic()
                    if self._store_path:
                        pending_payload = {
                            "version": self.STORE_VERSION,
                            "db": self._db_identity,
                            "entries": {
                                sid: [
                                    t.fingerprint[0],
                                    t.fingerprint[1],
                                    list(t.tool_names.items()),
                                    list(t.call_names.items()),
                                    [[name, list(entry)] for name, entry in t.skills.items()],
                                ]
                                for sid, t in self._entries.items()
                            },
                        }
                    self._dirty = False
                result = self._aggregate(window)
            if pending_payload is not None and self._store_path:
                self._write_payload_offlock(pending_payload)
            return result

        def _write_payload_offlock(self, payload: dict[str, Any]) -> None:
            tmp = None
            try:
                directory = os.path.dirname(self._store_path)
                os.makedirs(directory, mode=0o700, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".usage-tallies-", dir=directory)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, separators=(",", ":"))
                os.replace(tmp, self._store_path)
                tmp = None
            except Exception as exc:  # health: allow BLE001 -- sidecar persistence is best-effort
                import logging as _logging
                _logging.getLogger(__name__).debug("usage tally sidecar not saved (%s): %s", self._store_path, type(exc).__name__)
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass

    return _OffLockSaveSessionUsageCache(store_path=store_path, db_identity=db_identity)


def _usage_cache_for(profile: Optional[str]):
    path = _session_db_path_for_profile(profile)
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (os.path.abspath(path), st.st_dev, st.st_ino)
    with _usage_caches_lock:
        cache = _usage_caches.get(key)
        if cache is None:
            store = os.path.join(os.path.dirname(key[0]), "cache", "usage-tallies.json")
            cache = _usage_caches[key] = _make_offlock_usage_cache(store, (st.st_dev, st.st_ino))
        return cache


# Aux counter -> the totals key it adds to. Aux calls never write the sessions
# counters (record_auxiliary_usage), so totals/daily summed from sessions alone
# leave out spend that by_model already shows, and the per-model rows add up to
# more than the stated total (Hermex Usage G-4). Sessions are not counted: an aux
# call happens inside a session the sessions query already counted.
_AUX_TOTALS_KEYS = {
    "input_tokens": "total_input",
    "output_tokens": "total_output",
    "cache_read_tokens": "total_cache_read",
    "reasoning_tokens": "total_reasoning",
    "estimated_cost": "total_estimated_cost",
    "api_calls": "total_api_calls",
}


def _add_aux_to_totals(totals: dict[str, Any], aux_rows: list[dict[str, Any]]) -> None:
    """Add aux usage onto a sessions-derived totals row, in place."""
    for aux in aux_rows:
        for key, total_key in _AUX_TOTALS_KEYS.items():
            totals[total_key] = (totals.get(total_key) or 0) + (aux.get(key) or 0)


def _aux_daily_rows(persistence, cutoff: float) -> list[dict[str, Any]]:
    """Aux usage per local calendar day of the owning session's start, the same
    day key the sessions-derived ``daily`` rows use. [] on a pre-task-column DB."""
    try:
        from persistence.conversation.usage import AUXILIARY_USAGE_TASKS

        holder = persistence._bound_store().holder()
        return [dict(row) for row in holder._read_all("""
            SELECT date(s.started_at, 'unixepoch', 'localtime') as day,
                   SUM(u.input_tokens) as input_tokens,
                   SUM(u.output_tokens) as output_tokens,
                   SUM(u.cache_read_tokens) as cache_read_tokens,
                   SUM(u.reasoning_tokens) as reasoning_tokens,
                   COALESCE(SUM(u.estimated_cost_usd), 0) as estimated_cost,
                   SUM(COALESCE(u.api_call_count, 0)) as api_calls
            FROM session_model_usage u
            JOIN sessions s ON s.id = u.session_id
            WHERE s.started_at > ? AND u.task IN (SELECT value FROM json_each(?))
            GROUP BY day
        """, (cutoff, json.dumps(sorted(AUXILIARY_USAGE_TASKS))))]
    except sqlite3.OperationalError:
        return []


def _add_aux_to_daily(daily: list[dict[str, Any]], aux_daily: list[dict[str, Any]]) -> list[dict[str, Any]]:
    index = {row.get("day"): row for row in daily}
    for aux in aux_daily:
        row = index.get(aux.get("day"))
        if row is None:  # defensive: every aux row joins a session, so its day already exists
            row = index[aux.get("day")] = {"day": aux.get("day"), "actual_cost": 0, "sessions": 0}
            daily.append(row)
        for key in _AUX_TOTALS_KEYS:
            row[key] = (row.get(key) or 0) + (aux.get(key) or 0)
    return sorted(daily, key=lambda r: r.get("day") or "")


def _get_usage_analytics(days: int = 30, profile: Optional[str] = None):
    from agent.insights import InsightsEngine

    persistence = _open_session_db_for_profile(profile, read_only=True)
    try:
        cutoff = time.time() - (days * 86400)
        analytics = persistence.usage_analytics
        # Local calendar day, per-row (DST-correct), the same day /insights uses (agent/insights.py).
        daily = analytics.daily_usage(started_after=cutoff)

        by_model = analytics.session_usage_by_model(started_after=cutoff)

        # Fold in auxiliary usage (vision, compression, ...) from session_model_usage.
        # Aux calls never touch the sessions counters, so this is add-only — no double count.
        # Without it the models list shows only the main agent model even when aux models are actively
        # burning tokens (issue #23270).
        aux_rows = _aux_usage_rows(persistence, cutoff)
        by_model = _merge_aux_into_by_model(by_model, aux_rows)

        totals = analytics.session_usage_totals(started_after=cutoff)
        aux_daily = _aux_daily_rows(persistence, cutoff)
        daily = _add_aux_to_daily(daily, aux_daily)
        _add_aux_to_totals(totals, aux_daily)
        usage = InsightsEngine(None, persistence=persistence).get_usage_breakdown(
            days=days, cache=_usage_cache_for(profile))

        return {
            "daily": daily,
            "by_model": by_model,
            "by_task": _aux_task_summary(aux_rows),  # "what is compression costing me"
            "totals": totals,
            "period_days": days,
            "skills": usage["skills"],
            "tools": usage["tools"],  # per-tool-name counts; desktop aggregates per toolset
        }
    finally:
        persistence.close()


def _usage_db_generation(db_path) -> tuple[Any, ...]:
    from pathlib import Path
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    from hermes_cli.web_swr_cache import WEB_SWR_CACHE

    p = Path(db_path)
    try:
        st = p.stat()
        ident: Any = (st.st_dev, st.st_ino)
    except FileNotFoundError:
        ident = None
    except OSError:
        ident = object()
    ver = sqlite_data_version_token(p) if ident is not None else None
    return (WEB_SWR_CACHE.route_epoch("/api/analytics/usage"), ident, ver)


@router.get("/api/analytics/usage")
async def get_usage_analytics(
    days: int = Query(30, ge=1, le=365),
    profile: Optional[str] = None,
    request: Request = None,  # type: ignore[assignment]  # None when awaited in-process
):
    """``days`` is clamped to 1-365 (idea from #74778): huge or non-positive
    values would force expensive full-history SQL and InsightsEngine work, or
    produce empty/inverted time windows. The UI only offers 7/30/90-day
    presets."""
    from hermes_cli.web_swr_cache import (
        SwrRepresentationKey,
        WEB_SWR_CACHE,
        canonical_args,
        verify_request_scope,
        workspace_scope_id,
    )

    # Auth MUST be verified BEFORE cache lookup.
    scope = verify_request_scope(request)
    db_path = _session_db_path_for_profile(profile)

    with corrupt_store_as_status(db_path):
        data_gen = await asyncio.to_thread(_usage_db_generation, db_path)
        cache_key = SwrRepresentationKey(
            route="/api/analytics/usage",
            operation="get_usage_analytics",
            scope=scope,
            workspace=workspace_scope_id(profile, str(db_path)),
            args=canonical_args(days=int(days), profile=(profile or "").strip()),
            data_generation=data_gen,
        )

        async def _build() -> dict[str, Any]:
            return await asyncio.to_thread(_get_usage_analytics, days, profile)

        return await WEB_SWR_CACHE.get_or_fetch(
            cache_key,
            _build,
            fresh_ttl_s=10.0,
            stale_ttl_s=60.0,
            foreground_budget_s=_USAGE_FOREGROUND_BUDGET_S,
            is_complete=lambda v: isinstance(v, dict) and "totals" in v and "daily" in v,
        )


_USAGE_KEYS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens",
    "estimated_cost", "actual_cost", "api_calls", "tool_calls",
)


def _has_usage(row: dict[str, Any]) -> bool:
    return any((row.get(key) or 0) != 0 for key in _USAGE_KEYS)


def _fold_session_only_rows(raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold model rows that carry no billing_provider and no usage into the single
    accounted provider row for that model.

    Session rows can be created before the first billable call finishes; if that early row
    records only the model name while a later row has real accounting, the Models page used
    to show a duplicate "0 tokens / — API calls" card. Only folds when ownership is
    unambiguous (exactly one provider row).
    """
    rows_by_model: dict[str, list[dict[str, Any]]] = {}
    for row in raw_rows:
        rows_by_model.setdefault(row.get("model") or "", []).append(row)

    rows: list[dict[str, Any]] = []
    for model_rows in rows_by_model.values():
        provider_rows = [r for r in model_rows if r.get("billing_provider")]
        if len(provider_rows) != 1:
            rows.extend(model_rows)
            continue
        target = provider_rows[0]
        for row in model_rows:
            if row is target or row.get("billing_provider") or _has_usage(row):
                continue
            target["sessions"] = (target.get("sessions") or 0) + (row.get("sessions") or 0)
            target["last_used_at"] = max(target.get("last_used_at") or 0, row.get("last_used_at") or 0)
            total_tokens = (target.get("input_tokens") or 0) + (target.get("output_tokens") or 0)
            sessions = target.get("sessions") or 0
            target["avg_tokens_per_session"] = total_tokens / sessions if sessions else 0
        rows.append(target)
        rows.extend(
            r for r in model_rows
            if r is not target and (r.get("billing_provider") or _has_usage(r))
        )
    return rows


def _model_capabilities(provider: str, model_name: str) -> dict:
    """models.dev capability metadata for the card; {} when unknown or lookup fails."""
    try:
        from agent.models_dev import get_model_capabilities
        mc = get_model_capabilities(provider=provider, model=model_name)
    except Exception:
        return {}
    if mc is None:
        return {}
    return {
        "supports_tools": mc.supports_tools,
        "supports_vision": mc.supports_vision,
        "supports_reasoning": mc.supports_reasoning,
        "context_window": mc.context_window,
        "max_output_tokens": mc.max_output_tokens,
        "model_family": mc.model_family,
    }


_AUX_SUMMED_KEYS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens", "estimated_cost", "api_calls",
)


def _merge_aux_into_rows(raw_rows: list[dict[str, Any]], aux_rows: list[dict[str, Any]]) -> None:
    """Add auxiliary usage onto the matching (model, billing_provider) row in place.

    Aux calls happen inside sessions the sessions-derived row already counted, so
    ``sessions`` is never added onto an existing row; only an aux-only pair (no
    sessions-derived row) gets a new row that carries its own session count.
    """
    index: dict[tuple, dict[str, Any]] = {
        (row.get("model") or "", row.get("billing_provider") or ""): row
        for row in raw_rows
    }
    for aux in aux_rows:
        key = (aux.get("model") or "unknown", aux.get("billing_provider") or "")
        target: dict[str, Any] | None = index.get(key)
        if target is None:
            target = {
                "model": key[0],
                "billing_provider": key[1],
                **{k: 0 for k in _AUX_SUMMED_KEYS},
                "actual_cost": 0,
                "sessions": aux.get("sessions") or 0,
                "tool_calls": 0,
                "last_used_at": None,
                "avg_tokens_per_session": 0,
            }
            index[key] = target
            raw_rows.append(target)
        for k in _AUX_SUMMED_KEYS:
            target[k] = (target.get(k) or 0) + (aux.get(k) or 0)
        if aux.get("last_used_at") is not None:
            target["last_used_at"] = max(target.get("last_used_at") or 0, aux["last_used_at"])
        sessions = target.get("sessions") or 0
        if sessions:
            target["avg_tokens_per_session"] = (
                (target.get("input_tokens") or 0) + (target.get("output_tokens") or 0)
            ) / sessions


_MODEL_CARD_KEYS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens",
    "estimated_cost", "actual_cost", "sessions", "api_calls", "tool_calls",
    "last_used_at", "avg_tokens_per_session",
)


def _attach_tool_calls(persistence, cutoff: float, raw_rows: list[dict[str, Any]]) -> None:
    """Fill the ``tool_calls`` card metric for per-call rows, in place.

    Tool calls are session-level data (``sessions.tool_call_count``), not per API
    call, so they cannot come from the per-call usage rows. Attribute each
    session-window (model, billing_provider) tool-call total to the card of the
    pair its sessions row records — the session's last active route — falling
    back to any card of that model when the pair has no per-call row (route
    switched after the last call). Never zeroes the metric (#71778).
    """
    pair_rows = persistence.usage_analytics.session_tool_calls_by_route(started_after=cutoff)
    by_pair = {
        (r.get("model") or "", r.get("billing_provider") or ""): r.get("tool_calls") or 0
        for r in pair_rows
    }
    index: dict[tuple, dict[str, Any]] = {}
    by_model: dict[str, list[dict[str, Any]]] = {}
    for row in raw_rows:
        row["tool_calls"] = 0
        index.setdefault((row["model"], row.get("billing_provider") or ""), row)
        by_model.setdefault(row["model"], []).append(row)
    for (model, provider), calls in by_pair.items():
        target = index.get((model, provider)) or (by_model.get(model) or [None])[0]
        if target is not None:
            target["tool_calls"] += calls


def _get_models_analytics(days: int = 30, profile: Optional[str] = None):
    """Per-model token/cost/session breakdown plus models.dev capability metadata."""
    from persistence.core.errors import TransientStoreError

    persistence = _open_session_db_for_profile(profile, read_only=True)
    try:
        cutoff = time.time() - (days * 86400)
        analytics = persistence.usage_analytics

        # Main usage from session_model_usage: every API call's delta lands there
        # with the model/provider active at call time, so a mid-session /model
        # switch (or a silent fallback rewrite) splits across the pairs that
        # actually ran. The sessions table keeps only the final pair, and
        # grouping it attributed the whole session to it (#71778). Insights
        # (_compute_model_breakdown) reads the same table.
        try:
            raw_rows = analytics.call_usage_by_route(started_after=cutoff)
        except TransientStoreError:
            raw_rows = []
        if not raw_rows:
            # No per-call rows in the window (pre-table DB): fall back to the
            # sessions aggregate, which for those sessions is the only source.
            raw_rows = analytics.session_usage_by_route(started_after=cutoff)
        else:
            _attach_tool_calls(persistence, cutoff, raw_rows)

        # Aux usage (vision/compression/title/approval/...) is folded into the
        # (model, provider) row the sessions query already produced. #23270 made
        # aux-only models visible; _aux_usage_rows groups by (model, task,
        # provider), so appending each row emitted one card per aux task beside
        # the main card, and their session counts summed past
        # totals.total_sessions (#89631). Only a pair with no sessions-derived
        # row becomes a new row, carrying its own session count.
        aux_rows = _aux_usage_rows(persistence, cutoff)
        _merge_aux_into_rows(raw_rows, aux_rows)

        rows = _fold_session_only_rows(raw_rows)
        rows.sort(
            key=lambda r: (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0),
            reverse=True,
        )

        models = [
            {
                "model": row["model"],
                "provider": row.get("billing_provider") or "",
                **{key: row[key] for key in _MODEL_CARD_KEYS},
                "capabilities": _model_capabilities(row.get("billing_provider") or "", row["model"]),
            }
            for row in rows
        ]

        totals = analytics.session_usage_totals(started_after=cutoff, model_rows_only=True)
        _add_aux_to_totals(totals, _aux_daily_rows(persistence, cutoff))
        # Counted over the same merged row set the cards come from, so a model
        # reached only through auxiliary usage is in the header as well as on
        # the page (#89631).
        totals["distinct_models"] = len({row["model"] for row in rows})

        return {"models": models, "totals": totals, "period_days": days}
    finally:
        persistence.close()


@router.get("/api/analytics/models")
async def get_models_analytics(
    days: int = Query(30, ge=1, le=365),
    profile: Optional[str] = None,
):
    """Return model analytics without blocking the serving event loop."""
    with corrupt_store_as_status(_session_db_path_for_profile(profile)):
        return await asyncio.to_thread(_get_models_analytics, days, profile)
