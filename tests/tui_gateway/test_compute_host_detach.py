"""A compute host that outlives its gateway: the restart itself over real processes and a real
store, and the rules of its socket against an in-process host."""

from __future__ import annotations

import json
import os
import random
import socket
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._admission_store import recover_session_inputs
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.workers._executions import register_worker_execution
from tests.persistence_sqlite.core._fork_store import SessionDB
from tests.waiting import wait_until
from tui_gateway import compute_host_detach as detach
from tui_gateway.compute_host_detach import (
    AdoptionRefused, DetachableComputeHostServer, DetachableHostClient, DetachedExecution,
    EpochHandoffCoordinator, HandoffManifest)

pytestmark = pytest.mark.platforms("posix")

REPO = Path(__file__).resolve().parents[2]
SECRET = "the-adoption-secret"
PARKED = {"deltas": 4, "clarify": "Ship it?"}

_FIRST_GATEWAY = r'''
import json, os, signal, sys, threading
from pathlib import Path
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from tests.persistence_sqlite.core._fork_store import SessionDB
from tui_gateway.compute_host_detach import EpochHandoffCoordinator, create_adoption_secret, spawn_detached_host

home, leaves_by = Path(sys.argv[1]), sys.argv[2]
db = SessionDB(home / "state.db")
epoch = begin_runtime_epoch(db, instance_id="first")
create_adoption_secret(home / "secret")
host = spawn_detached_host(home / "host.sock", secret_file=home / "secret", worker_mode="harness",
                           adoption_window_s=60, log_path=home / "host.log")
seen, asked = [], threading.Event()

def on_frame(frame):
    seen.append(frame)
    if frame.get("message", {}).get("method") == "clarify":
        asked.set()

gateway = EpochHandoffCoordinator(db, epoch=epoch, socket_path=home / "host.sock", secret_file=home / "secret",
                                  manifest_path=home / "handoff.json", on_frame=on_frame)
gateway.connect()
for sid, script in (("streams", {"deltas": 60, "interval_s": 0.02}), ("asks", {"deltas": 4, "clarify": "Ship it?"})):
    db.create_session(sid, source="cli")
    gateway.submit_turn({"sid": sid, "harness": script}, session_id=sid, generation=0)
assert asked.wait(30)
if leaves_by == "detach":
    gateway.detach()
print(json.dumps({"epoch": epoch, "host_pid": host.pid, "seen": seen}), flush=True)
if leaves_by == "sigkill":
    os.kill(os.getpid(), signal.SIGKILL)
'''


def _gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE  # orphaned under an init that never reaps
    except psutil.NoSuchProcess:
        return True


def _text(frames, sid):
    events = [f["message"]["params"] for f in frames if f["type"] == "rpc" and f["sid"] == sid]
    return "".join(e["payload"]["text"] for e in events if e.get("type") == "message.delta")


def _answer(request_id, result="yes"):
    return {"frame": {"jsonrpc": "2.0", "id": request_id, "result": result}}


def _execution_status(db):
    with db._read_ctx() as conn:
        return dict(conn.execute("SELECT session_id, status FROM worker_executions").fetchall())


# ── the restart ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("leaves_by", ["detach", "sigkill"])
def test_turns_and_a_parked_question_survive_a_gateway_restart(tmp_path, leaves_by):
    first = subprocess.run(
        [sys.executable, "-c", _FIRST_GATEWAY, str(tmp_path), leaves_by], cwd=REPO, text=True, capture_output=True,
        timeout=90, stdin=subprocess.DEVNULL, check=False,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (str(REPO), os.environ.get("PYTHONPATH"))))})
    assert first.stdout, first.stderr
    one = json.loads(first.stdout)
    assert first.returncode == (0 if leaves_by == "detach" else -9)
    host = psutil.Process(one["host_pid"])
    secret = (tmp_path / "secret").read_text(encoding="utf-8-sig")
    assert not any(secret in text for text in (*host.cmdline(), *host.environ().values()))

    with closing(SessionDB(tmp_path / "state.db")) as db:
        epoch = begin_runtime_epoch(db, instance_id="second")
        assert epoch == one["epoch"] + 1
        recover_session_inputs(db, epoch=epoch)  # what a gateway's boot does before anything else
        assert _execution_status(db) == {"streams": "unknown", "asks": "unknown"}
        frames: list[dict] = []
        two = EpochHandoffCoordinator.adopt(db, epoch=epoch, manifest=tmp_path / "handoff.json", on_frame=frames.append)
        assert two.attach_ack["pid"] == one["host_pid"] and two.attach_ack["open_work"] is True
        assert {e.sid for e in two.adopted} == {"streams", "asks"} and not two.refused

        (question,) = two.attach_ack["open_requests"]  # asked of a gateway that no longer exists
        ack = two.client.respond("asks", _answer(question["id"]))
        assert ack["response"]["result"]["status"] == "ok"
        assert two.retire_when_drained(timeout_s=30, poll_s=0.02)
        assert not two.lost and _execution_status(db) == {"streams": "terminal", "asks": "terminal"}

    shown = {frame["seq"]: frame for frame in one["seen"] + frames}
    assert sorted(shown) == list(range(1, len(shown) + 1))  # nothing was lost between the two
    if leaves_by == "detach":
        assert len(shown) == len(one["seen"]) + len(frames)  # and nothing was shown twice
    every = [shown[seq] for seq in sorted(shown)]
    assert _text(every, "streams") == "".join(f"{i} " for i in range(60)) and _text(every, "asks") == "0 1 2 3 "
    ends = {f["sid"]: f for f in every if f["type"] in ("turn.end", "turn.error")}
    assert {sid: (f["type"], f["answer"]) for sid, f in ends.items()} == {
        "streams": ("turn.end", None), "asks": ("turn.end", "yes")}
    wait_until(lambda: _gone(one["host_pid"]), what="the retired host to exit")
    assert not (tmp_path / "host.sock").exists() and not (tmp_path / "handoff.json").exists()


@pytest.mark.parametrize("ever_attached", [False, True])
def test_a_host_nobody_adopts_exits_cleanly_after_its_window(tmp_path, ever_attached):
    detach.create_adoption_secret(tmp_path / "secret")
    path = tmp_path / "host.sock"
    host = detach.spawn_detached_host(path, secret_file=tmp_path / "secret", worker_mode="harness",
                                      adoption_window_s=60 if ever_attached else 0.3)
    if ever_attached:
        client = DetachableHostClient(path, epoch=1, adoption_secret=detach.read_adoption_secret(tmp_path / "secret"))
        assert client.attach()["open_work"] is False
        client.submit_turn({"sid": "s", "harness": PARKED})
        ack = client.detach(adoption_window_s=0.3)
        assert ack["ok"] and ack["last_seq"] == client.last_seq
    assert host.wait(timeout=30) == 0
    assert not path.exists()


def test_a_real_worker_host_serves_and_shuts_down(tmp_path):
    """The agent stack behind the socket. No model is configured, so the turn must end in an error."""
    detach.create_adoption_secret(tmp_path / "secret")
    host = detach.spawn_detached_host(tmp_path / "host.sock", secret_file=tmp_path / "secret", boot_id="real-boot",
                                      log_path=tmp_path / "host.log")
    ended: list[dict] = []
    client = DetachableHostClient(
        tmp_path / "host.sock", adoption_secret=detach.read_adoption_secret(tmp_path / "secret"), epoch=1,
        connect_timeout_s=60, on_frame=lambda f: ended.append(f) if f["type"].startswith("turn.e") else None)
    try:
        ack = client.attach()
        assert (ack["boot_id"], ack["pid"], ack["open_work"]) == ("real-boot", host.pid, False)
        client.submit_turn({"sid": "s", "request_id": "t", "session_key": "s", "text": "hello", "history": [], "cwd": str(tmp_path)})
        wait_until(lambda: ended, timeout=60, what="the turn to end")
        assert (ended[0]["request_id"], ended[0]["sid"]) == ("t", "s")
        assert client.status()["pending_turns"] == []
        assert client.shutdown()["ok"]
        assert host.wait(timeout=30) == 0
    finally:
        client.close()
        host.kill()
        host.wait()


# ── what the next epoch may own ──────────────────────────────────────────────

@pytest.fixture
def host(tmp_path):
    made = []

    def make(name="host.sock", **kwargs):
        server = DetachableComputeHostServer(
            tmp_path / name, adoption_secret=SECRET, **{"worker_mode": "harness", **kwargs})
        server.start()
        made.append(server)
        return server
    yield make
    for server in made:
        server.stop()
        assert server.serve_forever() == 0
        assert not server.socket_path.exists()


class Client(DetachableHostClient):
    def __init__(self, server, *, epoch=1, last_seq=0, secret=SECRET):
        self.frames: list[dict] = []
        super().__init__(server.socket_path, adoption_secret=secret, epoch=epoch, last_seq=last_seq,
                         on_frame=self.frames.append)
        self.ack = self.attach()

    def saw(self, kind, sid=None):
        return wait_until(lambda: [f for f in self.frames if f["type"] == kind and sid in (None, f["sid"])],
                          what=f"{kind} for {sid}")

    def question(self, sid):
        return wait_until(lambda: [f["message"]["id"] for f in self.frames if f["type"] == "rpc" and f["sid"] == sid
                                   and f["message"]["method"] == "clarify"], what=f"{sid}'s question")[0]


def _manifest(tmp_path, server, *sids, epoch):
    (tmp_path / "secret").unlink(missing_ok=True)
    (tmp_path / "secret").touch(mode=0o600)
    (tmp_path / "secret").write_text(SECRET, encoding="utf-8")
    return HandoffManifest(
        socket_path=str(server.socket_path), secret_file=str(tmp_path / "secret"), boot_id=server.boot_id,
        epoch=epoch, last_seq=0, executions=tuple(DetachedExecution(f"x-{s}", s, 0, f"turn-{s}", s) for s in sids))


def test_adoption_takes_what_it_may_and_accounts_for_the_rest(tmp_path, host):
    server = host()
    with closing(SessionDB(tmp_path / "state.db")) as db:
        first = begin_runtime_epoch(db, instance_id="first")
        for sid in ("runs", "never-sent", "foreign"):
            db.create_session(sid, source="cli")
            register_worker_execution(db, epoch=first, execution_id=f"x-{sid}", session_id=sid, generation=0,
                                      kind="compute", adoption_secret=SECRET if sid != "foreign" else "another host's")
        one = Client(server, epoch=first)
        one.submit_turn({"sid": "runs", "request_id": "turn-runs", "harness": PARKED})
        asked = one.question("runs")
        one.detach()
        manifest = _manifest(tmp_path, server, "runs", "never-sent", "foreign", epoch=first)

        second = begin_runtime_epoch(db, instance_id="second")
        two = EpochHandoffCoordinator.adopt(db, epoch=second, manifest=manifest)
        assert two.refused == {"x-foreign": "permission_denied"}
        # The host has no trace of this one: its session must not stay blocked by a turn that never ran.
        wait_until(lambda: two.lost, what="the unsent turn to be accounted for")
        assert [e.sid for e in two.lost] == ["never-sent"]
        assert _execution_status(db) == {"runs": "running", "never-sent": "terminal", "foreign": "registered"}
        two.client.respond("runs", _answer(asked))
        wait_until(lambda: _execution_status(db)["runs"] == "terminal", what="the adopted turn to settle")
        two.submit_turn({"sid": "runs", "text": "again"}, session_id="runs", generation=0)  # the session is free
        two.client.close()


def test_a_gateway_that_lost_the_store_leaves_the_host_for_its_successor(tmp_path, host):
    server = host()
    with closing(SessionDB(tmp_path / "state.db")) as db:
        first = begin_runtime_epoch(db, instance_id="first")
        db.create_session("s", source="cli")
        register_worker_execution(db, epoch=first, execution_id="x-s", session_id="s", generation=0, kind="compute",
                                  adoption_secret=SECRET)
        manifest = _manifest(tmp_path, server, "s", epoch=first)
        current = [begin_runtime_epoch(db, instance_id=name) for name in ("second", "third")][-1]
        with pytest.raises(AuthorityRefusal) as refused:
            EpochHandoffCoordinator.adopt(db, epoch=current - 1, manifest=manifest)
        assert refused.value.reason == "stale_epoch"
        with pytest.raises(AdoptionRefused) as mismatch:
            EpochHandoffCoordinator.adopt(db, epoch=current, manifest=replace(manifest, boot_id="another-host"))
        assert mismatch.value.code == "boot_mismatch"
        adopted = EpochHandoffCoordinator.adopt(db, epoch=current, manifest=manifest)
        assert [e.sid for e in adopted.adopted] == ["s"]
        adopted.client.close()


# ── the socket ───────────────────────────────────────────────────────────────

def _raw_attach(server, frame):
    """Send one frame as a stranger would; every line the host answers before it hangs up."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock, detach._socket_address(server.socket_path) as path:
        sock.settimeout(10)
        sock.connect(path)
        sock.sendall(json.dumps(frame).encode() + b"\n")
        return [json.loads(line) for line in sock.makefile("rb")]


@pytest.mark.parametrize("frame, code", [
    ({"type": "attach", "secret": "wrong", "epoch": 9, "last_seq": 0}, "permission_denied"),
    ({"type": "attach", "epoch": 9, "last_seq": 0}, "permission_denied"),
    ({"type": "shutdown", "request_id": "r"}, "permission_denied"),
    ({"type": "status", "secret": SECRET}, "invalid_attach"),
    ({"type": "attach", "secret": SECRET, "epoch": "9", "last_seq": 0}, "invalid_attach"),
    ({"type": "attach", "secret": SECRET, "epoch": 9, "last_seq": -1}, "invalid_attach"),
    ({"type": "attach", "secret": SECRET, "epoch": 1, "last_seq": 0}, "stale_epoch"),
])
def test_a_refused_attach_gets_one_answer_and_disturbs_nobody(host, frame, code):
    server = host()
    client = Client(server, epoch=2)
    (answer,) = _raw_attach(server, frame)
    assert (answer["type"], answer["ok"], answer["code"]) == ("attach.error", False, code)
    assert SECRET not in json.dumps(answer) and server.boot_id not in json.dumps(answer)
    assert client.status()["type"] == "status.ack" and not client.closed.is_set()


def test_the_newest_attach_wins(host):
    server = host()
    one = Client(server, epoch=1)
    again = Client(server, epoch=1)  # the same gateway reconnecting
    assert one.closed.wait(10) and again.status()["open_work"] is False
    successor = Client(server, epoch=2)
    assert again.closed.wait(10)
    with pytest.raises(AdoptionRefused) as refused:
        Client(server, epoch=1)
    assert refused.value.code == "stale_epoch" and not successor.closed.is_set()


def test_a_turn_that_ends_with_nobody_attached_is_replayed_once(host):
    server = host()
    one = Client(server)
    one.submit_turn({"sid": "s", "request_id": "t", "text": "echoed words", "harness": {"interval_s": 0.05}})
    one.saw("turn.started")
    one.detach()
    wait_until(lambda: not server._turns, what="the turn to end")
    two = Client(server, epoch=2, last_seq=one.last_seq)
    assert (two.ack["pending_turns"], two.ack["open_work"], two.ack["replay_gap"]) == ([], False, False)
    two.saw("turn.end", "s")
    assert [f["seq"] for f in one.frames + two.frames] == list(range(1, two.ack["last_seq"] + 1))
    assert len(two.frames) == two.ack["replayed_count"] and _text(one.frames + two.frames, "s") == "echoed words "


def _flood(server, count):
    for _ in range(count):
        server.emit({"type": "rpc", "sid": "noise", "message": {"method": "event", "params": {"type": "message.delta"}}})


def test_a_flood_of_deltas_cannot_push_out_a_turns_ending(host):
    server = host()
    one = Client(server)
    one.submit_turn({"sid": "s", "request_id": "t", "text": "done"})
    one.saw("turn.end")
    _flood(server, detach._RING_FRAMES + 500)
    late = Client(server, epoch=2)
    assert late.ack["replay_gap"] is True  # deltas are gone, and the host says so
    wait_until(lambda: late.last_seq == late.ack["last_seq"], what="the replay")
    assert [f["request_id"] for f in late.frames if f["type"] == "turn.end"] == ["t"]
    seqs = [f["seq"] for f in late.frames]
    assert seqs == sorted(set(seqs)) and len(seqs) == late.ack["replayed_count"]


def test_a_gateway_that_stops_reading_does_not_stall_the_host(host, monkeypatch):
    monkeypatch.setattr(detach, "_SEND_TIMEOUT_SECS", 0.2)
    server = host()
    stuck = DetachableHostClient(server.socket_path, adoption_secret=SECRET, epoch=1)
    stuck.attach(start=False)  # never reads
    _flood(server, 4000)
    client = Client(server)
    assert client.ack["replayed_count"] == 4000 and client.status()["type"] == "status.ack"
    stuck.close()


def test_controls_reach_the_turn_they_are_for(host):
    client = Client(host())
    for sid in ("answered", "stopped"):
        client.submit_turn({"sid": sid, "request_id": f"t-{sid}", "harness": PARKED})
    asked = client.question("answered")
    client.question("stopped")
    status = client.status()
    assert status["turn_sids"] == {"t-answered": "answered", "t-stopped": "stopped"}
    assert (status["open_work"], status["active_sids"]) == (True, ["answered", "stopped"])
    assert len(status["open_requests"]) == 2

    client.submit_turn({"sid": "answered", "request_id": "second"})
    assert client.saw("turn.error")[0]["request_id"] == "second"  # busy, not queued and not lost
    assert client.respond("answered", _answer(asked))["response"]["result"]["status"] == "ok"
    assert client.respond("answered", _answer(asked))["response"]["result"]["status"] == "expired"
    assert client.interrupt("stopped")["applied"] is True
    ends = {sid: client.saw("turn.end", sid)[0] for sid in ("answered", "stopped")}
    assert (ends["answered"]["answer"], ends["answered"]["interrupted"], ends["stopped"]["interrupted"]) == (
        "yes", False, True)
    assert client.control("answered", route_name="session.save")["type"] == "control.ack"
    assert client.request({"type": "nonsense"})["type"] == "error"
    with pytest.raises(RuntimeError):
        client.detach(adoption_window_s=float("inf"))  # would never exit
    status = client.status()
    assert not (status["open_work"] or status["pending_turns"] or status["pending_controls"] or status["open_requests"])


def test_work_that_outlives_its_turn_is_open_work(host):
    client = Client(host())
    client.submit_turn({"sid": "s", "harness": {"deltas": 0, "background_s": 600}})
    client.saw("turn.end")
    status = client.status()
    assert (status["open_work"], status["pending_turns"], status["active_sids"]) == (True, [], ["s"])


def test_shutdown_delivers_what_the_drain_produces(host):
    server = host()
    client = Client(server)
    client.submit_turn({"sid": "s", "harness": PARKED})
    client.question("s")
    client.send({"type": "shutdown", "request_id": "bye"})
    assert server.serve_forever() == 0
    assert client.closed.wait(10)
    assert client.saw("turn.end", "s")[0]["interrupted"] is True
    with pytest.raises(OSError):
        DetachableHostClient(server.socket_path, adoption_secret=SECRET, epoch=2, connect_timeout_s=0).attach()


def test_the_socket_is_private_and_never_taken_from_another_host(tmp_path, host):
    server = host()
    assert stat.S_IMODE(server.socket_path.stat().st_mode) == 0o600
    with pytest.raises(OSError, match="another compute host"):
        host()
    assert Client(server).status()["type"] == "status.ack"

    (tmp_path / "notes.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(FileExistsError):
        host("notes.txt")
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8-sig") == "keep me"

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as crashed, detach._socket_address(tmp_path / "old") as path:
        crashed.bind(path)
    assert Client(host("old")).ack["ok"]  # nobody listens there any more


# ── secrets, switch, advisory ────────────────────────────────────────────────

def test_the_secret_comes_from_a_private_file_or_a_consumed_variable(tmp_path, monkeypatch):
    path = tmp_path / "secret"
    secret = detach.create_adoption_secret(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and detach.read_adoption_secret(path) == secret
    with pytest.raises(FileExistsError):
        detach.create_adoption_secret(path)
    path.chmod(0o640)
    with pytest.raises(PermissionError):
        detach.read_adoption_secret(path)
    monkeypatch.setenv("HERMES_COMPUTE_ADOPTION_SECRET", "from-env")
    assert detach.read_adoption_secret() == "from-env"
    assert "HERMES_COMPUTE_ADOPTION_SECRET" not in os.environ  # no tool subprocess inherits it
    with pytest.raises(ValueError):
        detach.read_adoption_secret()


@pytest.mark.parametrize("value, enabled", [(None, False), ("", False), ("0", False), ("true", False), ("1", True)])
def test_reattach_is_off_unless_switched_on(monkeypatch, value, enabled):
    monkeypatch.delenv("HERMES_COMPUTE_HOST_REATTACH", raising=False)
    if value is not None:
        monkeypatch.setenv("HERMES_COMPUTE_HOST_REATTACH", value)
    assert detach.reattach_enabled() is enabled


def test_only_idle_clients_are_told_to_reconnect_and_not_all_at_once():
    assert detach.jittered_handoff_advisory(active_turns=1) is None
    rng = random.Random(7)
    advisories = [detach.jittered_handoff_advisory(active_turns=0, min_ms=100, max_ms=900, rng=rng) for _ in range(50)]
    assert {(a["method"], a["params"]["type"]) for a in advisories} == {("event", "runtime.handoff")}
    delays = {a["params"]["payload"]["reconnect_delay_ms"] for a in advisories}
    assert len(delays) > 25 and min(delays) >= 100 and max(delays) <= 900
    with pytest.raises(ValueError):
        detach.jittered_handoff_advisory(active_turns=0, min_ms=10, max_ms=1)
