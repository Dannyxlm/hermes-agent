"""Threads, read side: the store queries that the ``thread`` tool and the parent wake share.

A thread is one of the user's local chats that a ``thread`` tool call opened. ``session.create``
records its launch provenance in the CHILD profile's store: a ``work_launches`` row whose
``launch_id`` starts with ``thread:``, bound to the launching chat (``launcher_profile`` +
``launcher_session_id``). Family stitches those rows across profiles; this module reads the
same rows, plus the canonical admission ledger, through plain read-only connections, so it holds
no SessionDB lock and never writes a store.

Tool-sent turns carry a ``thread-`` request id, which is how a waiter or the wake tells
Ava's work in a thread from the user's own turns there.

Delivery markers are the one piece of state this feature owns, under the launching profile's
``cache/threads/delivered``, one per (admission, transition): a turn that paused is reported paused
once, and again once it settles. ``wait`` and explicit admission-result ``read`` calls acknowledge
only the result they return. Receipts and exhausted-notice flags are durable; only ephemeral
claims and temporary files age out. The wake claims first (``<key>.claim``, ``O_EXCL``), then tracks
its notice until the lead's turn settles. Exhausted notices stay unacknowledged and visible for
explicit recovery; bounded retries cannot guarantee at-least-once consumption.
"""
from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import time
from pathlib import Path

from hermes_cli.sqlite_safe_read import connect_tracked
from persistence_assembly import session_file_reads
from session_rules.launches import WAIT_LIMIT_S
from sqlite_support import read_only_db_uri

LAUNCH_PREFIX = "thread:"
REQUEST_PREFIX = "thread-"
MARK = "\u21b3"  # ↳
#: Threads with recent activity are discovered automatically. Acknowledgements do not expire:
#: reactivation can make any of the thread's older admissions visible again.
WAKE_WINDOW_S = 6 * 24 * 3600
#: The wake reads threads opened in this window: a long-lived lead chat doesn't rescan every thread it ever opened.
WAKE_LAUNCH_WINDOW_S = 30 * 24 * 3600
MARKER_TTL_S = 7 * 24 * 3600
#: A claim older than this was left by a wake that died between claiming and submitting.
CLAIM_STALE_S = 120
#: Admission outcome -> thread status.
SETTLED = {"completed": "done", "failed": "failed", "interrupted": "stopped", "cancelled": "stopped"}
#: No result is due yet. ``waiting``: the turn is over, and a background process it started still owes it another.
WORKING = frozenset({"queued", "running", "waiting"})
#: How a launch's terminal cause reads in a note to the lead.
_ENDED = {"success": "finished (success)", "error": "finished (error)", "owner_restart": "was stopped by a gateway restart",
          "user_stop": "was stopped", "parent_stop": "was stopped", "failed_start": "failed to start"}
_FOLLOW_UP = {"cancelled": "did not run", "interrupted": "was cut off", "failed": "failed"}

# The framing ``thread_tool`` puts around a brief or a follow-up: a header naming the launching chat and a
# fixed footer on the brief. Neither says what the work is about.
_TOOL_HEADER = re.compile(rf"\A\s*{MARK} From [^\n]* \u00b7 thread tool[ \t]*(?:\n+|\Z)")
_BRIEF_FOOTER = re.compile(r"\n+---\nYou're a thread [^\n]*? opened, a full chat with your own tools and skills\..*\Z", re.DOTALL)


def recall_query_text(text: str) -> str:
    """The text of a tool-sent thread message to search memory with: the message without its framing.

    The header's chat title steers recall towards whatever the launching chat is about, and the launcher's
    name alias-matches people pages, so every thread opened from one chat recalls the same pages whatever
    its brief says. Text without the header (the user's own turns) is returned unchanged.
    """
    if not isinstance(text, str):
        return text
    header = _TOOL_HEADER.match(text)
    if header is None:
        return text
    return _BRIEF_FOOTER.sub("", text[header.end():]).strip()


def homes() -> dict[str, Path]:
    """Every live profile's home, by profile name (``default`` included)."""
    from hermes_cli.profiles import get_profile_dir, list_profile_names
    out = {}
    for name in list_profile_names():
        with contextlib.suppress(FileNotFoundError, ValueError):  # a profile removed or renamed mid-read
            out[name] = get_profile_dir(name).resolve()
    if "default" not in out:
        from hermes_constants import get_default_hermes_root
        out["default"] = get_default_hermes_root().resolve()
    return out


def profile_of(home: Path) -> str:
    home = Path(home).resolve()
    return next((name for name, path in homes().items() if path == home), "default")


@contextlib.contextmanager
def reader(home: Path):
    """A read-only connection to one profile's store, or None when it has no store yet."""
    path = Path(home) / "state.db"
    if not path.exists():
        yield None
        return
    conn = connect_tracked(read_only_db_uri(path), tracking_path=path, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=1")
        yield conn
    finally:
        conn.close()


class WakeReaders:
    """Borrow tracked, read-only handles on one sweep thread. Never pool a transaction.

    The next SELECT must see intervening commits. Release the batch on replacement,
    on a failed read, before entering owner RPCs and at the end of this sweep.
    """

    def __init__(self):
        self.homes = homes()
        self._stack = contextlib.ExitStack()
        self._stores = {}
        # A launch may outlive the connection that read it, including across close().
        self._identities = {}

    def close(self):
        self._stores.clear()
        self._stack.close()

    def release_for_delivery(self) -> bool:
        """Give back all probes before a claim or RPC. Defer on replacement."""
        self.close()
        try:
            return self.homes == homes() and all(
                os.path.samestat(identity, (home / "state.db").stat())
                for home, identity in self._identities.items())
        except FileNotFoundError:
            return False

    @contextlib.contextmanager
    def read(self, home: Path):
        path = home / "state.db"
        try:
            current = path.stat()
        except FileNotFoundError:
            if home in self._stores:
                self.close()
            yield None
            return
        if not os.path.samestat(self._identities.setdefault(home, current), current):
            self.close()
            yield None  # never join one store's launch to another's result
            return
        conn = self._stores.get(home)
        if conn is not None and conn.in_transaction:
            self.close()
            conn = None
        if conn is None:
            conn = self._stack.enter_context(reader(home))
            if conn is not None:
                if not os.path.samestat(current, path.stat()):
                    self.close()
                    raise sqlite3.OperationalError("thread store replaced during open")
                self._stores[home] = conn
        try:
            yield conn
        except sqlite3.Error:
            self.close()
            raise


def _marks(ids) -> str:
    return ",".join("?" * len(ids))


def lineage(conn, session_id: str) -> frozenset:
    return session_file_reads(conn).thread_lineage(session_id)


def tip(conn, session_id: str) -> str:
    return session_file_reads(conn).thread_tip(session_id)


def session_meta(conn, session_id: str) -> dict | None:
    """Read thread metadata (including ``settled`` and ``settle_after_run`` booleans) for a session row."""
    try:
        row = conn.execute(
            "SELECT title, model, archived, settled, settle_after_run, last_activity_at "
            "FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such column" not in str(exc).lower():
            raise
        row = conn.execute(
            "SELECT title, model, archived, last_activity_at FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "title": row["title"],
            "model": row["model"],
            "archived": bool(row["archived"]),
            "settled": False,
            "settle_after_run": False,
            "last_activity_at": row["last_activity_at"],
        }
    if row is None:
        return None
    return {
        "title": row["title"],
        "model": row["model"],
        "archived": bool(row["archived"]),
        "settled": bool(row["settled"]),
        "settle_after_run": bool(row["settle_after_run"]),
        "last_activity_at": row["last_activity_at"],
    }


def launches(conn, launcher_profile: str, launcher_ids, since: float = 0) -> list[dict]:
    """Thread launches one profile's store records for chats launched by these sessions."""
    ids = list(launcher_ids)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT launch_id, kind, child_profile, child_session_id, launcher_session_id, title, created_at "
            f"FROM work_launches WHERE substr(launch_id,1,{len(LAUNCH_PREFIX)})=? AND child_session_id IS NOT NULL "
            f"AND launcher_profile=? AND launcher_session_id IN ({_marks(ids)}) AND COALESCE(created_at,0)>=? "
            "ORDER BY created_at", [LAUNCH_PREFIX, launcher_profile, *ids, since])]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise


def threads_of(launcher_profile: str, launcher_ids, since: float = 0, *, readers: WakeReaders | None = None) -> list[dict]:
    """Every thread these sessions opened (since a time), across all profiles (each store holds its own children)."""
    found = []
    locations = readers.homes if readers else homes()
    read = readers.read if readers else reader
    for profile, home in locations.items():
        with read(home) as conn:
            if conn is not None:
                found += [row for row in launches(conn, launcher_profile, launcher_ids, since)
                          if row["child_profile"] == profile]
    return sorted(found, key=lambda row: row["created_at"] or 0)


def launch_of(conn, profile: str, ids) -> dict | None:
    """The thread launch that opened this chat, if it is a thread."""
    ids = list(ids)
    row = conn.execute(
        "SELECT launch_id, kind, launcher_profile, launcher_session_id, child_session_id, created_at FROM work_launches "
        f"WHERE substr(launch_id,1,{len(LAUNCH_PREFIX)})=? AND child_profile=? AND child_session_id IN ({_marks(ids)}) "
        "LIMIT 1", [LAUNCH_PREFIX, profile, *ids]).fetchone()
    return dict(row) if row else None


_TURN = ("seq", "admission_id", "request_id", "status", "outcome", "generation", "target_session_id")
_WAIT = ("process_id", "title", "awaited", "awaited_at", "released_at", "release_reason", "continuation_admission_id",
         "finished_at", "terminal_cause")


def admissions(conn, ids) -> list[dict]:
    """These chats' turns in queue order. ``waits`` are the background processes a brief is or was owed a result for,
    and ``root`` is the brief a follow-up reports one to. One statement, so a turn and its waits are one snapshot:
    read apart, a brief that armed a wait and ended in between would look done."""
    ids = list(ids)
    turn = ", ".join(f"a.{name}" for name in _TURN)
    chats = f"FROM session_admissions a {{waits}}WHERE a.target_session_id IN ({_marks(ids)}) ORDER BY a.seq"
    try:
        found = conn.execute(
            f"SELECT {turn}, a.principal_id, w.launch_id, w.backend_ref AS process_id, "
            + ", ".join(f"w.{name}" for name in _WAIT[1:]) + " "
            + chats.format(waits="LEFT JOIN work_launches w ON w.root_admission_id=a.admission_id ")
            + ", w.awaited_at, w.launch_id", ids).fetchall()
    except sqlite3.OperationalError as exc:
        if not str(exc).lower().startswith(("no such column", "no such table: work_launches")):
            raise  # a store from before waits
        return [{**dict(row), "waits": [], "root": None}
                for row in conn.execute(f"SELECT {turn} {chats.format(waits='')}", ids)]
    rows, automatic = {}, set()
    for row in found:
        entry = rows.setdefault(row["admission_id"], {**{name: row[name] for name in _TURN}, "waits": [], "root": None})
        if str(row["principal_id"]).startswith("automation:"):
            automatic.add(row["admission_id"])
        if row["launch_id"] is not None:
            entry["waits"].append({name: row[name] for name in _WAIT})
    for row in rows.values():
        for wait in row["waits"]:
            turn_id = wait["continuation_admission_id"]
            if wait["release_reason"] == "admitted" and turn_id in automatic:
                rows[turn_id]["root"] = row["admission_id"]  # the newest one, when it carries several results
    return list(rows.values())


def tool_sent(admission: dict) -> bool:
    return str(admission.get("request_id") or "").startswith(REQUEST_PREFIX)


def thread_owned(admission: dict) -> bool:
    """The lead is behind this turn: its tool sent it, or it reports a background result to one its tool sent."""
    return tool_sent(admission) or admission.get("root") is not None


def follow_ups(row: dict, rows: list[dict]) -> list[dict]:
    """The turns that got this brief's background results, in queue order: its own, or a person's that read one."""
    linked = {wait["continuation_admission_id"] for wait in row.get("waits", ())} - {None}
    return [turn for turn in rows if linked and turn["admission_id"] in linked]


def open_waits(rows: list[dict]) -> list[dict]:
    return [wait for row in rows for wait in row.get("waits", ()) if wait["awaited"]]


def waiting_on(rows: list[dict]) -> list[dict]:
    """What these turns wait on, as the ``thread`` tool shows it."""
    return [{"kind": "process", "id": wait["process_id"], "title": wait["title"], "since": int(wait["awaited_at"] or 0)}
            for wait in open_waits(rows)]


def briefs_of(rows: list[dict], turn_ids) -> list[str]:
    """The briefs that are over once these turns are: the turns themselves, or the ones they reported to. A brief
    still owed another result is not over."""
    return [row["admission_id"] for row in rows
            if (tool_sent(row) and row["admission_id"] in turn_ids)
            or (not open_waits([row]) and any(wait["release_reason"] == "admitted"
                                              and wait["continuation_admission_id"] in turn_ids for wait in row["waits"]))]


def admission_status(admission: dict | None) -> str:
    if admission is None:
        return "idle"
    live = {"queued": "queued", "started": "running", "unknown": "paused"}.get(admission["status"])
    return live or SETTLED.get(str(admission.get("outcome") or ""), "failed")


def turn_status(row: dict | None, rows: list[dict]) -> str:
    """How one turn stands among its chat's ``rows``. A brief is done only when every background result it is owed has
    been reported, and then reads as its last follow-up ended."""
    own = admission_status(row)
    if row is None or own != "done":
        return own
    later = follow_ups(row, rows)
    states = {turn["status"] for turn in later}
    for state, status in (("unknown", "paused"), ("started", "running"), ("queued", "queued")):
        if state in states:
            return status
    if any(wait["release_reason"] == "stopped" for wait in row.get("waits", ())):
        return "stopped"
    if open_waits([row]):
        return "waiting"
    return admission_status(later[-1]) if later else own


def thread_status(rows: list[dict]) -> str:
    """One status for the whole thread: what it is doing now, else how its newest turn ended."""
    states = {row["status"] for row in rows}
    if "started" in states:
        return "running"
    if "unknown" in states:
        return "paused"  # a restart cut a turn off; the chat's queue waits until it is resolved
    if "queued" in states:
        return "queued"
    if open_waits(rows):
        return "waiting"
    if not rows:
        return "idle"
    newest = rows[-1]
    brief = next((row for row in rows if row["admission_id"] == newest["root"]), newest) if newest.get("root") else newest
    return turn_status(brief, rows)


def pinned(rows: list[dict], admission_id: str | None = None) -> dict | None:
    """The admission a waiter means: the named one, else the newest the tool sent, else the newest."""
    if admission_id:
        return next((row for row in rows if row["admission_id"] == admission_id), None)
    return next((row for row in reversed(rows) if tool_sent(row)), rows[-1] if rows else None)


def last_reply(conn, ids) -> str:
    ids = list(ids)
    row = conn.execute(
        f"SELECT content FROM messages WHERE session_id IN ({_marks(ids)}) AND role='assistant' "
        "AND content IS NOT NULL AND content<>'' ORDER BY id DESC LIMIT 1", ids).fetchone()
    return row[0] if row else ""


def outcome(conn, admission: dict) -> dict:
    """What a settled admission produced: its final reply, error and usage, from the committed result."""
    result = session_file_reads(conn).committed_result(admission["admission_id"])
    out = {"final_response": result.get("final_response") or "", "error": result.get("error")
           or result.get("failure_reason")}
    usage = {k: result[k] for k in ("api_calls", "estimated_cost_usd", "model") if result.get(k) is not None}
    if usage:
        out["usage"] = usage
    if not result:
        out["error"] = "The committed result for this admission is unavailable; read the transcript for context."
    return out


def chain_outcome(conn, row: dict, rows: list[dict]) -> dict:
    """What a brief produced: ``outcome`` over it and its follow-ups. The last reply that says something is the final
    one and the others are ``earlier``, newest first. ``notes`` say what became of a background process whose result
    no turn reported."""
    turns = [row, *(turn for turn in follow_ups(row, rows) if turn["outcome"] != "cancelled")]
    results = [outcome(conn, turn) for turn in turns]
    replies = [result["final_response"] for result in reversed(results) if result["final_response"].strip()]
    out = {"final_response": replies[0] if replies else "", "error": results[-1]["error"]}
    usage = dict(results[-1].get("usage", {}))
    for name in ("api_calls", "estimated_cost_usd"):
        spent = [result["usage"][name] for result in results if name in result.get("usage", {})]
        if spent:
            usage[name] = sum(spent)
    notes = [note for note in (_wait_note(conn, row, wait, rows) for wait in row["waits"]) if note]
    out.update({name: value for name, value in (("usage", usage), ("earlier", replies[1:]), ("notes", notes)) if value})
    return out


def _wait_note(conn, row: dict, wait: dict, rows: list[dict]) -> str | None:
    """One line on a background process of this brief whose result no turn reported; None when one did."""
    name = "`" + " ".join((wait["title"] or wait["process_id"] or "a background process").replace("`", "'").split()) + "`"
    ended = f"{name} {_ENDED.get(wait['terminal_cause'], 'ended')}"
    reason = wait["release_reason"]
    turn = next((turn for turn in rows if turn["admission_id"] == wait["continuation_admission_id"]), None)
    if turn is not None:
        missed = _FOLLOW_UP.get(turn["outcome"] or "")
        return f"{ended}, but its follow-up {missed}. Its output is kept for 7 days." if missed else None
    if reason in {"root_ended", "stopped"}:
        if wait["finished_at"] is None:
            return f"Still running: {name}."
        return f"{ended}, but its follow-up did not run. Its output is kept for 7 days." if reason == "root_ended" else None
    if reason == "consumed":
        # Read inside the brief's own turn, its answer covers it. Only a later release needs a word.
        settled = session_file_reads(conn).settled_at(row["admission_id"])
        if settled is None or wait["released_at"] <= settled:
            return None
        return (f"{ended}." if ended.endswith("was stopped") else
                f"{ended}. Another message read its output, so the result is reported there.")
    return {"lost": f"A restart cut {name} loose, so its exit status and output were not captured.",
            "ceiling": f"{name} was still running after {WAIT_LIMIT_S // 3600} hours, so the thread stopped waiting for it.",
            "undeliverable": f"{ended}, but its result could not be delivered to the thread."}.get(reason)


# ── delivery markers ─────────────────────────────────────────────────────────────────────────

def _marker_dir(home: Path) -> Path:
    return Path(home) / "cache" / "threads" / "delivered"


def _marker(home: Path, admission_id: str, status: str) -> Path:
    # A Stop request acknowledges only a stopped outcome, never an answer that wins the race.
    suffix = {"paused": ".paused", "stopped": ".stopped"}.get(status, "")
    return _marker_dir(home) / (admission_id + suffix)


def delivered(home: Path, admission_id: str, status: str) -> bool:
    return _marker(home, admission_id, status).exists()


def _create(path: Path) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        return True
    except FileExistsError:
        return False


def mark_delivered(home: Path, admission_id: str, status: str) -> None:
    """An explicit result read/wait returned it, or the wake's lead turn ran to settlement."""
    _create(_marker(home, admission_id, status))
    Path(str(_marker(home, admission_id, status)) + '.needs-lead').unlink(missing_ok=True)


def needs_lead(home: Path, admission_id: str, status: str) -> bool:
    return (not delivered(home, admission_id, status)
            and Path(str(_marker(home, admission_id, status)) + '.needs-lead').exists())


def mark_needs_lead(home: Path, admission_id: str, status: str) -> None:
    """Retries exhausted without consumption; a read/wait can still acknowledge the result."""
    _create(Path(str(_marker(home, admission_id, status)) + '.needs-lead'))


def unacknowledged(home: Path, rows: list[dict]) -> list[str]:
    return [row['admission_id'] for row in rows
            if tool_sent(row) and needs_lead(home, row['admission_id'], turn_status(row, rows))]


def claim(home: Path, admission_id: str, status: str, now: float | None = None) -> bool:
    """Take the wake's delivery of one result: False when it was delivered or another wake holds a
    live claim. A claim older than ``CLAIM_STALE_S`` is retaken."""
    if delivered(home, admission_id, status) or needs_lead(home, admission_id, status):
        return False
    path = _marker(home, admission_id, status).with_name(_marker(home, admission_id, status).name + ".claim")
    if _create(path):
        return True
    with contextlib.suppress(OSError):
        if (time.time() if now is None else now) - path.stat().st_mtime > CLAIM_STALE_S:
            path.unlink()
            return _create(path)
    return False


def finish_claim(home: Path, admission_id: str, status: str, accepted: bool) -> None:
    """Finish notice tracking: acknowledge consumption, or just release its claim."""
    if accepted:
        mark_delivered(home, admission_id, status)
    with contextlib.suppress(FileNotFoundError):
        claim_path = _marker(home, admission_id, status)
        claim_path.with_name(claim_path.name + ".claim").unlink()


def prune_markers(home: Path, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with contextlib.suppress(FileNotFoundError):
        for path in _marker_dir(home).iterdir():
            with contextlib.suppress(OSError):
                if path.suffix in {'.claim', '.tmp'} and now - path.stat().st_mtime > MARKER_TTL_S:
                    path.unlink()


def wake_state(launcher_home: Path, launcher_profile: str, launcher_ids, now: float | None = None,
               launch_rows: list[dict] | None = None, *, readers: WakeReaders | None = None):
    """The wake's whole read: (results to hand back, how many tool-sent turns are still being worked on)."""
    now = time.time() if now is None else now
    out, working = [], 0
    by_profile = {}
    rows_src = threads_of(launcher_profile, launcher_ids, since=now - WAKE_LAUNCH_WINDOW_S,
                          readers=readers) if launch_rows is None else launch_rows
    for row in rows_src:
        by_profile.setdefault(row["child_profile"], []).append(row)
    children = readers.homes if readers else homes()
    read = readers.read if readers else reader
    for profile, rows in by_profile.items():
        # A profile may disappear between launch lookup and delivery. Never
        # read a same-named local chat in place of the missing child.
        home = children.get(profile)
        if home is None:
            continue
        with read(home) as conn:
            if conn is None:
                continue
            for launch in rows:
                ids = lineage(conn, launch["child_session_id"])
                info = conn.execute(f"SELECT MAX(COALESCE(last_activity_at, started_at)) FROM sessions "
                                    f"WHERE id IN ({_marks(list(ids))})", list(ids)).fetchone()
                if not info or not info[0] or now - info[0] > WAKE_WINDOW_S:
                    continue
                history = admissions(conn, ids)
                current = tip(conn, launch["child_session_id"])
                title = conn.execute("SELECT title FROM sessions WHERE id=?", (current,)).fetchone()
                for admission in history:
                    if not tool_sent(admission):
                        continue
                    status = turn_status(admission, history)
                    if status in WORKING:
                        working += 1
                        continue
                    if delivered(launcher_home, admission["admission_id"], status):
                        continue
                    item = {"profile": profile, "thread_id": current, "title": title[0] if title else None,
                            "admission_id": admission["admission_id"], "status": status,
                            "thread_status": thread_status(history)}
                    if status != "paused":
                        item.update(chain_outcome(conn, admission, history))
                    out.append(item)
    return out, working
