"""Deterministic tests for U12: opt-in inactivity auto-settle and settled-to-archived aging."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import session_retention
from hermes_cli import web_server_sessions as wss
from hermes_cli.config_defaults import DEFAULT_CONFIG
from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_messages, seed_session

DAY = 86400.0


def _open_store(tmp_path: Path):
    home = tmp_path / "hermes-home"
    home.mkdir(parents=True, exist_ok=True)
    return open_persistence(profile_scope(home=home))


def _update_session(store, sid: str, **columns) -> None:
    keys = list(columns.keys())
    assignments = ", ".join(f"{key} = ?" for key in keys)
    values = [columns[key] for key in keys]

    def _write(conn):
        conn.execute(f"UPDATE sessions SET {assignments} WHERE id = ?", (*values, sid))

    raw_holder(store)._execute_write(_write)


def _seed_aged(store, sid: str, *, age_days: float, source: str = "desktop", now: float, **columns) -> None:
    stamp = now - age_days * DAY
    seed_session(store, sid, source)
    fields = {"started_at": stamp, "last_activity_at": stamp, **columns}
    _update_session(store, sid, **fields)


def test_default_off_auto_settle_is_noop(tmp_path):
    sessions_defaults = DEFAULT_CONFIG["sessions"]
    assert sessions_defaults["auto_settle_after_days"] is None
    assert sessions_defaults["auto_archive_settled_after_days"] is None
    assert sessions_defaults["auto_settle_by_project"] == {}
    assert session_retention.auto_archive_kwargs_from_config(sessions_defaults) is None

    now = time.time()
    with _open_store(tmp_path) as store:
        _seed_aged(store, "old-chat", age_days=45, now=now)
        res = session_retention.run_auto_archive(store, idle_days=None, min_interval_hours=0)
        assert res == {"skipped": False, "archived": 0}
        row = session_row(store, "old-chat")
        assert row["settled"] == 0
        assert row["archived"] == 0


def test_auto_settle_respects_cutoff_and_bumps_revisions_across_lineage(tmp_path):
    now = time.time()
    with _open_store(tmp_path) as store:
        _seed_aged(store, "stale-user", age_days=10, now=now)
        _seed_aged(store, "fresh-user", age_days=2, now=now)
        _seed_aged(store, "recent-heartbeat", age_days=20, now=now, last_activity_at=now - 1 * DAY)
        _seed_aged(store, "recent-message", age_days=20, now=now)
        seed_messages(store, "recent-message", {"role": "user", "content": "still active", "timestamp": now - 1 * DAY})

        # Compressed lineage: parent (compression-ended) -> active tip, both aged 10 days.
        _seed_aged(store, "lin-root", age_days=12, now=now, ended_at=now - 11 * DAY, end_reason="compression")
        _seed_aged(store, "lin-tip", age_days=10, now=now, parent_session_id="lin-root")

        rev_before_single = session_row(store, "stale-user")["runtime_revision"]
        rev_before_root = session_row(store, "lin-root")["runtime_revision"]
        rev_before_tip = session_row(store, "lin-tip")["runtime_revision"]
        list_rev_before = int(store.state_meta.get("sessions_list_revision") or 0)

        res = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7,
        )
        assert res == {"skipped": False, "archived": 0, "settled": 2}

        stale = session_row(store, "stale-user")
        assert stale["settled"] == 1
        assert stale["settled_at"] is not None and stale["settled_at"] >= now - 5
        assert stale["settle_after_run"] is None
        assert stale["runtime_revision"] == rev_before_single + 1

        root = session_row(store, "lin-root")
        tip = session_row(store, "lin-tip")
        assert root["settled"] == 1 and tip["settled"] == 1
        assert root["runtime_revision"] == rev_before_root + 1
        assert tip["runtime_revision"] == rev_before_tip + 1

        for untouched in ("fresh-user", "recent-heartbeat", "recent-message"):
            assert session_row(store, untouched)["settled"] == 0, untouched

        list_rev_after = int(store.state_meta.get("sessions_list_revision") or 0)
        assert list_rev_after > list_rev_before


def test_auto_settle_respects_unsettled_at_manual_reopen(tmp_path):
    now = time.time()
    with _open_store(tmp_path) as store:
        _seed_aged(store, "reopened-recently", age_days=20, now=now, unsettled_at=now - 2 * DAY)
        _seed_aged(store, "reopened-long-ago", age_days=20, now=now, unsettled_at=now - 10 * DAY)

        res = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7,
        )
        assert res["settled"] == 1
        assert session_row(store, "reopened-recently")["settled"] == 0
        assert session_row(store, "reopened-long-ago")["settled"] == 1


def test_auto_settle_skips_protected_busy_and_ask_bearing_sessions(tmp_path, monkeypatch):
    now = time.time()
    with _open_store(tmp_path) as store:
        _seed_aged(store, "eligible", age_days=14, now=now)
        _seed_aged(store, "pinned-chat", age_days=14, now=now, pinned=1)
        _seed_aged(store, "archived-chat", age_days=14, now=now, archived=1)
        _seed_aged(store, "already-settled", age_days=14, now=now, settled=1, settled_at=now - 3 * DAY)
        _seed_aged(store, "hidden-chat", age_days=14, now=now, hidden=1)
        _seed_aged(store, "bot-chat", age_days=14, now=now, hidden=1, title=CANONICAL_BOT_CHAT_TITLE)
        _seed_aged(store, "armed-sar", age_days=14, now=now, settle_after_run="adm:1:a1")
        _seed_aged(store, "delegate-chat", age_days=14, now=now, model_config=json.dumps({"_delegate_from": "parent"}))
        _seed_aged(store, "cron-inbox-chat", age_days=14, now=now, model_config=json.dumps({"cron_inbox": {"job_id": "j1"}}))
        for src in ("cron", "kanban", "tool", "oneshot", "subagent"):
            _seed_aged(store, f"src-{src}", age_days=14, source=src, now=now)

        _seed_aged(store, "busy-admission", age_days=14, now=now)
        _seed_aged(store, "busy-worker", age_days=14, now=now)
        _seed_aged(store, "busy-lease", age_days=14, now=now)
        _seed_aged(store, "open-gateway-ask", age_days=14, now=now)
        _seed_aged(store, "open-sidecar-ask", age_days=14, now=now)

        def _seed_busy(conn):
            conn.execute(
                "INSERT INTO session_admissions "
                "(admission_id, request_id, principal_id, target_session_id, lineage_json, "
                " payload_json, payload_digest, intent, status) "
                "VALUES ('adm-1', 'req-1', 'u1', 'busy-admission', '[]', '{}', 'dig', 'queue', 'queued')",
            )
            conn.execute(
                "INSERT INTO worker_executions "
                "(execution_id, session_id, kind, owner_epoch, generation, status, adoption_digest) "
                "VALUES ('wk-1', 'busy-worker', 'child', 1, 1, 'running', 'dig')",
            )
            conn.execute(
                "INSERT INTO session_turn_leases (conversation_id, holder, acquired_at, expires_at) "
                "VALUES ('busy-lease', ?, ?, ?)",
                (f"sidecar:{os.getpid()}:test", now, now + 300),
            )

        raw_holder(store)._execute_write(_seed_busy)

        import tui_gateway.server_requests as sidecar_requests
        monkeypatch.setattr(
            sidecar_requests,
            "has_pending_human_for_stored",
            lambda ids: "open-sidecar-ask" in set(ids),
        )

        res = session_retention.run_auto_archive(
            store,
            idle_days=None,
            min_interval_hours=0,
            auto_settle_after_days=7,
            has_open_ask=lambda ids: "open-gateway-ask" in set(ids),
        )
        assert res["settled"] == 1
        assert session_row(store, "eligible")["settled"] == 1

        protected = (
            "pinned-chat", "archived-chat", "hidden-chat", "bot-chat",
            "armed-sar", "delegate-chat", "cron-inbox-chat",
            "src-cron", "src-kanban", "src-tool", "src-oneshot", "src-subagent",
            "busy-admission", "busy-worker", "busy-lease", "open-gateway-ask", "open-sidecar-ask",
        )
        for sid in protected:
            assert session_row(store, sid)["settled"] == 0, f"{sid} should not have auto-settled"
        assert session_row(store, "already-settled")["settled_at"] == pytest.approx(now - 3 * DAY)

    # Visible compressed continuation tip carrying the canonical Bot Chat title is also protected.
    with _open_store(tmp_path / "bot-visible") as store:
        _seed_aged(store, "bot-chat-visible", age_days=14, now=now, hidden=0, title=CANONICAL_BOT_CHAT_TITLE)
        res = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7,
        )
        assert res["settled"] == 0
        assert session_row(store, "bot-chat-visible")["settled"] == 0


def test_auto_settle_enforces_50_row_batch_cap_per_pass(tmp_path):
    now = time.time()
    with _open_store(tmp_path) as store:
        # 5 very old pinned chats must not consume the 50-row cap.
        for idx in range(5):
            _seed_aged(store, f"pin-{idx:02d}", age_days=90 + idx, now=now, pinned=1)
        for idx in range(60):
            _seed_aged(store, f"chat-{idx:02d}", age_days=10 + idx * 0.1, now=now)

        pass1 = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7,
        )
        assert pass1["settled"] == 50

        pass2 = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7,
        )
        assert pass2["settled"] == 10

        pass3 = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7,
        )
        assert pass3["settled"] == 0

        for idx in range(5):
            assert session_row(store, f"pin-{idx:02d}")["settled"] == 0


def test_auto_settle_per_project_overrides_by_id_and_path(tmp_path):
    now = time.time()
    fast_repo = tmp_path / "work" / "fast-repo"
    fast_pkg = fast_repo / "pkg"
    disabled_sub = fast_repo / "pinned-sub"

    by_project = {
        "proj-fast": 3,
        "proj-none": None,
        "proj-false": False,
        str(fast_repo): 2,
        str(disabled_sub): 0,
    }

    with _open_store(tmp_path) as store:
        _seed_aged(store, "fast-by-id", age_days=5, now=now, project_id="proj-fast")
        _seed_aged(store, "disabled-none", age_days=30, now=now, project_id="proj-none")
        _seed_aged(store, "disabled-false", age_days=30, now=now, project_id="proj-false")
        _seed_aged(store, "fast-by-path", age_days=4, now=now, cwd=str(fast_pkg))
        _seed_aged(store, "disabled-subpath", age_days=30, now=now, cwd=str(disabled_sub))
        _seed_aged(store, "global-too-young", age_days=10, now=now)
        _seed_aged(store, "global-old", age_days=20, now=now)

        res = session_retention.run_auto_archive(
            store,
            idle_days=None,
            min_interval_hours=0,
            auto_settle_after_days=14,
            auto_settle_by_project=by_project,
        )
        assert res["settled"] == 3
        for sid in ("fast-by-id", "fast-by-path", "global-old"):
            assert session_row(store, sid)["settled"] == 1, sid
        for sid in ("disabled-none", "disabled-false", "disabled-subpath", "global-too-young"):
            assert session_row(store, sid)["settled"] == 0, sid

    # Project-only opt-in when global default is None.
    with _open_store(tmp_path / "project-only") as store:
        _seed_aged(store, "in-proj", age_days=5, now=now, project_id="proj-optin")
        _seed_aged(store, "outside-proj", age_days=30, now=now)

        res = session_retention.run_auto_archive(
            store,
            idle_days=None,
            min_interval_hours=0,
            auto_settle_after_days=None,
            auto_settle_by_project={"proj-optin": 3},
        )
        assert res["settled"] == 1
        assert session_row(store, "in-proj")["settled"] == 1
        assert session_row(store, "outside-proj")["settled"] == 0


def test_auto_archive_settled_after_days_ages_settled_and_clears_settled_state(tmp_path):
    now = time.time()
    with _open_store(tmp_path) as store:
        _seed_aged(store, "settled-old", age_days=50, now=now, settled=1, settled_at=now - 40 * DAY)
        _seed_aged(store, "settled-recent", age_days=50, now=now, settled=1, settled_at=now - 5 * DAY)
        _seed_aged(store, "settled-ask", age_days=50, now=now, settled=1, settled_at=now - 40 * DAY)
        _seed_aged(store, "active-old", age_days=50, now=now)

        rev_before = session_row(store, "settled-old")["runtime_revision"]
        res = session_retention.run_auto_archive(
            store,
            idle_days=None,
            min_interval_hours=0,
            auto_archive_settled_after_days=30,
            has_open_ask=lambda ids: "settled-ask" in set(ids),
        )
        assert res == {"skipped": False, "archived": 1, "archived_settled": 1}

        aged = session_row(store, "settled-old")
        assert aged["archived"] == 1
        assert aged["auto_archived"] == 1
        assert aged["settled"] == 0
        assert aged["settled_at"] is None
        assert aged["settle_after_run"] is None
        assert aged["runtime_revision"] == rev_before + 1

        assert session_row(store, "settled-recent")["archived"] == 0
        assert session_row(store, "settled-recent")["settled"] == 1
        assert session_row(store, "settled-ask")["archived"] == 0
        assert session_row(store, "active-old")["archived"] == 0

    # Batch cap of 50 on settled-to-archived aging.
    with _open_store(tmp_path / "batch") as store:
        for idx in range(55):
            _seed_aged(
                store, f"s-{idx:02d}", age_days=60, now=now,
                settled=1, settled_at=now - (35 + idx * 0.1) * DAY,
            )
        p1 = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_archive_settled_after_days=30,
        )
        p2 = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_archive_settled_after_days=30,
        )
        assert p1["archived_settled"] == 50 and p1["archived"] == 50
        assert p2["archived_settled"] == 5 and p2["archived"] == 5


def test_serve_sweep_runs_when_only_auto_settle_enabled(tmp_path, monkeypatch):
    home = tmp_path / "profile-settle"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(
        "sessions:\n"
        "  auto_archive: false\n"
        "  auto_settle_after_days: 7\n"
        "  min_interval_hours: 0\n",
        encoding="utf-8",
    )
    now = time.time()
    with open_persistence(profile_scope(home=home)) as store:
        _seed_aged(store, "stale-chat", age_days=10, now=now)

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(wss, "_session_db_path_for_profile", lambda _profile: home / "state.db")
    monkeypatch.setattr(wss, "_last_auto_archive_check", {})

    wss._maybe_auto_archive_for_profile(None)

    with open_persistence(profile_scope(home=home)) as store:
        row = session_row(store, "stale-chat")
        assert row["settled"] == 1
        assert row["archived"] == 0


def test_gateway_open_ask_probe_real_module_and_throttle_on_optional_error(tmp_path, monkeypatch):
    """P1-1: gateway_open_ask_probe imports gateway.session_server_requests cleanly, detects live asks
    (both controls and event_stream requests), and optional-pass errors do not break the 24h throttle."""
    from types import SimpleNamespace
    from gateway import session_server_requests
    from gateway.session_events import SessionEvents

    now = time.time()
    home = tmp_path / "gw-probe"
    home.mkdir(parents=True)

    ask_stream = SessionEvents()
    idle_stream = SessionEvents()
    pending_req = session_server_requests._Pending(
        "ask-req-live", events=ask_stream, method="clarify", params={}, replay=True,
    )
    with session_server_requests._lock:
        session_server_requests._open["req-clarify-probe-test"] = pending_req

    live_sessions = {
        "ask-free-live": SimpleNamespace(controls=SimpleNamespace(waiting_kinds=lambda: ()), event_stream=idle_stream),
        "ask-ctrl-live": SimpleNamespace(controls=SimpleNamespace(waiting_kinds=lambda: ("approval",)), event_stream=idle_stream),
        "ask-req-live": SimpleNamespace(controls=SimpleNamespace(waiting_kinds=lambda: ()), event_stream=ask_stream),
    }
    authority = SimpleNamespace(sessions=live_sessions)
    runner = SimpleNamespace(session_authorities=SimpleNamespace(for_home=lambda _dir: authority))
    probe = session_retention.gateway_open_ask_probe(runner, home)
    assert probe is not None

    try:
        with open_persistence(profile_scope(home=home)) as store:
            _seed_aged(store, "ask-free-live", age_days=14, now=now)
            _seed_aged(store, "ask-ctrl-live", age_days=14, now=now)
            _seed_aged(store, "ask-req-live", age_days=14, now=now)

            res = session_retention.run_auto_archive(
                store, idle_days=None, min_interval_hours=0, auto_settle_after_days=7, has_open_ask=probe,
            )
            assert "error" not in res
            assert res["settled"] == 1
            assert session_row(store, "ask-free-live")["settled"] == 1
            assert session_row(store, "ask-ctrl-live")["settled"] == 0
            assert session_row(store, "ask-req-live")["settled"] == 0

            # If an optional settle pass raises, last_auto_archive is still stamped so the 24h throttle holds.
            store.state_meta.set("last_auto_archive", "")
            monkeypatch.setattr(
                store.maintenance, "auto_settle_inactive_sessions", lambda **_k: (_ for _ in ()).throw(RuntimeError("opt boom"))
            )
            err_res = session_retention.run_auto_archive(
                store, idle_days=None, min_interval_hours=24, auto_settle_after_days=7,
            )
            assert err_res["error"] == "opt boom"
            assert store.state_meta.get("last_auto_archive")
            throttled = session_retention.run_auto_archive(
                store, idle_days=None, min_interval_hours=24, auto_settle_after_days=7,
            )
            assert throttled["skipped"] is True
    finally:
        session_server_requests.withdraw(ask_stream, "ask-req-live", "clarify")


def test_auto_archive_settled_skips_cron_inbox_and_internal_sources(tmp_path):
    """P1-2: Done cron_inbox / internal sessions must never be archived by settled aging (avoiding resurrection)."""
    now = time.time()
    with _open_store(tmp_path) as store:
        _seed_aged(store, "user-settled", age_days=50, now=now, settled=1, settled_at=now - 40 * DAY)
        _seed_aged(
            store, "cron-inbox-done", age_days=50, source="cron", now=now,
            settled=1, settled_at=now - 40 * DAY,
            model_config=json.dumps({"cron_inbox": {"job_id": "j1", "delivered_at": now - 50 * DAY}}),
        )
        _seed_aged(
            store, "continued-cron-inbox", age_days=50, source="desktop", now=now,
            settled=1, settled_at=now - 40 * DAY,
            model_config=json.dumps({"cron_inbox": {"job_id": "j2", "delivered_at": now - 50 * DAY}}),
        )
        _seed_aged(
            store, "delegate-settled", age_days=50, source="desktop", now=now,
            settled=1, settled_at=now - 40 * DAY,
            model_config=json.dumps({"_delegate_from": "parent"}),
        )

        res = session_retention.run_auto_archive(
            store, idle_days=None, min_interval_hours=0, auto_archive_settled_after_days=30,
        )
        assert res == {"skipped": False, "archived": 1, "archived_settled": 1}
        assert session_row(store, "user-settled")["archived"] == 1
        assert session_row(store, "user-settled")["settled"] == 0
        for protected in ("cron-inbox-done", "continued-cron-inbox", "delegate-settled"):
            row = session_row(store, protected)
            assert row["archived"] == 0 and row["settled"] == 1, protected
