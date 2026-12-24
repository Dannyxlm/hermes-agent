"""Family shows a thread (a chat the ``thread`` tool opened) by its newest turn, and by what it waits on between turns.

A thread is hosted by the session owner and never exits, so its launch row never gets a terminal
cause; without this it read ``unknown`` forever after a successful turn.
"""
import sqlite3
import time
from types import SimpleNamespace

import pytest

from hermes_family import STEPS, Family, read_profile
from hermes_family_storage import read_graph
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.thread_waits import ThreadLedger
from tests.persistence_sqlite.core._fork_store import SessionDB
from tui_gateway.contracts.family import FamilyOverviewResult, FamilySessionResult


def _family(path, launch_id, admissions, *, end_reason=None, stale_cause=None, live=None):
    with SessionDB(path) as db:
        db.create_session("parent", "tui")
        db.create_session("child", "tui")
        db.record_launch(launch_id=launch_id, kind="lane", launcher_profile="default",
                         launcher_session_id="parent", child_profile="default")
        db.bind_launch(launch_id, child_session_id="child")
        db.append_message("child", "assistant", "the thread's last word")
        for n, (status, outcome) in enumerate(admissions):
            db._write_sql(
                "INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, "
                "lineage_json, payload_json, payload_digest, intent, status, outcome) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"a{n}", f"thread-{n}", "p", "child", "[]", "{}", "d", "queue", status, outcome))
        if end_reason is not None:
            db.end_session("child", end_reason)
        if stale_cause is not None:
            db._write_sql("UPDATE work_launches SET finished_at=?, terminal_cause=? WHERE launch_id=?",
                          (time.time() - 30, stale_cause, launch_id))
    profile = read_profile("default", path, seeds=[("default", "parent")])
    node, = Family({"default": profile}, live=live or {}, now=time.time()).session_family("default", "parent")["nodes"]
    return node


@pytest.mark.parametrize("newest,expected", [
    (("terminal", "completed"), "done"), (("terminal", "failed"), "failed"),
    (("terminal", "interrupted"), "stopped"), (("terminal", "cancelled"), "stopped"),
    (("unknown", None), "paused_by_restart"), (("queued", None), "working"),
])
def test_thread_status_follows_its_newest_turn(tmp_path, newest, expected):
    node = _family(tmp_path / "state.db", "thread:k", [("terminal", "completed"), newest])
    assert node["status"] == expected
    assert "resume" not in node["actions"] and "open" in node["actions"]
    if expected in {"done", "failed", "stopped"}:
        assert node["report_hint"] == "the thread's last word"
        assert node["ended_at"] is not None  # finished threads age out like other finished work
    else:
        assert node["report_hint"] is None and node["ended_at"] is None


@pytest.mark.parametrize("end_reason", ["ws_orphan_reap", "startup_orphan_reap", "agent_close"])
def test_orphan_reaped_thread_stays_done_with_report_hint(tmp_path, end_reason):
    node = _family(tmp_path / "state.db", "thread:reaped", [("terminal", "completed")], end_reason=end_reason)
    assert node["status"] == "done"
    assert node["terminal_cause"] is None
    assert node["report_hint"] == "the thread's last word"
    assert node["ended_at"] is not None


@pytest.mark.parametrize("stale_cause,newest,expected,expect_finished", [
    ("unknown", ("terminal", "completed"), "done", True),
    ("owner_restart", ("terminal", "completed"), "done", True),
    ("unknown", ("terminal", "interrupted"), "stopped", True),
    ("owner_restart", ("unknown", None), "paused_by_restart", False),
    ("unknown", ("queued", None), "working", False),
])
def test_historically_stamped_thread_heals_from_its_newest_turn(tmp_path, stale_cause, newest, expected, expect_finished):
    node = _family(tmp_path / "state.db", "thread:legacy", [newest], stale_cause=stale_cause)
    assert node["status"] == expected
    assert node["terminal_cause"] is None
    assert "resume" not in node["actions"]
    if expect_finished:
        assert node["report_hint"] == "the thread's last word"
        assert node["ended_at"] is not None
    else:
        assert node["report_hint"] is None and node["ended_at"] is None


def test_reopened_stamped_thread_running_live_hides_stale_finished_at(tmp_path):
    node = _family(tmp_path / "state.db", "thread:live", [("terminal", "completed")],
                   stale_cause="unknown", live={("default", "child"): {"running": True}})
    assert node["status"] == "working"
    assert node["terminal_cause"] is None
    assert node["ended_at"] is None
    assert node["report_hint"] is None


def test_other_launches_keep_their_own_status(tmp_path):
    node = _family(tmp_path / "state.db", "lane-1", [("terminal", "completed")], stale_cause="unknown")
    assert node["status"] == "unknown" and node["terminal_cause"] == "unknown" and node["report_hint"] is None


class _Chat(ThreadLedger):
    """One chat of one profile, with its ledger."""

    def __init__(self, store, session_id, profile, epoch):
        super().__init__(store, session_id, epoch=epoch)
        self.profile = profile

    @property
    def key(self):
        return self.profile, self.session_id

    def arm(self, process_id, root, **launch):
        return super().arm(process_id, root, profile=self.profile, **launch)

    def compress(self):
        """The chat goes on under a new session id, as after a compression."""
        assert self.store.coordination.try_acquire_compression_lock(session_id=self.session_id, holder="fixture")
        self.store.lineage.publish_compression_child(
            self.session_id, CompressionChild(session_id=self.session_id + "-2", source="gui"),
            [NewMessage.from_live({"role": "user", "content": "so far"})], compression_lock_holder="fixture")
        return self.session_id + "-2"


class _Chats:
    """A lead, its threads and their helpers in real stores, one per profile, read the way the gateway reads them."""

    def __init__(self, root):
        self.root, self.stores, self.epochs = root, {}, {}

    def chat(self, session_id, profile="default", *, under=None, kind="teammate", cause=None):
        """A chat; ``under`` another one it is that chat's thread, or the work ``kind`` names."""
        if profile not in self.stores:
            (self.root / profile).mkdir()
            self.stores[profile] = open_persistence(profile_scope(home=self.root / profile))
            self.epochs[profile] = self.stores[profile].runtime.begin_epoch(instance_id="owner")
        sessions = self.stores[profile].sessions
        sessions.create(NewSession(session_id=session_id, source="gui"))
        if under is not None:
            launch = ("thread:" if kind in {"teammate", "lane"} else kind + ":") + session_id
            sessions.record_launch(launch_id=launch, kind=kind, title=session_id, child_profile=profile,
                                   launcher_profile=under.profile, launcher_session_id=under.session_id)
            sessions.bind_launch(launch, child_session_id=session_id)
            if cause is not None:
                sessions.finish_launch(launch, cause)
        return _Chat(self.stores[profile], session_id, profile, self.epochs[profile])

    def _read(self, root, running):
        paths = {profile: self.root / profile / "state.db" for profile in self.stores}
        profiles, unavailable = read_graph(paths, read_profile, root=root)
        return Family(profiles, live={chat.key: {"running": True} for chat in running}, unavailable_profiles=unavailable)

    def family(self, chat, *running):
        """That chat's Family, in the shape and with the words shipped apps accept."""
        result = self._read(chat.key, running).session_family(*chat.key)
        FamilySessionResult.model_validate(result, strict=True)
        assert {node["step_kind"] for node in [result["root"], *result["nodes"]]} <= STEPS | {None}
        return result

    def node(self, chat, under, *running):
        found, = (n for n in self.family(under, *running)["nodes"] if n["session_id"] == chat.session_id)
        return found

    def overview(self, *running):
        result = self._read(None, running).overview(since=0)
        FamilyOverviewResult.model_validate(result, strict=True)
        return result


@pytest.fixture
def chats(tmp_path):
    chats = _Chats(tmp_path)
    yield chats
    for store in chats.stores.values():
        store.close()


@pytest.fixture
def lead(chats):
    return chats.chat("lead")


@pytest.fixture
def thread(chats, lead):
    return chats.chat("rebuild", "matisse", under=lead)


def _shown(node):
    return node["status"], node["step_kind"], node["activity_text"]


def test_a_thread_that_waits_is_at_work_until_its_follow_up_answered(chats, lead, thread):
    thread.waiting_brief("one", "p1")
    node = chats.node(thread, lead)
    assert _shown(node) == ("working", "waiting_helpers", "Waiting on 1 background process: just build")
    assert node["ended_at"] is None and node["report_hint"] is None

    thread.exit("p1")
    assert _shown(chats.node(thread, lead)) == _shown(node)  # it ended, and nobody has reported it yet
    thread.completion("p1")
    thread.settle(thread.claim())
    node = chats.node(thread, lead)
    assert node["status"] == "done" and node["ended_at"] is not None and node["waiting_on"] == []


def test_a_thread_opened_as_the_root_shows_its_wait_too(chats, thread):
    thread.waiting_brief("one", "p1", "p2")
    root = chats.family(thread)["root"]
    assert _shown(root) == ("working", "waiting_helpers", "Waiting on 2 background processes: just build; just build")
    assert [(wait["kind"], wait["title"], wait["detail"]) for wait in root["waiting_on"]] == [("process", "just build", None)] * 2


def test_a_turn_that_runs_or_was_cut_off_speaks_for_itself(chats, lead, thread):
    thread.waiting_brief("one", "p1")
    thread.admit("and?")
    thread.claim()
    assert _shown(chats.node(thread, lead, thread)) == ("working", None, None)
    with sqlite3.connect(chats.root / "matisse" / "state.db") as conn:
        conn.execute("UPDATE session_admissions SET status='unknown' WHERE request_id='and?'")
    node = chats.node(thread, lead)
    assert node["status"] == "paused_by_restart"
    assert [wait["title"] for wait in node["waiting_on"]] == ["just build"]


def test_a_chat_names_everything_it_waits_on(chats, lead, thread):
    thread.waiting_brief("one", "p1")
    running = [chats.chat(kind, under=lead, kind=kind) for kind in ("helper", "lane", "background")]
    chats.chat("finished", under=lead, kind="helper", cause="success")
    run = chats.chat("nightly", under=lead, kind="check_in_run")
    result = chats.family(lead, *running, run)
    nodes = {node["session_id"]: node["node_id"] for node in result["nodes"]}
    assert {(wait["kind"], wait["title"], wait["profile"], wait["node_id"], wait["detail"])
            for wait in result["root"]["waiting_on"]} == {
        ("teammate", "rebuild", "matisse", nodes["rebuild"], "waiting on 1 background process"),
        *((kind, kind, "default", nodes[kind], None) for kind in ("helper", "lane", "background"))}
    wait, = next(node for node in result["nodes"] if node["session_id"] == "rebuild")["waiting_on"]
    process, = (node for node in result["nodes"] if node["kind"] == "process")
    assert (wait["kind"], wait["node_id"], wait["detail"]) == ("process", process["node_id"], None)
    assert process["parent_node_id"] == nodes["rebuild"]


def test_a_compressed_chat_still_shows_its_wait(chats, lead, thread):
    thread.waiting_brief("one", "p1")
    tip = thread.compress()
    node, = (n for n in chats.family(lead)["nodes"] if n["kind"] == "teammate")
    assert node["session_id"] == tip and node["step_kind"] == "waiting_helpers"
    assert [wait["title"] for wait in node["waiting_on"]] == ["just build"]


def test_a_wait_three_profiles_down_is_seen(chats, lead, thread):
    """Neither the lead's profile nor its first look at the others leads there: a later read of that store does."""
    deeper = chats.chat("compile", "iris", under=thread)
    deeper.waiting_brief("one", "p1")
    assert chats.node(deeper, lead)["step_kind"] == "waiting_helpers"
    assert chats.node(thread, lead)["waiting_on"][0]["detail"] == "waiting on 1 background process"


def test_a_process_a_subagent_started_is_what_its_thread_waits_on(chats, lead, thread):
    chats.chat("sub", "matisse", under=thread, kind="helper", cause="success")
    thread.brief("one")
    turn = thread.claim()
    assert thread.arm("p1", turn, session_id="sub")
    thread.settle(turn)
    result = chats.family(lead)
    nodes = {node["title"]: node for node in result["nodes"]}
    assert nodes["rebuild"]["step_kind"] == "waiting_helpers"
    assert nodes["rebuild"]["waiting_on"][0]["node_id"] == nodes["just build"]["node_id"]
    assert nodes["just build"]["parent_node_id"] == nodes["sub"]["node_id"] and nodes["sub"]["status"] == "done"


def test_the_thread_is_the_live_leaf_and_not_the_process_it_waits_on(chats, lead, thread):
    thread.waiting_brief("one", "p1")
    process = SimpleNamespace(key=("matisse", "p1"))
    overview, = chats.overview(process)["roots"]
    assert [leaf["session_id"] for leaf in overview["live_leaves"]] == ["rebuild"]
    assert overview["live_count"] == 2
    # Cut off by a restart the thread is not live, so the process still is what goes on here.
    with sqlite3.connect(chats.root / "matisse" / "state.db") as conn:
        conn.execute("UPDATE session_admissions SET status='unknown'")
    overview, = chats.overview(process)["roots"]
    assert [leaf["kind"] for leaf in overview["live_leaves"]] == ["process"]


def test_a_failed_helper_of_a_waiting_thread_is_not_yet_anyones_problem(chats, lead, thread):
    chats.chat("sub", "matisse", under=thread, kind="helper", cause="error")
    thread.waiting_brief("one", "p1")
    assert chats.overview()["failed"] == []
    thread.stop()
    assert [node["title"] for node in chats.overview()["failed"]] == ["sub"]
