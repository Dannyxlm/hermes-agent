"""What ``state.db`` held for each session when the Files index last read it.

A new message or session moves a high-water mark. An edit, a rewind, a renamed or moved session and a
deletion move nothing, so a cursor alone cannot say that the rest of the source is unchanged. The index
therefore keeps one fingerprint per session it has read and compares all of them against one read
snapshot: every difference is a session to read again, and no difference is proof that there is none.

The fingerprint relies on ``sessions.transcript_revision``, which triggers in ``state.db`` advance on
every in-place message rewrite, whoever makes it. A source without that column can hide an edit, so it
is reported as not provable and the caller keeps its full reconciliation.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable

BASELINE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS session_baseline(
    sid TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,verified_at REAL NOT NULL);
"""

# Everything of a session row that a projection reads, plus the counters its messages move.
_SESSION_FIELDS = ("cwd", "source", "parent_session_id", "end_reason", "archived", "hidden",
                   "git_metadata_generation", "rewind_count", "transcript_revision")


@dataclass(frozen=True)
class SourceState:
    """``sessions``: id -> (rowid, fingerprint), all from one read snapshot."""
    provable: bool
    sessions: dict[str, tuple[int, str]]

    def changed(self, baseline: dict[str, str]) -> list[str]:
        """Sessions that are new or differ from *baseline*, newest first."""
        return sorted((sid for sid, (_rowid, mark) in self.sessions.items() if baseline.get(sid) != mark),
                      key=lambda sid: self.sessions[sid][0], reverse=True)


def _columns(source: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in source.execute(f"PRAGMA table_info({table})")}


def read_source_state(source: sqlite3.Connection, sid: str | None = None) -> SourceState:
    """The state of every session, or of *sid* alone. No message content is read: the per-session
    message aggregate is answered from the covering index ``idx_messages_session_active``.

    Every message is listed by id, visibility and time: sums and counts can agree for two different sets
    of messages, and no trigger reports a changed timestamp. Sorted here, so the query plan has no say."""
    session_columns, message_columns = _columns(source, "sessions"), _columns(source, "messages")
    fields = [f for f in _SESSION_FIELDS if f in session_columns]
    if "title" in session_columns:
        fields.append("substr(title,1,512)")
    if "model_config" in session_columns:
        fields.append("instr(coalesce(model_config,''),'\"_delegate_from\"')>0")
    one, args = ("", ()) if sid is None else (" WHERE {}=?", (sid,))
    messages: dict[str, tuple[int, str]] = {}
    if "session_id" in message_columns:
        active = "coalesce(active,1)" if "active" in message_columns else "1"
        micros = "coalesce(CAST(timestamp*1000000 AS INTEGER),'')" if "timestamp" in message_columns else "''"
        messages = {row[0]: (row[1], ",".join(sorted(row[2].split(",")))) for row in source.execute(
            f"SELECT session_id,COUNT(*),group_concat(id||':'||{active}||':'||{micros}) FROM messages"
            f"{one.format('session_id')} GROUP BY session_id", args)}
    sessions = {}
    for row in source.execute(f"SELECT {','.join(['id', 'rowid', *fields])} FROM sessions{one.format('id')}", args):
        session, rowid, *values = tuple(row)
        mark = hashlib.sha256(repr((rowid, values, messages.get(session))).encode("utf-8", "surrogatepass"))
        sessions[session] = (rowid, mark.hexdigest()[:32])
    return SourceState("transcript_revision" in session_columns and "active" in message_columns, sessions)


def fingerprint(source: sqlite3.Connection, sid: str) -> str | None:
    found = read_source_state(source, sid).sessions.get(sid)
    return found[1] if found else None


def load(cache: sqlite3.Connection) -> dict[str, str]:
    return dict(cache.execute("SELECT sid,fingerprint FROM session_baseline"))


def remember(cache: sqlite3.Connection, sid: str, mark: str | None) -> None:
    """*sid* is indexed as of *mark*, taken no later than the messages that were read."""
    if mark is None:
        forget(cache, [sid])
    else:
        cache.execute("INSERT OR REPLACE INTO session_baseline VALUES(?,?,?)", (sid, mark, time.time()))


def forget(cache: sqlite3.Connection, sids: Iterable[str]) -> None:
    """Have *sids* read again, whatever the source says about them."""
    cache.executemany("DELETE FROM session_baseline WHERE sid=?", [(sid,) for sid in sids])


def oldest(cache: sqlite3.Connection, before: float, limit: int) -> list[str]:
    return [row[0] for row in cache.execute(
        "SELECT sid FROM session_baseline WHERE verified_at<? ORDER BY verified_at LIMIT ?", (before, max(0, limit)))]
