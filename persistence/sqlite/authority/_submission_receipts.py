"""Durable receipts of identified ``prompt.submit`` calls: one row per (principal, profile, submission id).

A row records what happened to one submission, never its text. Every verb is one write transaction, so two processes
that claim the same submission agree on which of them owns it.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from persistence.authority.runtime import SUBMISSION_FIELDS, SubmissionKey

_COLUMNS = ("principal", "profile", "submission_id", *SUBMISSION_FIELDS, "created_at", "updated_at")
_KEY_SQL = "principal=? AND profile=? AND submission_id=?"
#: A client retries within minutes; the row only has to outlive every outbox that may still hold the submission.
_RETENTION_S = 30 * 24 * 3600
_PRUNE_BATCH = 64


def _load(row) -> dict[str, Any] | None:
    if row is None:
        return None
    record = {name: row[name] for name in _COLUMNS}
    record["staged_op_ids"] = json.loads(record.pop("staged_op_ids_json"))
    result = record.pop("result_json")
    record["result"] = None if result is None else json.loads(result)
    return record


def _stored(changes: Mapping[str, Any]) -> dict[str, Any]:
    """``changes`` in column form: the two structured fields as JSON text."""
    columns = dict(changes)
    if "staged_op_ids" in columns:
        columns["staged_op_ids_json"] = json.dumps(list(columns.pop("staged_op_ids")))
    if "result" in columns:
        result = columns.pop("result")
        columns["result_json"] = None if result is None else json.dumps(result)
    if unknown := set(columns) - set(SUBMISSION_FIELDS):
        raise ValueError(f"unknown submission receipt fields: {sorted(unknown)}")
    return columns


def _select(conn, key: SubmissionKey):
    return conn.execute(f"SELECT {','.join(_COLUMNS)} FROM submission_receipts WHERE {_KEY_SQL}", tuple(key)).fetchone()


def _set(conn, key: SubmissionKey, columns: Mapping[str, Any]) -> None:
    assignments = ",".join(f"{name}=?" for name in columns)
    conn.execute(f"UPDATE submission_receipts SET {assignments}, updated_at=? WHERE {_KEY_SQL}",
                 (*columns.values(), time.time(), *key))


def claim(holder, key: SubmissionKey, fields: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    columns = _stored(fields)

    def write(conn):
        now = time.time()
        conn.execute("DELETE FROM submission_receipts WHERE rowid IN (SELECT rowid FROM submission_receipts "
                     "WHERE updated_at < ? ORDER BY updated_at LIMIT ?)", (now - _RETENTION_S, _PRUNE_BATCH))
        stored = _select(conn, key)
        if stored is None:
            names = ("principal", "profile", "submission_id", *columns, "created_at", "updated_at")
            conn.execute(f"INSERT INTO submission_receipts({','.join(names)}) VALUES({','.join('?' * len(names))})",
                         (*key, *columns.values(), now, now))
        elif stored["state"] == "refused" and stored["content_digest"] == columns["content_digest"]:
            _set(conn, key, {**dict.fromkeys(SUBMISSION_FIELDS), "staged_op_ids_json": "[]", **columns})
        else:
            return _load(stored), False
        return _load(_select(conn, key)), True

    return holder._execute_write(write)


def update(holder, key: SubmissionKey, changes: Mapping[str, Any], *, expected: tuple[str, ...],
           writer_boot_id: str | None) -> dict[str, Any] | None:
    columns = _stored(changes)

    def write(conn):
        stored = _select(conn, key)
        if (stored is not None and stored["state"] in expected
                and writer_boot_id in (None, stored["writer_boot_id"])):
            _set(conn, key, columns)
            stored = _select(conn, key)
        return _load(stored)

    return holder._execute_write(write)


def release(holder, key: SubmissionKey, *, writer_boot_id: str) -> bool:
    return holder._execute_write(lambda conn: conn.execute(
        f"DELETE FROM submission_receipts WHERE {_KEY_SQL} AND state IN ('accepting','forwarded') AND writer_boot_id=?",
        (*key, writer_boot_id)).rowcount > 0)


def get(holder, key: SubmissionKey) -> dict[str, Any] | None:
    with holder._read_ctx() as conn:
        return _load(_select(conn, key))
