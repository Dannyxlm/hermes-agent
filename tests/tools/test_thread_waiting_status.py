"""What a lead sees of a thread that waits on a background process: its status, what it waits on, and the report once
every result is in. The lead chat, the thread and the ledger are real; no model runs."""
import sqlite3

import pytest

from session_rules.launches import waiting_phrase
from tests.fixtures.thread_waits import ThreadLedger
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.tools.test_thread_tool import _db, call, home as home, thread  # noqa: PLC0414 -- pytest fixture re-export
from tools import thread_state as ts


@pytest.fixture
def ledger(home):
    with _db(home) as db:
        thread(db, "t1")
    store = storage_handle(home)
    return ThreadLedger(store, "t1", epoch=store.runtime.begin_epoch(instance_id="owner"))


def _listed():
    [row] = call(action="list")["threads"]
    return row


def _report(**args):
    [report] = call(action="wait", thread_id="t1", timeout_s=0.01, **args)["threads"]
    return report


def _wake(home):
    """What the next thread update would carry, and how many briefs are still being worked on."""
    return ts.wake_state(home, "default", ["parent"])


def _follow_up(ledger, *process_ids, outcome="completed", reply="built"):
    ledger.completion(*process_ids)
    turn = ledger.claim()
    ledger.settle(turn, outcome, reply)
    return turn


def test_a_brief_is_done_only_when_its_background_result_is_reported(home, ledger):
    root = ledger.waiting_brief("one", "p1")
    listed = _listed()
    [wait] = listed["waiting_on"]
    assert listed["status"] == "waiting" and wait["since"] > 0
    assert (wait["kind"], wait["id"], wait["title"]) == ("process", "p1", "just build")
    assert _report()["status"] == "waiting" and _wake(home) == ([], 1)

    ledger.exit("p1")  # the process ending reports nothing yet
    assert _listed()["status"] == "waiting" and _wake(home) == ([], 1)

    ledger.completion("p1")
    assert _listed()["status"] == _report()["status"] == "queued" and _wake(home) == ([], 1)
    turn = ledger.claim()
    assert _listed()["status"] == _report()["status"] == "running" and _wake(home) == ([], 1)

    ledger.settle(turn, reply="the build passed")
    [item], working = _wake(home)
    assert working == 0 and (item["admission_id"], item["status"]) == (root.admission_id, "done")
    assert (item["final_response"], item["earlier"]) == ("the build passed", ["started"])
    listed, report = _listed(), _report()
    assert (listed["status"], report["status"], report["final_response"]) == ("done", "done", "the build passed")
    assert report["earlier"] == "started" and "waiting_on" not in listed and "notes" not in report
    assert _wake(home) == ([], 0)  # the lead has read it


@pytest.mark.parametrize(("outcome", "status"), [("failed", "failed"), ("interrupted", "stopped")])
def test_a_brief_reads_as_its_last_follow_up_ended(ledger, outcome, status):
    ledger.waiting_brief("one", "p1")
    ledger.exit("p1")
    _follow_up(ledger, "p1", outcome=outcome, reply="")
    assert _listed()["status"] == status
    report = _report()
    assert (report["status"], report["final_response"]) == (status, "started")  # the last reply that says something


def test_a_failed_follow_up_can_still_be_made_good_by_the_next(ledger):
    ledger.waiting_brief("one", "p1", "p2")
    ledger.exit("p1")
    _follow_up(ledger, "p1", outcome="failed", reply="")
    assert (_listed()["status"], [w["id"] for w in _listed()["waiting_on"]]) == ("waiting", ["p2"])
    ledger.exit("p2")
    _follow_up(ledger, "p2", reply="both are in")
    report = _report()
    assert (report["status"], report["final_response"]) == ("done", "both are in")
    assert report["notes"] == ["`just build` finished (success), but its follow-up failed. Its output is kept for 7 days."]


def test_an_older_builds_result_never_hides_a_newer_answer(home, ledger):
    first = ledger.waiting_brief("one", "p1")
    ledger.brief("two")
    second = ledger.claim()
    ledger.settle(second, reply="the answer to two")
    report = _report()  # the newest message is what a plain wait means
    assert (report["admission_id"], report["status"], report["final_response"]) == (
        second.admission_id, "done", "the answer to two")
    assert (report["thread_status"], report["waiting_on"][0]["id"]) == ("waiting", "p1")

    ledger.exit("p1")
    _follow_up(ledger, "p1", reply="one was built")
    [item], _working = _wake(home)
    assert (item["admission_id"], item["final_response"]) == (first.admission_id, "one was built")
    assert _report(admission_id=second.admission_id)["final_response"] == "the answer to two"


def test_one_follow_up_can_report_to_two_briefs(home, ledger):
    briefs = [ledger.waiting_brief("one", "p1"), ledger.waiting_brief("two", "p2")]
    for process_id in ("p1", "p2"):
        ledger.exit(process_id)
    queued = ledger.completion("p1")
    ledger.completion("p1", "p2", fold=queued)
    assert _wake(home) == ([], 2)
    ledger.settle(ledger.claim(), reply="both built")
    items, _working = _wake(home)
    assert {(i["admission_id"], i["status"], i["final_response"]) for i in items} == {
        (brief.admission_id, "done", "both built") for brief in briefs}


def test_a_person_who_reads_the_result_answers_for_the_brief(home, ledger):
    root = ledger.waiting_brief("one", "p1")
    ledger.exit("p1")
    ledger.admit("hows-it-going")
    person = ledger.claim()
    ledger.release("p1", "consumed", person)
    assert _listed()["status"] == "running" and _wake(home) == ([], 1)
    ledger.settle(person, reply="it passed, by the way")
    [item], _working = _wake(home)
    assert (item["admission_id"], item["final_response"]) == (root.admission_id, "it passed, by the way")
    assert "turn_by" not in _report()


# ── the notes: what became of a process whose result no turn reported ────────────────────────


def _lost(ledger, root):
    ledger.exit("p1", "unknown")
    ledger.release("p1", "lost")


def _ceiling(ledger, root):
    ledger.release("p1", "ceiling")


def _undeliverable(ledger, root):
    ledger.exit("p1")
    ledger.release("p1", "undeliverable")


def _killed(ledger, root):
    ledger.exit("p1", "user_stop")
    ledger.release("p1", "consumed")


def _read_by_another_brief(ledger, root):
    ledger.exit("p1", "error")
    ledger.brief("two")
    reader = ledger.claim()
    ledger.release("p1", "consumed", reader)
    ledger.settle(reader, reply="two")


def _cancelled_in_the_app(ledger, root):
    ledger.exit("p1")
    ledger.cancel(ledger.completion("p1"))


def _cut_off(ledger, root):
    ledger.exit("p1")
    _follow_up(ledger, "p1", outcome="interrupted", reply="")


@pytest.mark.parametrize(("happens", "status", "note"), [
    (_lost, "done", "A restart cut `just build` loose, so its exit status and output were not captured."),
    (_ceiling, "done", "`just build` was still running after 24 hours, so the thread stopped waiting for it."),
    (_undeliverable, "done", "`just build` finished (success), but its result could not be delivered to the thread."),
    (_killed, "done", "`just build` was stopped."),
    (_read_by_another_brief, "done",
     "`just build` finished (error). Another message read its output, so the result is reported there."),
    (_cancelled_in_the_app, "stopped",
     "`just build` finished (success), but its follow-up did not run. Its output is kept for 7 days."),
    (_cut_off, "stopped",
     "`just build` finished (success), but its follow-up was cut off. Its output is kept for 7 days."),
])
def test_a_result_nobody_reported_is_accounted_for(home, ledger, happens, status, note):
    root = ledger.waiting_brief("one", "p1")
    happens(ledger, root)
    item = next(i for i in _wake(home)[0] if i["admission_id"] == root.admission_id)
    assert (item["status"], item["final_response"], item["notes"]) == (status, "started", [note])
    report = _report(admission_id=root.admission_id)
    assert (report["status"], report["notes"]) == (status, [note])


@pytest.mark.parametrize(("exits", "note"), [
    (False, "Still running: `just build`."),
    (True, "`just build` finished (success), but its follow-up did not run. Its output is kept for 7 days."),
])
def test_a_brief_that_failed_says_what_became_of_its_build(home, ledger, exits, note):
    ledger.brief("one")
    root = ledger.claim()
    ledger.arm("p1", root)
    ledger.settle(root, "failed", reply="")
    if exits:
        ledger.exit("p1")
    [item], _working = _wake(home)
    assert (item["status"], item["notes"]) == ("failed", [note])


def test_a_result_read_inside_the_briefs_own_turn_needs_no_note(home, ledger):
    ledger.brief("one")
    root = ledger.claim()
    ledger.arm("p1", root)
    ledger.exit("p1")
    ledger.release("p1", "consumed", root)
    ledger.settle(root, reply="built, and it passed")
    [item], _working = _wake(home)
    assert item["final_response"] == "built, and it passed" and "notes" not in item and "earlier" not in item


def test_the_usage_of_a_brief_covers_every_turn_it_took(home, ledger):
    def settle(turn, reply, **usage):
        ledger.store.admissions.settle(
            epoch=ledger.epoch, admission_id=turn.admission_id, generation=turn.generation, outcome="completed",
            result={"result": {"final_response": reply, "messages": [], **usage}, "usage": {}})

    ledger.brief("one")
    root = ledger.claim()
    ledger.arm("p1", root)
    settle(root, "started", api_calls=3, estimated_cost_usd=0.5, model="first")
    ledger.exit("p1")
    ledger.completion("p1")
    settle(ledger.claim(), "built", api_calls=2, estimated_cost_usd=0.25, model="second")
    [item], _working = _wake(home)
    assert item["usage"] == {"api_calls": 5, "estimated_cost_usd": 0.75, "model": "second"}


# ── who else asks ────────────────────────────────────────────────────────────────────────────


def test_a_waiting_thread_counts_towards_the_caps_and_is_too_busy_to_settle(ledger, monkeypatch):
    from tools import thread_tool as tool
    monkeypatch.setattr(tool, "MAX_ACTIVE_PER_CHAT", 1)
    ledger.waiting_brief("one", "p1")
    assert call(action="create", title="extra", brief="work")["error"] == "fanout_limit"
    assert call(action="settle", thread_id="t1")["error"] == "thread_busy"


def test_a_thread_a_restart_cut_off_keeps_its_slot_while_its_job_runs(home, ledger, monkeypatch):
    from tools import thread_tool as tool
    monkeypatch.setattr(tool, "MAX_ACTIVE_PER_CHAT", 1)
    ledger.waiting_brief("one", "p1")
    with _db(home) as db:
        db._write_sql("UPDATE session_admissions SET status='unknown'")
    assert _listed()["status"] == "paused"
    assert call(action="create", title="extra", brief="work")["error"] == "fanout_limit"
    with pytest.raises(BaseException, match="reach the owner"):  # its own lead can still send to it: no new slot
        call(action="send", thread_id="t1", message="carry on")


def test_reading_a_thread_shows_what_it_waits_on_and_acknowledges_nothing(home, ledger):
    root = ledger.waiting_brief("one", "p1")
    read = call(action="read", thread_id="t1", admission_id=root.admission_id)
    assert (read["status"], read["result"]["status"], read["waiting_on"][0]["id"]) == ("waiting", "waiting", "p1")
    assert not any(ts.delivered(home, root.admission_id, status) for status in ("done", "waiting", "stopped"))


def test_an_exhausted_notice_is_found_under_how_the_whole_brief_ended(home, ledger):
    root = ledger.waiting_brief("one", "p1")
    ledger.exit("p1")
    _follow_up(ledger, "p1", outcome="interrupted", reply="")
    ts.mark_needs_lead(home, root.admission_id, "stopped")
    assert _listed()["needs_lead"] == [root.admission_id]


def test_a_store_from_before_waits_still_reads(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY, admission_id TEXT, request_id TEXT, principal_id TEXT,
            target_session_id TEXT, status TEXT, outcome TEXT, generation INTEGER);
        CREATE TABLE work_launches (launch_id TEXT PRIMARY KEY, backend_ref TEXT, title TEXT, finished_at REAL);
        INSERT INTO session_admissions VALUES (1, 'a', 'thread-a', 'human', 't1', 'terminal', 'completed', 1);
    """)
    [row] = rows = ts.admissions(conn, ["t1"])
    assert (row["admission_id"], row["waits"], ts.thread_status(rows)) == ("a", [], "done")
    conn.close()


def test_the_waits_of_a_long_history_are_found_through_their_index(home, ledger):
    ledger.waiting_brief("one", "p1")
    with ts.reader(home) as conn:
        asked = []
        conn.set_trace_callback(asked.append)
        ts.admissions(conn, ["t1"])
        conn.set_trace_callback(None)
        [query] = asked  # one statement: a brief and its waits are one snapshot
        plan = " ".join(row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
    assert "SCAN" not in plan and "idx_work_launches_root" in plan, plan


def test_the_waiting_phrase_names_a_few_and_counts_the_rest():
    waits = [{"title": f"job\n{n}", "process_id": f"p{n}", "awaited_at": 1000.0} for n in range(5)]
    assert waiting_phrase(waits[:1]) == "waiting on 1 background process: job 0"
    assert waiting_phrase(waits[:2], now=1000 + 12 * 60) == "waiting on 2 background processes: job 0, 12m; job 1, 12m"
    assert waiting_phrase(waits, now=1000 + 125 * 60).endswith("job 2, 2h 5m; 2 more")
    assert waiting_phrase([{"title": None, "process_id": "p9", "awaited_at": None}], now=5) == (
        "waiting on 1 background process: p9, 0m")
