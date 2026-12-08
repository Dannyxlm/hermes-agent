"""L3-05: process.list resolves the session without waiting for the agent build."""
import threading
from types import SimpleNamespace

from tui_gateway import server


def test_process_list_does_not_wait_for_agent_build(monkeypatch):
    from terminal_backends import process_registry as proc_mod

    never_ready = threading.Event()
    wait_called = threading.Event()
    orig_wait = server._wait_agent

    def _spy_wait(session, rid):
        wait_called.set()
        return orig_wait(session, rid)

    fake_proc = SimpleNamespace(session_key="stored-key-1", output_buffer="running ok")
    other_proc = SimpleNamespace(session_key="other-key", output_buffer="foreign")

    class FakeRegistry:
        def list_sessions(self):
            return [
                {"session_id": "p-own", "command": "echo hi", "status": "running", "uptime_seconds": 1.0},
                {"session_id": "p-other", "command": "echo no", "status": "running", "uptime_seconds": 1.0},
            ]

        def get(self, pid):
            return {"p-own": fake_proc, "p-other": other_proc}.get(pid)

    session = {
        "session_key": "stored-key-1",
        "agent": None,
        "agent_ready": never_ready,
        "_agent_build_started": True,
        "agent_error": None,
    }
    monkeypatch.setattr(server, "_sessions", {"rt-1": session})
    monkeypatch.setattr(server, "_wait_agent", _spy_wait)
    monkeypatch.setattr(proc_mod, "process_registry", FakeRegistry())

    result_box = []
    done = threading.Event()

    def _run():
        try:
            result_box.append(server.handle_request({"id": "pl-1", "method": "process.list", "params": {"session_id": "rt-1"}}))
        finally:
            done.set()

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    finished = done.wait(timeout=1.5)
    # Unblock if the old code parked in _wait_agent so the thread exits cleanly.
    session["agent_error"] = "cancelled"
    never_ready.set()
    worker.join(timeout=1.0)

    assert finished, "process.list blocked waiting for agent_ready"
    assert not wait_called.is_set(), "process.list must not call _wait_agent"
    reply = result_box[0]
    assert "result" in reply, reply
    procs = reply["result"]["processes"]
    assert [p["session_id"] for p in procs] == ["p-own"]
    assert procs[0]["output_tail"] == "running ok"


def test_process_list_still_rejects_unknown_session_with_4001(monkeypatch):
    monkeypatch.setattr(server, "_sessions", {})
    reply = server.handle_request({"id": "pl-2", "method": "process.list", "params": {"session_id": "missing"}})
    assert reply["error"]["code"] == 4001
