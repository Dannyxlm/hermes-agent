"""Edit and Retry under ``dashboard.turn_isolation``: a cut reaches the store AND the model.

Turns run in the compute-host child, which holds the live history; ``prompt.submit`` cuts the chat in the
parent. The parent used to look the target up in the history it had when the chat was opened (4018 for every
later message), and the child kept its own copy, so a cut alone would still have sent the dropped turns to the
model. Real ``tui_gateway.entry`` process, its real compute-host child, a real state.db and a loopback model
that records each request: the assertions are on what the store keeps and what the model is sent.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.core.chaos._helpers import hermetic_env, kill_tagged, new_tag, write_chaos_home
from tests.e2e.core.chaos._tui_rpc import TuiGatewayProcess, env_for_gateway, gateway_cwd
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux")  # kill_tagged reads /proc

BOOT_S = 180.0
TURN_S = 120.0
CONFIG = (
    "dashboard:\n  turn_isolation: true\n"
    "auxiliary:\n  title_generation:\n    enabled: false\n")


def _text(content: Any) -> str:
    return content if isinstance(content, str) else " ".join(str(p.get("text", "")) for p in content or ())


class Desk:
    """One client of the gateway process."""

    def __init__(self, root: Path, model: FakeLLMServer, tag: str) -> None:
        self.model = model
        home, self.hermes_home = write_chaos_home(
            root, model.base_url, stale_timeout=60, request_timeout=60, extra=CONFIG)
        # The manual-compression case needs the engine; no chat here is long enough to trigger it alone.
        config = self.hermes_home / "config.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace(
            "compression:\n  enabled: false\n",
            "compression:\n  enabled: true\n  in_place: true\n  protect_first_n: 0\n  protect_last_n: 2\n"),
            encoding="utf-8")
        self.profile = self.hermes_home / "profiles" / "side"  # its own store, like any named profile
        self.profile.mkdir(parents=True)
        for name in ("config.yaml", ".env"):
            (self.profile / name).write_text((self.hermes_home / name).read_text(encoding="utf-8"), encoding="utf-8")
        self.stores: dict[str, Path] = {}
        work = gateway_cwd(root)
        self.gw = TuiGatewayProcess(env_for_gateway(hermetic_env(home, self.hermes_home, tag), work),
                                    work, root / "gateway.log")
        assert self.gw.wait_event(lambda e: e["type"] == "gateway.ready", timeout=BOOT_S), self.gw.tail()

    def open(self, text: str, earlier: str = "", **params: Any) -> tuple[str, str]:
        """A new chat whose first prompt ran on the compute host; with ``earlier``, a chat that said that, was
        closed, and is opened from history for ``text``.

        The host owns a chat only when its first prompt beats the agent the parent pre-warms, so it is sent
        at once; a loaded box can still lose that race, and then a fresh chat is tried."""
        for _ in range(5):
            method, which = "session.create", {}
            if earlier:
                old, stored = self.open(earlier, **params)
                self.settle(old)
                self.gw.call("session.close", {"session_id": old})
                method, which = "session.resume", {"session_id": stored}
            made = self.gw.call(method, {"cols": 80, "source": "desktop", **which, **params}, timeout=BOOT_S)
            sid, start = made["session_id"], self.gw.event_count()
            reply = self.gw.call("prompt.submit", {"session_id": sid, "text": text}, timeout=TURN_S)
            self.finish(sid, start)
            if reply.get("turn_isolation"):
                stored = stored if earlier else made["stored_session_id"]
                self.stores[stored] = (self.profile if "profile" in params else self.hermes_home) / "state.db"
                return sid, stored
        raise AssertionError("no chat reached the compute host" + self.gw.tail())

    def open_in_parent(self, text: str) -> tuple[str, str]:
        """A new chat whose agent the parent pre-warmed first, so its turns never use the compute host."""
        start = self.gw.event_count()
        made = self.gw.call("session.create", {"cols": 80, "source": "desktop"}, timeout=BOOT_S)
        sid, stored = made["session_id"], made["stored_session_id"]
        assert self.gw.wait_event(lambda e: e.get("session_id") == sid and e["type"] == "session.info"
                                  and not e["payload"].get("lazy"), timeout=BOOT_S, start=start), self.gw.tail()
        self.stores[stored] = self.hermes_home / "state.db"
        self.ask(sid, text, hosted=False)
        return sid, stored

    def settle(self, sid: str) -> None:
        """Wait until the previous turn has ended in the parent too."""
        def idle() -> bool:
            live = self.gw.call("session.active_list")["sessions"]
            return all(row["status"] == "idle" for row in live if row["id"] == sid)
        wait_until(idle, timeout=TURN_S, interval=0.05, what="the previous turn to settle")

    def finish(self, sid: str, start: int) -> None:
        done = self.gw.wait_event(
            lambda e: e.get("session_id") == sid and e["type"] == "message.complete", timeout=TURN_S, start=start)
        assert done is not None and done["payload"]["status"] == "complete", (done, self.gw.tail())

    def submit(self, sid: str, text: str, **params: Any) -> dict[str, Any]:
        """The raw reply."""
        self.settle(sid)
        return self.gw.wait_response(
            self.gw.send("prompt.submit", {"session_id": sid, "text": text, **params}), TURN_S)

    def ask(self, sid: str, text: str, *, hosted: bool = True, **params: Any) -> dict[str, Any]:
        """Submit, require the expected path, and wait for the turn to end."""
        start = self.gw.event_count()
        frame = self.submit(sid, text, **params)
        assert "error" not in frame, (frame, self.gw.tail())
        assert frame["result"]["status"] == "streaming", frame
        assert bool(frame["result"].get("turn_isolation")) is hosted, frame
        self.finish(sid, start)
        return frame["result"]

    def rows(self, stored: str) -> list[sqlite3.Row]:
        with sqlite3.connect(f"file:{self.stores[stored]}?mode=ro", uri=True, timeout=10) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT id, role, content, active FROM messages WHERE session_id = ? ORDER BY id",
                                (stored,)).fetchall()

    def live(self, stored: str) -> list[str]:
        return [r["content"] for r in self.rows(stored) if r["active"] and r["content"]]

    def row_id(self, stored: str, text: str) -> int:
        """The live user row showing ``text``."""
        found = [r["id"] for r in self.rows(stored) if r["active"] and r["role"] == "user" and r["content"] == text]
        assert len(found) == 1, (text, self.live(stored))
        return found[0]

    def sent(self) -> list[str]:
        """What the newest model request carried, without the system prompt."""
        return [_text(m["content"]) for m in self.model.main_requests()[-1]["messages"]
                if m["role"] != "system" and _text(m["content"])]

    def cut(self, sid: str, stored: str, target: str, text: str, **params: Any) -> dict[str, Any]:
        known = [r["id"] for r in self.rows(stored)]
        return self.ask(sid, text, truncate_before_row_id=self.row_id(stored, target), confirm_truncate=True,
                        rebind_survivor_row_ids=known, **params)


@pytest.fixture(scope="module")
def desk(tmp_path_factory: pytest.TempPathFactory):
    tag = new_tag()

    def answer(record: dict[str, Any]) -> Any:
        last = record["body"]["messages"][-1]
        text = _text(last["content"])
        if last["role"] == "user" and text.startswith("run "):
            return ToolCall("terminal", {"command": f"echo {text.split()[1]}"})
        return Text(f"re: {text.splitlines()[-1]}" if last["role"] == "user" else "re: the tool ran")

    with FakeLLMServer(answer) as model:
        client = Desk(tmp_path_factory.mktemp("isolated-rewind"), model, tag)
        try:
            client.open("warm-up")  # an install's first message carries an onboarding note
            yield client
        finally:
            client.gw.kill()
            kill_tagged(tag)


def test_the_gateway_advertises_it(desk: Desk) -> None:
    """The app shows Edit and Retry only when all three hold."""
    caps = desk.gw.call("mobile.capabilities")
    assert caps["protocol_version"] == 1
    assert "message_rewind" in caps["features"]
    assert caps["feature_versions"]["message_rewind"] == 1


def test_edits_of_a_new_chat_reach_the_store_and_the_model(desk: Desk) -> None:
    """A new chat: edit the last message, edit an earlier one straight after, then the first one."""
    sid, stored = desk.open("one")
    for text in ("run tool", "three"):
        desk.ask(sid, text)
    original = desk.rows(stored)
    before = {r["content"]: r["id"] for r in original}

    result = desk.cut(sid, stored, "three", "three, edited")
    kept = desk.live(stored)
    assert kept[:3] == ["one", "re: one", "run tool"] and kept[-2:] == ["three, edited", "re: three, edited"]
    assert "three" not in kept and len(kept) == len(set(kept))
    assert desk.sent() == kept[:-1]
    # The kept rows are the same rows; the dropped ones are archived, not deleted.
    survivors = result["survivor_row_id_map"]
    assert survivors[str(before["one"])] == before["one"] and survivors[str(before["three"])] is None
    assert [r["active"] for r in desk.rows(stored) if r["content"] in {"three", "re: three"}] == [0, 0]
    ahead = [tuple(r) for r in original if r["id"] < before["three"]]  # the tool call and its result included
    assert len(ahead) == 6 and [tuple(r) for r in desk.rows(stored)][:6] == ahead

    desk.cut(sid, stored, "run tool", "two, edited", confirm_deep_truncate=True)
    assert desk.live(stored) == ["one", "re: one", "two, edited", "re: two, edited"]
    assert desk.sent() == ["one", "re: one", "two, edited"]

    refused = desk.submit(sid, "one, edited", truncate_before_row_id=before["one"], confirm_truncate=True,
                          confirm_deep_truncate=True)
    assert refused["error"]["code"] == 4028
    assert desk.live(stored) == ["one", "re: one", "two, edited", "re: two, edited"]
    desk.cut(sid, stored, "one", "one, edited", confirm_deep_truncate=True, confirm_empty_truncate=True)
    assert desk.live(stored) == ["one, edited", "re: one, edited"]
    assert desk.sent() == ["one, edited"]

    desk.ask(sid, "carry on")  # an ordinary turn afterwards continues from the cut
    assert desk.sent() == ["one, edited", "re: one, edited", "carry on"]
    assert len(desk.rows(stored)) == len({r["id"] for r in desk.rows(stored)})


@pytest.mark.parametrize("hosted", [True, False])
def test_edit_retry_and_undo_work_wherever_the_chat_runs(desk: Desk, hosted: bool) -> None:
    """``hosted``: the compute host runs the chat. Otherwise the parent pre-warmed its agent and runs it."""
    sid, stored = (desk.open if hosted else desk.open_in_parent)("one")
    for text in ("two", "three"):
        desk.ask(sid, text, hosted=hosted)
    result = desk.cut(sid, stored, "three", "three, edited", hosted=hosted)
    assert result["survivor_row_id_map"]
    assert desk.sent() == ["one", "re: one", "two", "re: two", "three, edited"]

    desk.settle(sid)
    retry = desk.gw.call("command.dispatch", {"session_id": sid, "name": "retry", "arg": ""})
    assert (retry["type"], retry["message"]) == ("send", "three, edited")
    assert desk.live(stored) == ["one", "re: one", "two", "re: two"]
    desk.ask(sid, retry["message"], hosted=hosted)
    assert desk.sent() == ["one", "re: one", "two", "re: two", "three, edited"]

    desk.settle(sid)
    undo = desk.gw.call("command.dispatch", {"session_id": sid, "name": "undo", "arg": "2"})
    assert (undo["type"], undo["message"]) == ("prefill", "two")
    assert desk.live(stored) == ["one", "re: one"]
    desk.ask(sid, "four", hosted=hosted)
    assert desk.sent() == ["one", "re: one", "four"]

    desk.settle(sid)
    assert desk.gw.call("session.undo", {"session_id": sid})["removed"] == 2
    desk.ask(sid, "five", hosted=hosted)
    assert desk.sent() == ["one", "re: one", "five"]
    assert desk.live(stored) == ["one", "re: one", "five", "re: five"]
    # Every dropped message is still stored, once.
    assert sorted(r["content"] for r in desk.rows(stored) if not r["active"] and not r["content"].startswith("re: ")) \
        == ["four", "three", "three, edited", "three, edited", "two"]


def test_compacting_straight_after_undo_does_not_bring_the_turn_back(desk: Desk) -> None:
    """No turn follows an /undo, so the host must hear of the cut before it compacts its own list."""
    sid, stored = desk.open("question 0 " + "x" * 8000)
    for n in range(1, 7):
        desk.ask(sid, f"question {n} " + "x" * 8000)
    desk.settle(sid)
    desk.gw.call("command.dispatch", {"session_id": sid, "name": "undo", "arg": ""})
    assert not any("question 6" in text for text in desk.live(stored))
    compacted = wait_until(lambda: _compress(desk, sid), timeout=TURN_S, interval=0.1, what="the chat to compact")
    assert compacted["removed"] > 0, compacted["summary"]
    assert not any("question 6" in text for text in desk.live(stored))
    desk.ask(sid, "after")
    assert not any("question 6" in text for text in desk.sent())


def test_a_named_profile_cuts_its_own_store(desk: Desk) -> None:
    sid, stored = desk.open("one", profile="side")
    desk.ask(sid, "two")
    desk.cut(sid, stored, "two", "two, edited")
    assert desk.live(stored)[-2:] == ["two, edited", "re: two, edited"] and "two" not in desk.live(stored)
    assert desk.sent()[-1] == "two, edited" and "two" not in desk.sent()


def test_a_chat_opened_from_history_can_edit_a_turn_sent_since(desk: Desk) -> None:
    sid, stored = desk.open("new", earlier="old")
    desk.ask(sid, "newer")
    desk.cut(sid, stored, "newer", "newer, edited")
    assert desk.live(stored) == ["old", "re: old", "new", "re: new", "newer, edited", "re: newer, edited"]
    assert desk.sent() == ["old", "re: old", "new", "re: new", "newer, edited"]
    desk.cut(sid, stored, "old", "old, edited", confirm_deep_truncate=True, confirm_empty_truncate=True)
    assert desk.sent() == ["old, edited"]


@pytest.mark.parametrize("prewarmed", [False, True])
def test_a_reopened_chat_can_be_edited_before_any_new_turn(desk: Desk, prewarmed: bool) -> None:
    """Straight after opening, and once the parent has built its own agent (the turn then runs there)."""
    sid, stored = desk.open("old")
    desk.ask(sid, "older")
    desk.gw.call("session.close", {"session_id": sid})
    target = desk.row_id(stored, "older")
    start = desk.gw.event_count()
    sid = desk.gw.call("session.resume", {"session_id": stored, "cols": 80, "source": "desktop"},
                       timeout=BOOT_S)["session_id"]
    if prewarmed:
        assert desk.gw.wait_event(lambda e: e.get("session_id") == sid and e["type"] == "session.info"
                                  and not e["payload"].get("lazy"), timeout=BOOT_S, start=start)
    start = desk.gw.event_count()
    desk.gw.call("prompt.submit", {"session_id": sid, "text": "older, edited", "truncate_before_row_id": target,
                                   "confirm_truncate": True}, timeout=TURN_S)
    desk.finish(sid, start)
    assert desk.live(stored) == ["old", "re: old", "older, edited", "re: older, edited"]
    assert desk.sent() == ["old", "re: old", "older, edited"]


def test_a_compacted_chat_keeps_its_summary_and_archive(desk: Desk) -> None:
    sid, stored = desk.open("question 0 " + "x" * 8000)
    for n in range(1, 6):
        desk.ask(sid, f"question {n} " + "x" * 8000)
    compacted = wait_until(lambda: _compress(desk, sid), timeout=TURN_S, interval=0.1, what="the chat to compact")
    assert compacted["removed"] > 0, compacted["summary"]
    archived = [r["id"] for r in desk.rows(stored) if not r["active"]]
    assert archived, "precondition: compaction archived the early turns"
    desk.ask(sid, "after")
    head = desk.live(stored)[:-2]
    desk.cut(sid, stored, "after", "after, edited")
    assert desk.live(stored) == [*head, "after, edited", "re: after, edited"]
    assert desk.sent()[-1] == "after, edited" and "after" not in desk.sent()
    assert any("Fake summary" in text for text in desk.sent())
    assert set(archived) <= {r["id"] for r in desk.rows(stored) if not r["active"]}


def _compress(desk: Desk, sid: str) -> dict[str, Any] | None:
    frame = desk.gw.wait_response(desk.gw.send("session.compress", {"session_id": sid}), TURN_S)
    if frame.get("error", {}).get("code") == 4009:
        return None
    assert "error" not in frame, (frame, desk.gw.tail())
    return frame["result"]


def test_an_unknown_row_is_refused_and_nothing_is_written(desk: Desk) -> None:
    sid, stored = desk.open("one")
    desk.ask(sid, "two")
    before = [tuple(r) for r in desk.rows(stored)]
    for target in (999_999_999, before[1][0]):  # no such row; an assistant row
        refused = desk.submit(sid, "nope", truncate_before_row_id=target, confirm_truncate=True,
                              confirm_empty_truncate=True, confirm_deep_truncate=True)
        assert refused["error"]["code"] == 4018
    unconfirmed = desk.submit(sid, "nope", truncate_before_row_id=before[0][0])
    assert unconfirmed["error"]["code"] == 4029
    assert [tuple(r) for r in desk.rows(stored)] == before
    desk.ask(sid, "three")
    assert desk.sent() == ["one", "re: one", "two", "re: two", "three"]
