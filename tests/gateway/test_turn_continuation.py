"""What may start another turn for a turn's work after it ends, decided from the server's own rows."""
import asyncio
import contextvars
import json
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authority import LiveSession, SessionAuthority, admission_row
from gateway.session_context_refs import refused_turn_result
from gateway.session_contract import SessionRef
from gateway.session_finite import (
    TurnContinuation, continuation_scope, current_continuation, execute_finite_admission, finite_turn_scope, is_finite_turn,
    row_is_finite)
from gateway.session_ingress import execute_admission
from gateway.session_managed_worker import _bootstrap, _unsupported_command_result
from gateway.session_policy import LocalSessionPolicy
from persistence.conversation.sessions import NewSession
from tests.fixtures.thread_waits import ThreadLedger
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tests.persistence_sqlite.core._fork_store import SessionDB

NOTICE = {"display_v1": {"kind": "internal_notification"}}


class Chat:
    """One chat of a real store and the gateway state its turns run under."""

    def __init__(self, home, monkeypatch):
        self.home, self.monkeypatch = home, monkeypatch
        self.store = storage_handle(home)
        self.ledger = ThreadLedger(self.store, "chat")
        self.route = "agent:main:local:dm:chat"

    def opened_by_the_thread_tool(self):
        with SessionDB(self.home / "state.db") as db:
            db.record_launch(launch_id="thread:chat", kind="lane", launcher_profile="default",
                             launcher_session_id="lead", child_profile="default")
            db.bind_launch("thread:chat", child_session_id="chat")

    def compress(self):
        """Continue the chat in a new session, as context compression does."""
        self.store.sessions.end("chat", "compression")
        self.store.sessions.create(NewSession(session_id="chat-2", source="gui", parent_session_id="chat"))
        self.ledger.session_id = "chat-2"

    def config(self, text):
        (self.home / "config.yaml").write_text(text, encoding="utf-8")

    def runs(self, record):
        """Claim this turn and run it through the gateway: what the agent's tools see."""
        row = admission_row(self.ledger.claim())
        assert row["admission_id"] == record.admission_id
        ref = SessionRef(str(self.home), self.ledger.session_id)
        authority = SimpleNamespace(
            profile_id=str(self.home), persistence=self.store, runner=SimpleNamespace(),
            logical_owner=lambda session_id: session_id,
            sessions={ref.session_id: LiveSession(SimpleNamespace(platform=None, user_id="human"), self.route)})
        seen = []

        async def execute(authority, ref, row):
            seen.append((current_continuation(), is_finite_turn()))

        self.monkeypatch.setattr("gateway.session_ingress.execute_admission", execute)
        asyncio.run(execute_finite_admission(authority, ref, row))
        assert current_continuation() == TurnContinuation()  # nothing leaks out of the turn
        self.ledger.settle(SimpleNamespace(**row))
        continuation, finite = seen[0]
        assert continuation.admission_id == record.admission_id
        return SimpleNamespace(mode=continuation.mode, root=continuation.root_admission_id, finite=finite,
                               session_key=continuation.session_key)


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("tools.thread_state.homes", lambda: {"default": tmp_path.resolve()})
    monkeypatch.setattr("tools.thread_state.profile_of", lambda home: "default")
    return Chat(tmp_path, monkeypatch)


def _update(chat, payload=NOTICE):
    return chat.ledger.admit("thread_update:abc", payload={"text": "[Thread update]", "finite": True, **payload})


def _follow_up(chat):
    """A brief that started a build and ended its turn, and the turn that reports the build."""
    root = chat.ledger.waiting_brief("one", "p1")
    return root, chat.ledger.completion("p1")


def test_a_brief_in_a_thread_can_be_continued_by_its_processes(chat):
    chat.opened_by_the_thread_tool()
    brief = chat.ledger.brief("one")
    turn = chat.runs(brief)
    assert (turn.mode, turn.root, turn.finite, turn.session_key) == ("processes", brief.admission_id, True, chat.route)


def test_a_follow_up_works_for_its_brief_and_is_finite(chat):
    chat.opened_by_the_thread_tool()
    root, follow_up = _follow_up(chat)
    turn = chat.runs(follow_up)
    assert (turn.mode, turn.root, turn.finite) == ("processes", root.admission_id, True)


def test_the_switch_stops_new_waits_but_the_turns_keep_their_brief(chat):
    chat.opened_by_the_thread_tool()
    chat.config("threads:\n  waiting: false\n")
    root, follow_up = _follow_up(chat)
    turn = chat.runs(follow_up)
    assert (turn.mode, turn.root, turn.finite) == ("none", root.admission_id, True)
    brief = chat.ledger.brief("two")
    turn = chat.runs(brief)
    assert (turn.mode, turn.root) == ("none", brief.admission_id)


def test_the_switch_is_read_from_the_chats_own_profile(chat, tmp_path_factory, monkeypatch):
    launch_home = tmp_path_factory.mktemp("launch")
    (launch_home / "config.yaml").write_text("threads:\n  waiting: false\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    chat.opened_by_the_thread_tool()
    assert chat.runs(chat.ledger.brief("one")).mode == "processes"


def test_other_threads_settings_leave_it_on(chat):
    chat.opened_by_the_thread_tool()
    chat.config("threads:\n  default_option: review\n")
    assert chat.runs(chat.ledger.brief("one")).mode == "processes"


def test_a_persons_turn_is_untouched(chat):
    chat.opened_by_the_thread_tool()
    turn = chat.runs(chat.ledger.admit("typed"))
    assert (turn.mode, turn.root, turn.finite) == ("none", None, False)


def test_a_persons_turn_that_read_the_result_first_stays_theirs(chat):
    chat.opened_by_the_thread_tool()
    chat.ledger.waiting_brief("one", "p1")
    person = chat.ledger.admit("typed")
    chat.ledger.release("p1", "consumed", consumer=person)
    turn = chat.runs(person)
    assert (turn.mode, turn.root, turn.finite) == ("none", None, False)


def test_a_brief_id_typed_into_an_ordinary_chat_waits_for_nothing(chat):
    turn = chat.runs(chat.ledger.brief("one"))
    assert (turn.mode, turn.root, turn.finite) == ("none", None, True)


def test_a_brief_id_on_an_interactive_message_waits_for_nothing(chat):
    chat.opened_by_the_thread_tool()
    turn = chat.runs(chat.ledger.admit("thread-send-typed"))
    assert (turn.mode, turn.root, turn.finite) == ("none", None, False)


def test_a_thread_update_in_a_lead_chat_can_be_continued_by_anything(chat):
    turn = chat.runs(_update(chat))
    assert (turn.mode, turn.root, turn.finite) == ("all", None, True)


def test_a_thread_update_with_the_switch_off_is_an_ordinary_finite_turn(chat):
    chat.config("threads:\n  waiting: false\n")
    turn = chat.runs(_update(chat))
    assert (turn.mode, turn.root, turn.finite) == ("none", None, True)


@pytest.mark.parametrize("payload", [{}, {"display_v1": {"kind": "hidden"}}], ids=["unmarked", "other_kind"])
def test_a_thread_update_id_the_server_did_not_mark_gets_nothing(chat, payload):
    assert chat.runs(_update(chat, payload)).mode == "none"


@pytest.mark.parametrize("compressed", [False, True])
def test_a_thread_is_never_a_lead_chat(chat, compressed):
    chat.opened_by_the_thread_tool()
    if compressed:
        chat.compress()
    turn = chat.runs(_update(chat))
    assert (turn.mode, turn.root) == ("none", None)


def test_a_compressed_thread_still_takes_briefs(chat):
    chat.opened_by_the_thread_tool()
    chat.compress()
    brief = chat.ledger.brief("one")
    turn = chat.runs(brief)
    assert (turn.mode, turn.root) == ("processes", brief.admission_id)


@pytest.mark.parametrize("changes, mode", [
    ({"source": "gui"}, "all"),
    ({"source": "oneshot"}, "none"),
    ({"source": "cron"}, "none"),
    ({"source": "kanban", "kanban_json": "{}"}, "none"),
    ({"source": "cli", "ignore_user_config": True}, "none"),
], ids=["desktop", "oneshot", "cron", "kanban", "managed_worker"])
def test_only_a_chat_that_outlives_the_turn_is_continued(chat, monkeypatch, changes, mode):
    policy = LocalSessionPolicy(**{"platform": "cli", "cwd": "/", "model": "m", "toolsets": (), "config_json": "{}",
                                   "request_json": "{}", "terminal_json": "{}", **changes})
    monkeypatch.setattr("gateway.session_policy.policy_for_source", lambda runner, source: policy)
    assert chat.runs(_update(chat)).mode == mode


def _rows(chat):
    chat.opened_by_the_thread_tool()
    root, _ = _follow_up(chat)
    follow_up = admission_row(chat.ledger.claim())
    assert "finite" not in follow_up["payload"] and follow_up["root_admission_id"] == root.admission_id
    return follow_up, {**follow_up, "root_admission_id": None}


@pytest.fixture
def unrun_turn(chat, monkeypatch):
    """The result the gateway commits for a turn its handler answered without running."""
    async def handle(event):
        return "The gateway is draining."

    async def run(row):
        store = SimpleNamespace(lookup_by_session_key=lambda route: None)
        live = LiveSession(SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id="human"), chat.route)
        authority = SessionAuthority(
            SimpleNamespace(_draining=False, _handle_message=handle, _adapter_for_source=lambda source: None, session_store=store),
            profile_id=str(chat.home), instance_id="owner", epoch=chat.ledger.epoch, persistence=chat.store)
        authority.sessions["chat"] = live
        text = {**row, "payload": {"text": "go"}}
        await execute_admission(authority, SessionRef(str(chat.home), "chat"), text)
        return authority.pending_results[row["admission_id"]]["result"]

    return lambda row: asyncio.run(run(row))


def test_a_follow_up_that_never_ran_fails(chat, unrun_turn):
    follow_up, plain = _rows(chat)
    assert unrun_turn(follow_up)["failed"] is True
    assert "failed" not in unrun_turn(plain)


def test_a_worker_process_runs_a_follow_up_as_finite(chat, monkeypatch):
    follow_up, plain = _rows(chat)
    monkeypatch.setattr("gateway.session_policy.launch_key", lambda authority, policy: None)
    policy = LocalSessionPolicy(source="cli", platform="cli", cwd="/", model="m", toolsets=(), config_json="{}",
                                request_json="{}", terminal_json="{}", ignore_user_config=True)
    live = SimpleNamespace(source=SimpleNamespace(user_id="human", chat_id="c"), route=chat.route)
    authority = SimpleNamespace(sessions={"chat": live}, runner=None, profile_id=str(chat.home))
    for row, finite in ((follow_up, True), (plain, False)):
        frame = _bootstrap(authority, SessionRef(str(chat.home), "chat"), row, policy, {"execution_id": "x", "session_id": "chat"})
        assert json.loads(frame["policy"]["request_json"])["turn_v1"]["finite"] is finite


def test_a_refused_follow_up_fails_like_any_finite_turn(chat):
    follow_up, plain = _rows(chat)
    assert refused_turn_result(follow_up, "no")["failed"] is True
    assert "failed" not in refused_turn_result(plain, "no")
    for row, failed in ((follow_up, True), (plain, False)):
        row = {**row, "payload": {**row["payload"], "text": "/moa"}}
        assert _unsupported_command_result(row).get("failed", False) is failed
    assert row_is_finite(follow_up) and not row_is_finite(plain)


@pytest.mark.parametrize("mode, detaches", [("none", False), ("processes", False), ("all", True)])
def test_only_a_lead_chats_update_turn_detaches_its_subagents(mode, detaches, monkeypatch):
    from agent.subagents.batch import _resolve_async_wake_sid
    from gateway import session_context

    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)

    def resolve(**kwargs):
        with finite_turn_scope(True), continuation_scope(TurnContinuation(mode)):
            session_context.set_session_vars(async_delivery=True)
            return _resolve_async_wake_sid("", **kwargs)

    assert contextvars.copy_context().run(resolve) == ("" if detaches else None)
    assert contextvars.copy_context().run(resolve, oneshot_session=True) is None
