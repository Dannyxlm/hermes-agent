"""Zero-kill handoff between two compute-host children, over real processes and pipes.

The child is a small script that speaks ``compute_host``'s frames: what is under test is which
child gets which frame, and when the superseded one is allowed to go."""

from __future__ import annotations

import os
import queue
import sys
import threading
from collections import defaultdict
from types import SimpleNamespace

import psutil
import pytest

from hermes_constants import get_hermes_home
from tests.waiting import wait_until
from tui_gateway import server
from tui_gateway.host_supervisor import HostSupervisor

pytestmark = pytest.mark.platforms("posix")  # children are killed with SIGKILL

_CHILD = r'''
import json, os, sys
name, sha, home, flags = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
boot = f"{name}-{os.getpid()}"
turns, background, held = {}, set(), []

def out(**frame):
    print(json.dumps({**frame, "boot_id": boot}), flush=True)

def rpc(sid, message):
    out(type="rpc", sid=sid, message={"jsonrpc": "2.0", **message})

def end(sid, **extra):
    out(type="turn.end", sid=sid, request_id=turns.pop(sid), **extra)

if "dies" in flags:
    sys.exit(7)
out(type="hello", host_pid=os.getpid(), build_sha=sha, hermes_home=home)
for raw in sys.stdin:
    f = json.loads(raw)
    kind, sid, rid = f["type"], f.get("sid", ""), f.get("request_id", "")
    if kind == "turn.start":
        turns[sid] = rid
        out(type="turn.started", sid=sid, request_id=rid)
        if f["text"] == "ask":
            rpc(sid, {"id": f"srq-{sid}", "method": "clarify", "params": {"session_id": sid}})
        elif f["text"] == "background":
            background.add(sid)
            end(sid)
        elif f["text"] == "quick":
            end(sid)
    elif kind == "respond":
        asked = f["params"]["frame"]["id"]
        out(type="respond.ack", sid=sid, request_id=rid, response={"result": {"status": "ok"}})
        rpc(sid, {"method": "event", "params": {
            "type": "request.cancel", "session_id": sid, "payload": {"id": asked}}})
        end(sid, answer=f["params"]["frame"]["result"])
    elif kind == "interrupt":
        end(sid, interrupted=True)
    elif kind == "control" and f.get("op") == "hold":
        held.append((sid, rid))
    elif kind == "control":
        if f.get("op") == "release":
            for held_sid, held_rid in held:
                out(type="control.ack", sid=held_sid, request_id=held_rid)
            held.clear()
        background.discard(sid)
        out(type="control.ack", sid=sid, request_id=rid)
    elif kind == "status" and "stock" in flags:
        out(type="error", request_id=rid, message="unknown frame type: status")
    elif kind == "status":
        active = sorted({*turns, *background})
        out(type="status.ack", request_id=rid, open_work=bool(active), active_sids=active)
    elif kind == "shutdown":
        out(type="shutdown.ack", request_id=rid)
        break
'''
HOME = "/hermes/home"


class Gateway:
    """The serving side: a supervisor plus everything its clients would have been told."""

    def __init__(self, tmp_path, *, flags=(), **kwargs):
        self.script = tmp_path / "child.py"
        self.script.write_text(_CHILD, encoding="utf-8")
        self.registry = tmp_path / "state" / "host.json"
        self.rpc: list[dict] = []
        self.ends: dict[str, list[dict]] = defaultdict(list)
        self.sup = HostSupervisor(
            registry_path=self.registry, argv=self.argv("blue", *flags), cwd=tmp_path, env={},
            rpc_sink=self.rpc.append, expected_build_sha="unknown", expected_hermes_home=HOME, autostart=False,
            **kwargs)
        self._verdicts: list[bool] = []
        decide = self.sup._maybe_retire_draining_gen

        def watched(gen, **kw):
            self._verdicts.append(decide(gen, **kw))
            return self._verdicts[-1]
        self.sup._maybe_retire_draining_gen = watched
        self.sup.start()

    def argv(self, name, *flags, sha="", home=HOME):
        return [sys.executable, "-S", str(self.script), name, sha, home, *flags]

    def handoff(self, *flags, **kwargs):
        return self.sup.handoff_generation(argv=self.argv("green", *flags), **kwargs)

    def turn(self, sid, text="run"):
        """Submit a turn and return once the child has it."""
        self.sup.submit_turn({"sid": sid, "request_id": f"turn-{sid}", "text": text}, on_complete=self.ends[sid].append)
        if text == "ask":
            wait_until(lambda: self.asked(sid), what=f"{sid} asks its question")

    def asked(self, sid):
        return [m for m in self.rpc if m.get("id") == f"srq-{sid}"]

    def answer(self, sid, **kwargs):
        return self.sup.respond(sid, {"frame": {"jsonrpc": "2.0", "id": f"srq-{sid}", "result": "yes"}}, **kwargs)

    def end_of(self, sid):
        """The turn's one terminal frame."""
        wait_until(lambda: self.ends[sid], what=f"{sid}'s turn to finish")
        assert len(self.ends[sid]) == 1
        return self.ends[sid][0]

    def states(self):
        return [gen["state"] for gen in self.sup.generations()]

    def blue_was_let_go(self):
        """The drain monitor's first decision. Its own: a second caller would race its probe."""
        wait_until(lambda: self._verdicts, what="the drain monitor to look at blue")
        return self._verdicts[0]

    def retired(self):
        return wait_until(lambda: self.states() == ["active"], what="the drained child to go")

    def errors(self):
        return [m["params"]["session_id"] for m in self.rpc if m.get("params", {}).get("type") == "error"]


@pytest.fixture
def gateway(tmp_path):
    made = []

    def make(**kwargs):
        made.append(Gateway(tmp_path, **kwargs))
        return made[-1]
    yield make
    for each in made:
        each.sup.shutdown()


def _name(boot_id):
    return boot_id.partition("-")[0]


def test_without_a_handoff_there_is_one_child_on_the_configured_registry(gateway):
    gw = gateway()
    assert _name(gw.sup.boot_id) == "blue" and gw.sup.known_boot_ids() == {gw.sup.boot_id}
    gw.turn("s", "quick")
    assert gw.end_of("s")["boot_id"] == gw.sup.boot_id
    assert gw.sup.control("s", route_name="session.save")["type"] == "control.ack"
    assert gw.states() == ["active"] and [p.name for p in gw.registry.parent.iterdir()] == ["host.json"]
    assert not (gw.sup.closing or gw.sup.stopped_respawning or gw.sup.respawn_pending)
    pid = gw.sup.pid
    gw.sup.shutdown()
    assert not psutil.pid_exists(pid) and not gw.registry.exists()


def test_the_default_registry_is_the_one_a_gateway_already_uses():
    sup = HostSupervisor(autostart=False)
    assert sup.registry_path == get_hermes_home() / "state" / "dashboard-compute-host.json"
    assert sup.known_boot_ids() == frozenset() and not sup.is_running() and sup.pid == 0


def test_running_turns_stay_on_blue_while_new_ones_run_on_green(gateway):
    gw = gateway()
    blue_pid, blue_boot = gw.sup.pid, gw.sup.boot_id
    gw.turn("asks", "ask")
    gw.turn("runs")
    result = gw.handoff()

    assert result["previous"]["pid"] == blue_pid and result["previous"]["pending_turns"] == ["turn-asks", "turn-runs"]
    assert gw.sup.pid == result["pid"] != blue_pid and psutil.pid_exists(blue_pid)
    assert gw.sup.known_boot_ids() == {blue_boot, gw.sup.boot_id}
    assert {p.name for p in gw.registry.parent.iterdir()} == {"host.json", f"host.{result['gen_id']}.json"}

    gw.turn("new", "ask")  # a turn runs on each child at the same time
    assert gw.answer("asks")["boot_id"] == blue_boot
    assert (gw.end_of("asks")["boot_id"], gw.end_of("asks")["answer"]) == (blue_boot, "yes")
    assert gw.states() == ["active", "draining"]  # blue still owes "runs"
    gw.sup.interrupt("runs")
    assert gw.end_of("runs")["boot_id"] == blue_boot and gw.end_of("runs")["interrupted"]

    gw.retired()
    wait_until(lambda: not psutil.pid_exists(blue_pid), what="blue to exit")
    assert not gw.registry.exists() and gw.sup.known_boot_ids() == {gw.sup.boot_id}
    assert gw.answer("new")["boot_id"] == gw.end_of("new")["boot_id"] == gw.sup.boot_id
    gw.ends.clear()
    gw.turn("asks", "quick")  # a session blue has finished with moves over
    assert gw.end_of("asks")["boot_id"] == gw.sup.boot_id
    assert gw.errors() == []


def test_blue_stays_until_its_host_reports_no_open_work(gateway):
    gw = gateway()
    blue_boot = gw.sup.boot_id
    gw.turn("s", "background")
    gw.end_of("s")
    gw.handoff()  # nothing is pending on this side of the pipe any more
    assert not gw.blue_was_let_go() and gw.states() == ["active", "draining"]
    # The session still belongs to the child holding its work, so its controls go there.
    assert gw.sup.control("s", route_name="session.save")["boot_id"] == blue_boot
    gw.retired()


def test_a_control_that_answers_late_keeps_blue_until_it_is_adopted(gateway):
    gw = gateway()
    blue_boot, known_at_ack, late = gw.sup.boot_id, [], []

    def on_late_ack(frame):
        known_at_ack.append(gw.sup.known_boot_ids())
        late.append(frame)
    with pytest.raises(queue.Empty):
        gw.sup.control("s", route_name="session.compress", payload={"op": "hold"}, timeout=0.01,
                       on_late_ack=on_late_ack)
    gw.handoff()
    assert not gw.blue_was_let_go()  # its status says idle; the ack is still owed
    gw.sup.control("s", route_name="session.save", payload={"op": "release"})
    wait_until(lambda: late, what="the late ack")
    assert late[0]["type"] == "control.ack" and late[0]["boot_id"] == blue_boot
    assert blue_boot in known_at_ack[0]  # the bridge would have accepted what it publishes
    gw.retired()


def test_a_child_that_cannot_report_status_drains_by_what_crossed_the_pipe(gateway):
    gw = gateway(flags=["stock"])
    gw.turn("s", "ask")
    gw.handoff("stock")
    assert gw.states() == ["active", "draining"]
    gw.answer("s")
    gw.end_of("s")
    gw.retired()
    assert gw.errors() == []


@pytest.mark.parametrize("green, expected_sha, error", [
    (dict(flags=["dies"]), None, "hello"),
    (dict(home="/somebody/else"), None, "HERMES_HOME mismatch"),
    (dict(sha="old"), "new", "build mismatch"),
])
def test_a_green_that_fails_to_boot_changes_nothing(gateway, green, expected_sha, error):
    gw = gateway()
    pid, boot = gw.sup.pid, gw.sup.boot_id
    gw.turn("s", "ask")
    flags = green.pop("flags", [])
    with pytest.raises(RuntimeError, match=error):
        gw.sup.handoff_generation(argv=gw.argv("green", *flags, **green), expected_build_sha=expected_sha)
    assert (gw.sup.pid, gw.sup.boot_id, gw.states()) == (pid, boot, ["active"])
    assert gw.sup.known_boot_ids() == {boot} and [p.name for p in gw.registry.parent.iterdir()] == ["host.json"]
    gw.answer("s")
    assert gw.end_of("s")["type"] == "turn.end" and gw.errors() == []


def test_green_is_accepted_whatever_its_build_unless_one_was_asked_for(gateway):
    gw = gateway()
    gw.sup.expected_build_sha = "old"  # describes blue; green is the new build by definition
    assert gw.sup.handoff_generation(argv=gw.argv("green", sha="new"))["build_sha"] == "new"
    gw.retired()
    assert gw.sup.handoff_generation(argv=gw.argv("green", sha="newer"), expected_build_sha="newer")


def test_blue_crash_while_draining_fails_only_what_blue_owed(gateway):
    gw = gateway()
    late = []
    gw.turn("lost", "ask")
    with pytest.raises(queue.Empty):
        gw.sup.control("lost", route_name="session.compress", payload={"op": "hold"}, timeout=0.01,
                       on_late_ack=late.append)
    blue_pid = gw.sup.pid
    gw.handoff()
    green_pid = gw.sup.pid
    gw.turn("kept", "ask")
    os.kill(blue_pid, 9)

    assert gw.end_of("lost")["type"] == "turn.error" and gw.end_of("lost")["reason"] == "crash"
    wait_until(lambda: late, what="the late control to be failed")
    assert late[0]["type"] == "control.error"
    gw.retired()
    assert gw.sup.pid == green_pid and not gw.sup.respawn_pending  # a drained build is not brought back
    gw.answer("kept")
    assert gw.end_of("kept")["type"] == "turn.end" and gw.errors() == ["lost"]


def test_green_crash_respawns_green_and_leaves_blue_draining(gateway):
    gw = gateway()
    blue_boot = gw.sup.boot_id
    gw.turn("old", "ask")
    gen_id = gw.handoff()["gen_id"]
    green_pid = gw.sup.pid
    gw.turn("new")
    os.kill(green_pid, 9)
    assert gw.end_of("new")["type"] == "turn.error"
    wait_until(lambda: gw.sup.is_running() and gw.sup.boot_id and gw.sup.pid != green_pid, what="a new green")
    assert _name(gw.sup.boot_id) == "green" and gw.sup.generations()[0]["gen_id"] == gen_id
    assert gw.answer("old")["boot_id"] == blue_boot and gw.end_of("old")["type"] == "turn.end"
    assert gw.errors() == ["new"]


def test_a_blue_that_never_finishes_is_stopped_at_its_deadline(gateway):
    gw = gateway()
    blue_pid = gw.sup.pid
    gw.turn("stuck", "ask")
    gw.handoff(drain_timeout_s=0.3)
    assert gw.end_of("stuck") == {"type": "turn.error", "sid": "stuck", "request_id": "turn-stuck", "reason": "crash",
                                  "message": "compute host stopped at its drain deadline"}
    gw.retired()
    assert not psutil.pid_exists(blue_pid)


def test_shutdown_stops_every_generation(gateway):
    gw = gateway()
    gw.turn("s", "ask")
    pids = [gw.sup.pid]
    gw.handoff()
    pids.append(gw.sup.pid)
    gw.sup.shutdown()
    assert not any(map(psutil.pid_exists, pids)) and list(gw.registry.parent.iterdir()) == []


def test_the_bridge_adopts_frames_from_a_draining_child_and_no_other(monkeypatch):
    monkeypatch.setattr(server, "_transfer_active_session_slot", lambda *a, **kw: True)

    def adopted_key(supervisor, boot_id):
        monkeypatch.setattr(server, "_compute_host_supervisor", supervisor, raising=False)
        parent = {"history_lock": threading.Lock(), "session_key": "before", "history_version": 1}
        server._apply_compute_host_metadata_mirror(
            parent, {"sid": "s", "boot_id": boot_id, "session_key": "after", "history_version": 2})
        return parent["session_key"]
    draining = SimpleNamespace(boot_id="green", known_boot_ids=lambda: frozenset({"green", "blue"}))
    assert [adopted_key(draining, boot) for boot in ("green", "blue", "gone")] == ["after", "after", "before"]
    single = SimpleNamespace(boot_id="green")
    assert [adopted_key(single, boot) for boot in ("green", "blue")] == ["after", "before"]
