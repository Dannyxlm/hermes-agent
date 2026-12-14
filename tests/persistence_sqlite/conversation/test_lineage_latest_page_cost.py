"""The newest page of a rotated lineage does not run the whole-lineage read (#164919).

Desktop opens a chat with ``GET /api/sessions/{id}/messages?include_compacted=true&limit=120&order=latest``,
which reads the compression lineage. That read ran the display dedupe over every row of every
segment before keeping one page, so a 34-segment chat took seconds per page and a burst of opens
held the gateway's default executor for minutes. The latest page is now read from the newest
segments only, and it must still be the page the whole-lineage read cuts.
"""

import sqlite3
from contextlib import contextmanager

import pytest

from persistence.conversation.messages import TranscriptView
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.compression import publish_compression_child
from persistence.sqlite.conversation._store import lineage_tail, transcript_paging
from persistence.sqlite.conversation._store.messages import (
    append_messages_batch, assert_resume_safe, conversation_revision, deactivate_message,
)
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.stored_reads import transcript_cursor_state
from persistence.sqlite.conversation._store.tool_preview import get_display_message
from persistence.sqlite.conversation._store.transcript_paging import get_messages_page

SEGMENTS = 6
TIP_ROWS = 40
CARRIED = 3
PAGE = 15


def _seed(db: StoreHolder, ancestor_rows: int) -> str:
    """A ``SEGMENTS``-segment rotated lineage: *ancestor_rows* messages per earlier segment, ``TIP_ROWS`` in the tip."""
    clock = 1_780_000_000.0
    sid = "seg-00"
    create_session(db, sid, source="desktop")
    for seg in range(SEGMENTS):
        rows = []
        for i in range(TIP_ROWS if seg == SEGMENTS - 1 else ancestor_rows):
            clock += 1.0
            rows.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"s{seg} m{i} " + "x" * 300,
                         "timestamp": clock})
        append_messages_batch(db, sid, rows)
        if seg == SEGMENTS - 1:
            return sid
        child = f"seg-{seg + 1:02d}"
        tail = db._read_all("SELECT role, content, timestamp, message_uid FROM messages WHERE session_id = ? "
                            "ORDER BY id DESC LIMIT ?", (sid, CARRIED))
        publish_compression_child(db, parent_session_id=sid, child_session_id=child, source="desktop",
                                  messages=[dict(row) for row in reversed(tail)], require_compression_lease=False)
        sid = child
    return sid


def _page(db: StoreHolder, tip: str, before_cursor=None):
    return get_messages_page(db, tip, view=TranscriptView.DISPLAY, limit=PAGE, latest=True, include_ancestors=True,
                             before_cursor=before_cursor)


def _vm_steps(db: StoreHolder, read) -> int:
    """SQLite VM instructions *read* spends."""
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    borrow = db._read_ctx

    @contextmanager
    def counted_read(*, reopen: bool = True):
        with borrow(reopen=reopen) as conn:
            conn.set_progress_handler(tick, 1)
            try:
                yield conn
            finally:
                conn.set_progress_handler(None, 0)

    db._read_ctx = counted_read  # type: ignore[method-assign]
    try:
        read()
    finally:
        del db._read_ctx
    return steps


@pytest.fixture
def lineage(tmp_path):
    db = StoreHolder(tmp_path / "long.db")
    try:
        yield db, _seed(db, 400)
    finally:
        db.close()


def test_latest_page_does_not_run_the_whole_lineage_read(lineage):
    db, tip = lineage

    def latest_page():
        rows, has_more, _cursor = _page(db, tip)
        assert len(rows) == PAGE and has_more

    whole = _vm_steps(db, lambda: get_messages_page(db, tip, view=TranscriptView.DISPLAY, include_ancestors=True))
    # The earlier segments are probed for shared timestamps and uids only, never read and deduped.
    assert _vm_steps(db, latest_page) < 0.5 * whole


def test_cursor_walk_from_the_tip_is_the_whole_lineage_display(lineage):
    db, tip = lineage
    whole, _more, _cursor = get_messages_page(db, tip, view=TranscriptView.DISPLAY, include_ancestors=True)
    assert len(whole) == (SEGMENTS - 1) * 400 + TIP_ROWS
    walked, cursor = [], None
    while True:
        rows, has_more, cursor = _page(db, tip, cursor)
        walked[:0] = rows
        if not has_more:
            break
    assert [(row["id"], row["content"]) for row in walked] == [(row["id"], row["content"]) for row in whole]


def _uid(db: StoreHolder, content: str) -> str:
    return db._read_one("SELECT message_uid FROM messages WHERE content = ?", (content,))[0]


def _carrier_on_a_parent_uid(db: StoreHolder) -> None:
    """A summary carrier holding its parent message's uid, with its own timestamp: it folds onto that row."""
    append_messages_batch(db, "child", [
        {"role": "user", "content": "wrapped", "timestamp": 102.0, "message_uid": _uid(db, "original"),
         "_compressed_summary": True},
        {"role": "assistant", "content": "child3", "timestamp": 103.0}])


def _copies_of_a_rewound_row(db: StoreHolder) -> None:
    """Two copies of a rewound row's uid: both messages take its durable id, and a cursor on the newer one
    stops at the older, which shares a parent timestamp."""
    append_messages_batch(db, "child", [{"role": "user", "content": "rewound", "timestamp": 102.0}])
    uid = _uid(db, "rewound")
    deactivate_message(db, "child", db._read_one("SELECT id FROM messages WHERE content = 'rewound'", ())[0])
    append_messages_batch(db, "child", [
        {"role": "assistant", "content": "older copy", "timestamp": 100.0, "message_uid": uid},
        *({"role": "user", "content": f"between {n}", "timestamp": 103.0 + n} for n in range(3)),
        {"role": "assistant", "content": "newer copy", "timestamp": 106.0, "message_uid": uid},
        {"role": "user", "content": "newest", "timestamp": 107.0}])


def _walk(db: StoreHolder) -> list:
    pages, cursor = [], None
    while True:
        rows, has_more, cursor = get_messages_page(db, "child", view=TranscriptView.DISPLAY, limit=2, latest=True,
                                                   include_ancestors=True, before_cursor=cursor)
        pages.append(([row["content"] for row in rows], has_more, cursor and cursor.encode()))
        if not has_more or len(pages) > 8:  # a cursor that steps back never ends the walk
            return pages


@pytest.mark.parametrize("shape", [_carrier_on_a_parent_uid, _copies_of_a_rewound_row])
def test_a_latest_page_walk_is_the_whole_lineage_reads_walk(tmp_path, monkeypatch, shape):
    """Rows the whole-lineage dedupe links across segments by uid, or by a durable id, not by a timestamp."""
    db = StoreHolder(tmp_path / "lineage.db")
    try:
        create_session(db, "parent", source="desktop")
        append_messages_batch(db, "parent", [{"role": "user", "content": "original", "timestamp": 100.0}])
        publish_compression_child(db, parent_session_id="parent", child_session_id="child", source="desktop",
                                  messages=[{"role": "assistant", "content": "child1", "timestamp": 101.0}],
                                  require_compression_lease=False)
        shape(db)
        walked = _walk(db)
        monkeypatch.setattr(transcript_paging, "read_lineage_tail_page", lambda *_args, **_kwargs: None)
        assert walked == _walk(db)
    finally:
        db.close()


def test_deep_rotation_keeps_earlier_pages_and_cursor_under_the_legacy_bind_limit(tmp_path):
    path = tmp_path / "long.db"
    ids = [f"seg-{i}" for i in range(1101)]
    ids[0], ids[99] = '旧 ページ "one" 🌍', "9223372036854775807"
    first_id = 2**53 + 1

    def seed(conn):
        conn.executemany(
            "INSERT INTO sessions(id, source, started_at, parent_session_id, end_reason) "
            "VALUES (?, 'desktop', ?, ?, ?)",
            [(sid, 1000.0 + i, ids[i - 1] if i else None, "compression" if i < len(ids) - 1 else None)
             for i, sid in enumerate(ids)])
        conn.execute("INSERT INTO messages(id, session_id, role, content, timestamp) VALUES (?, ?, 'user', ?, 1000.0)",
                     (first_id, ids[0], ids[0]))

    with StoreHolder(path) as db:
        db._execute_write(seed)
        for i in (99, 1100):
            append_messages_batch(db, ids[i], [{"role": "user", "content": ids[i], "timestamp": 1000.0 + i}])

    with StoreHolder(path, read_only=True) as reader:
        reader._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        args = dict(view=TranscriptView.DISPLAY, latest=True, include_ancestors=True, limit=1)
        _, more, cursor = get_messages_page(reader, ids[99], **args)
        assert more and cursor
        rows, more, _ = get_messages_page(reader, ids[-1], before_cursor=cursor, **args)
        assert [(r["id"], r["content"]) for r in rows] == [(first_id, ids[0])] and not more
        assert get_display_message(reader, ids[-1], rows[0]["id"])["content"] == ids[0]
        assert assert_resume_safe(reader, ids[-1], 10) == 3
        assert conversation_revision(reader, ids[-1], include_ancestors=True)[1] == 3
        assert transcript_cursor_state(reader, ids[-1], rows[0]["id"], ids)[:2] == (2, 0)


@pytest.mark.parametrize("preview", [None, 64])
@pytest.mark.parametrize("latest", [False, True])
def test_read_only_lineage_selects_before_loading_payloads_in_the_same_snapshot(tmp_path, monkeypatch, preview, latest):
    """Payload read and dedupe must see one generation for both full lineage and suffix reads."""
    path = tmp_path / "display.db"
    writer = StoreHolder(path)
    try:
        create_session(writer, "parent", source="desktop")
        append_messages_batch(writer, "parent", [
            {"role": "user", "content": "first", "timestamp": 100.0},
            {"role": "assistant", "content": "reply", "timestamp": 101.0},
            {"role": "tool", "tool_name": "read_file", "content": "z" * 800, "timestamp": 102.0},
        ])
        publish_compression_child(writer, parent_session_id="parent", child_session_id="child", source="desktop",
                                  messages=[{"role": "assistant", "content": "child", "timestamp": 103.0}],
                                  require_compression_lease=False)
        append_messages_batch(writer, "child", [
            {"role": "assistant", "content": "reply", "timestamp": 104.0},
            {"role": "tool", "tool_name": "read_file", "content": "y" * 800, "timestamp": 105.0},
        ])
        writer._write_rowcount("UPDATE messages SET reasoning = ?, api_content = ? WHERE content = 'reply'",
                               ("full reasoning", "replay"))
        args = dict(view=TranscriptView.DISPLAY, limit=2, offset=0 if latest else 1, latest=latest,
                    include_ancestors=True, tool_preview_chars=preview)
        expected = get_messages_page(writer, "child", **args)
        assert expected[0][0]["reasoning"] == "full reasoning"
        assert expected[0][0]["api_content"] == "replay"
        assert bool(expected[0][1].get("content_truncated")) == (preview is not None)
        seen = []
        module = lineage_tail if latest else transcript_paging
        dedupe = module._dedupe_display_generations

        def change_payload(holder, rows, **kwargs):
            seen.append(all("reasoning" not in row.keys() and row["api_content"] is None for row in rows))
            writer._write_rowcount("UPDATE messages SET reasoning = ? WHERE content = 'reply'", ("changed",))
            return dedupe(holder, rows, **kwargs)

        reader = StoreHolder(path, read_only=True)
        try:
            monkeypatch.setattr(module, "_dedupe_display_generations", change_payload)
            actual = get_messages_page(reader, "child", **args)
            assert seen == [True]
            assert actual == expected
            assert reader._read_one("SELECT reasoning FROM messages WHERE content = 'reply'", ())[0] == "changed"
        finally:
            reader.close()
    finally:
        writer.close()
