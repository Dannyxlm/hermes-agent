"""Tests for honest local send_document, archived-cron local_receipt exclusion, and pruning log hygiene."""

from __future__ import annotations

from datetime import UTC, datetime
import logging
import time
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.helpers import reply_document_sender
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.session_local import LocalSessionAdapter
from gateway.session_local_recovery import prepare_local_session, restore_completion_route
from persistence.core.errors import AuthorityRefusal
import sqlite3
from persistence_assembly import open_persistence, profile_scope


def _make_local_adapter():
    authority = SimpleNamespace(runner=None, sessions={})
    return LocalSessionAdapter(authority)


@pytest.mark.asyncio
async def test_local_send_document_advertises_unsupported_and_preserves_path_denial(tmp_path, monkeypatch, caplog):
    """LocalSessionAdapter advertises supports_native_file_transfer=False, returns an explicit
    structured unsupported error for permitted files without warning fallback, and fails closed on denied paths."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = _make_local_adapter()
    assert adapter.supports_native_file_transfer is False
    assert reply_document_sender(adapter) is None

    sent_texts: list[str] = []

    async def _unexpected_send(*args, **kwargs):
        sent_texts.append("called")
        raise AssertionError("send_document must not fall back to text warning send()")

    monkeypatch.setattr(adapter, "send", _unexpected_send)

    permitted = tmp_path / "report.md"
    permitted.write_text("# report\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        res_ok_path = await adapter.send_document("local-chat-1", str(permitted))

    assert res_ok_path.success is False
    assert res_ok_path.error_kind == "unsupported"
    assert isinstance(res_ok_path.raw_response, dict)
    assert res_ok_path.raw_response["code"] == "unsupported"
    assert res_ok_path.raw_response["capability"] == "native_file_transfer"
    assert res_ok_path.raw_response["failure_notice_sent"] is True
    assert sent_texts == []
    assert not any("send_document fallback" in r.getMessage() for r in caplog.records)

    # Denied path (.env secret file) MUST fail closed as forbidden/path_denied, NOT unsupported.
    denied = tmp_path / ".env"
    denied.write_text("SECRET=1\n", encoding="utf-8")
    res_denied = await adapter.send_document("local-chat-1", str(denied))
    assert res_denied.success is False
    assert res_denied.error_kind == "forbidden"
    assert res_denied.raw_response["code"] == "path_denied"
    assert sent_texts == []


def test_archived_cron_complete_without_receipt_emits_no_storage_unavailable_while_live_fails_closed(
    tmp_path, monkeypatch, caplog
):
    """Archived completed cron sessions with zero pending work are excluded before local_receipt
    lookup; live sessions or sessions with pending work missing receipts still fail closed."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    persistence = open_persistence(profile_scope(home=tmp_path))
    persistence.sessions.get('__init__')
    now = time.time()

    archived_sid = "local-archived-cron-1"
    live_sid = "local-live-session-1"
    pending_cron_sid = "local-archived-cron-pending-1"

    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        for sid, source, ended_at, end_reason, archived in (
            (archived_sid, "cron", now - 60, "cron_complete", 1),
            (live_sid, "local", None, None, 0),
            (pending_cron_sid, "cron", now - 60, "cron_complete", 1),
        ):
            conn.execute(
                "INSERT INTO sessions(id, source, started_at, ended_at, end_reason, archived, auto_archived) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, source, now - 120, ended_at, end_reason, archived, archived),
            )
        conn.execute(
            "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
            "lineage_json, payload_json, payload_digest, intent, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("adm-term", "req-1", "cron-owner", archived_sid, "[]", "{}", "d1", "queue", "terminal"),
        )
        conn.execute(
            "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
            "lineage_json, payload_json, payload_digest, intent, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("adm-queued", "req-2", "cron-owner", pending_cron_sid, "[]", "{}", "d2", "queue", "queued"),
        )
        conn.commit()
    finally:
        conn.close()

    assert persistence.bindings.is_archived_completed_cron_session(archived_sid) is True
    assert persistence.bindings.is_archived_completed_cron_session(live_sid) is False
    assert persistence.bindings.is_archived_completed_cron_session(pending_cron_sid) is False

    authority = SimpleNamespace(persistence=persistence, sessions={}, runner=SimpleNamespace())
    runner = SimpleNamespace(session_authorities=None, session_authority=authority)
    monkeypatch.setattr("gateway.session_authorities.active_authority", lambda _r: authority)

    with caplog.at_level(logging.WARNING, logger="gateway.session_local_recovery"):
        restore_completion_route(runner, f"agent:main:local:dm:{archived_sid}")
        with pytest.raises(AuthorityRefusal) as exc_archived:
            prepare_local_session(authority, archived_sid, catch_up=False)
    assert exc_archived.value.reason == "not_found"
    assert not any("storage_unavailable" in r.getMessage() for r in caplog.records)

    # Live session missing receipt MUST still fail closed with storage_unavailable.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="gateway.session_local_recovery"):
        with pytest.raises(AuthorityRefusal) as exc_live:
            prepare_local_session(authority, live_sid, catch_up=False)
    assert exc_live.value.reason == "storage_unavailable"

    # Archived cron session that STILL has a queued admission MUST fail closed with storage_unavailable.
    with pytest.raises(AuthorityRefusal) as exc_pending:
        prepare_local_session(authority, pending_cron_sid, catch_up=False)
    assert exc_pending.value.reason == "storage_unavailable"

    persistence.close()


def test_session_pruning_logs_truthful_end_reason_without_crashed_gateway_suffix(tmp_path, monkeypatch, caplog):
    """Pruning a stale sessions.json entry preserves end_reason without claiming a crashed gateway."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    entry = SessionEntry(
        session_key="agent:main:telegram:dm:1",
        session_id="sess-ended-1",
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        updated_at=datetime(2026, 12, 19, tzinfo=UTC),
        origin=SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"),
    )
    row = SimpleNamespace(
        id="sess-ended-1", ended_at=12345.0, end_reason="cron_complete",
        as_session_row=lambda: {"id": "sess-ended-1", "source": "telegram", "parent_session_id": None},
    )
    monkeypatch.setattr(store, "_local_receipt_target", lambda _e: None)
    monkeypatch.setattr(store, "_recover_session_from_db", lambda *a, **kw: None)

    with caplog.at_level(logging.WARNING, logger="gateway.session"):
        verdict = store._stale_entry_verdict("agent:main:telegram:dm:1", entry, row)

    assert verdict == "prune"
    msgs = [r.getMessage() for r in caplog.records]
    assert any("end_reason='cron_complete'" in m for m in msgs)
    assert not any("crashed gateway" in m for m in msgs)


def test_archived_cron_check_refusal_contained_and_non_bool_mock_stays_fail_closed(monkeypatch):
    """AuthorityRefusal from is_archived_completed_cron_session never escapes restore_completion_route
    or aborts recover_local_sessions, and non-boolean truthy mocks never bypass receipt lookup."""
    from unittest.mock import MagicMock
    from gateway import session_local_recovery as recovery

    # 1) Non-bool truthy mock (MagicMock) must NOT be treated as archived completed cron.
    mock_bindings = SimpleNamespace(is_archived_completed_cron_session=lambda _sid: MagicMock())
    mock_authority = SimpleNamespace(persistence=SimpleNamespace(bindings=mock_bindings), sessions={})
    assert recovery._is_archived_completed_cron(mock_authority, "local-any") is False

    # 2) AuthorityRefusal raised by checker must be suppressed inside restore_completion_route.
    def _refuse(_sid):
        raise AuthorityRefusal("storage_unavailable")

    refusing_bindings = SimpleNamespace(is_archived_completed_cron_session=_refuse)
    refusing_authority = SimpleNamespace(persistence=SimpleNamespace(bindings=refusing_bindings), sessions={})
    monkeypatch.setattr("gateway.session_authorities.active_authority", lambda _r: refusing_authority)
    recovery.restore_completion_route(SimpleNamespace(), "agent:main:local:dm:local-err-1")

    # 3) A single refusal during recover_local_sessions must not abort subsequent sessions in the boot loop.
    restored: list[str] = []
    monkeypatch.setattr("gateway.session_viewer_close.forget_finished_closes", lambda _a: None)
    monkeypatch.setattr(recovery, "local_receipt_ids", lambda _a: ["local-bad", "local-good"])

    def _restore(auth, sid):
        if sid == "local-bad":
            raise AuthorityRefusal("storage_unavailable")
        restored.append(sid)
        return SimpleNamespace(session_id=sid)

    monkeypatch.setattr(recovery, "restore_local_session", _restore)
    good_admissions = SimpleNamespace(list=lambda session_id: [])
    boot_authority = SimpleNamespace(
        persistence=SimpleNamespace(bindings=refusing_bindings, admissions=good_admissions),
        sessions={},
    )
    recovery.recover_local_sessions(boot_authority, schedule=False)
    assert restored == ["local-good"]
