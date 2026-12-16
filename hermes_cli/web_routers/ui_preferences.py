"""``/api/ui-preferences``: the Webapp's door to this machine's UI preferences store (#145213).

Thin HTTP over :mod:`hermes_cli.ui_preferences`. The store belongs to the machine serving the
Webapp, so every browser and origin that opens it reads and writes the same document native
Desktop on this machine uses (through its preload capability, not this route). Mounted only on
surfaces whose policy names ``ui_preferences`` (404 elsewhere) and, like every ``/api/`` route,
only past the session-token / sign-in gate.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from hermes_cli import ui_preferences

router = APIRouter()


class PreferencesPatch(BaseModel):
    #: Per-key changes; ``null`` deletes the key (the renderer's "back to default").
    values: dict[str, Optional[str]] = Field(default_factory=dict)
    #: Last store values the caller knew before editing JSON list/record keys, for lock-atomic rebase.
    bases: dict[str, Optional[str]] = Field(default_factory=dict)
    #: This browser's first contact with the store generation: adds only the keys the store
    #: lacks, never overwriting or deleting one.
    seed: bool = False


def _ui_prefs_generation():
    from hermes_cli.web_swr_cache import WEB_SWR_CACHE

    stamp = None
    path_fn = getattr(ui_preferences, "preferences_path", None)
    if callable(path_fn):
        try:
            st = path_fn().stat()
            stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            stamp = None
    return (WEB_SWR_CACHE.route_epoch("/api/ui-preferences"), stamp, id(ui_preferences.read_preferences))


@router.get("/api/ui-preferences")
def get_ui_preferences(request: Request = None) -> dict:  # type: ignore[assignment]  # None when called in-process
    from hermes_cli.web_swr_cache import (
        SwrRepresentationKey,
        WEB_SWR_CACHE,
        verify_request_scope,
        workspace_scope_id,
    )

    scope = verify_request_scope(request)
    cache_key = SwrRepresentationKey(
        route="/api/ui-preferences",
        operation="get_ui_preferences",
        scope=scope,
        workspace=workspace_scope_id(),
        data_generation=_ui_prefs_generation(),
    )

    def _read() -> dict:
        try:
            return ui_preferences.read_preferences()
        except ui_preferences.PreferencesBusy as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    return WEB_SWR_CACHE.get_sync_or_build(
        cache_key,
        _read,
        fresh_ttl_s=5.0,
        stale_ttl_s=30.0,
        is_complete=lambda v: isinstance(v, dict),
    )


@router.patch("/api/ui-preferences")
def patch_ui_preferences(body: PreferencesPatch) -> dict:
    from hermes_cli.web_swr_cache import WEB_SWR_CACHE

    try:
        result = ui_preferences.write_preferences(body.values, seed=body.seed, bases=body.bases or None)
    except ui_preferences.PreferencesError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ui_preferences.PreferencesBusy as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    WEB_SWR_CACHE.bump_epoch("/api/ui-preferences")
    return result
