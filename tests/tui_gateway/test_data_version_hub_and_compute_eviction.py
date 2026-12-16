"""Background observation, delivery and idle agent lifetime contracts."""

from __future__ import annotations

import contextlib
import io
import queue
import sqlite3
import struct
import threading
from types import SimpleNamespace

import pytest

from gateway import thread_wake
from hermes_cli import sqlite_safe_read as safe
from tests.waiting import wait_until
from tui_gateway import server
from tui_gateway.compute_host import ComputeHost


def test_hub_never_pins_wal_and_recovery_changes_generation(tmp_path):
    path = tmp_path / "state.db"
    with contextlib.closing(safe.DataVersionHub()) as hub, contextlib.closing(
            sqlite3.connect(path, isolation_level=None, timeout=0)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE tracks(id INTEGER PRIMARY KEY)")
        try:
            assert hub.poll("sessions", {path}) == {path}
            before = hub.token(path)
            for _ in range(3):
                writer.execute("INSERT INTO tracks DEFAULT VALUES")
                after = hub.token(path)
                assert after[:2] == before[:2] and after[2] != before[2]
                assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
                before = after
            safe.release_evictable(path)
            assert hub.token(path) is None
            safe.close_data_version_probes(path, clear_holdoff=True)
            assert hub.token(path)[1] > before[1]
        finally:
            safe.close_data_version_probes(path, clear_holdoff=True)


def test_overflow_rescans_every_parent_and_consumer(tmp_path, monkeypatch):
    one, two = tmp_path / "one.db", tmp_path / "sub" / "two.db"
    hub = safe.DataVersionHub()
    # Exercise the native wire format without requiring a host kernel queue to overflow.
    monkeypatch.setattr(hub, "_watch", lambda: hub._parents.update({3: one.parent, 4: two.parent}))
    paths = {one, two}
    hub.poll("sessions", paths)
    hub.poll("rooms", paths)
    hub.poll("sessions", paths)
    assert not hub.poll("sessions", paths)
    event = struct.pack("=iIII", 3, 2, 0, 12) + b"one.db-wal\0\0"
    hub._events(event * 3)
    assert hub.poll("sessions", paths) == {one}
    assert hub.poll("rooms", paths) == {one}
    hub._events(struct.pack("=iIII", -1, 0x4000, 0, 0))
    assert hub.poll("sessions", paths) == paths
    assert hub.poll("rooms", paths) == paths
    assert not hub.poll("rooms", paths)


@pytest.mark.platforms("linux")
def test_kernel_parent_watch_detects_atomic_replacement(tmp_path):
    db = tmp_path / "state.db"
    db.touch()
    with contextlib.closing(safe.DataVersionHub()) as hub:
        hub.poll("sessions", {db})
        assert not hub.poll("sessions", {db})
        new = tmp_path / "new"
        new.touch()
        new.replace(db)
        wait_until(lambda: db in hub.poll("sessions", {db}), timeout=3, what="inotify replacement")


def test_safety_rescan_at_fifteen_seconds(tmp_path, monkeypatch):
    hub = safe.DataVersionHub()
    paths = {tmp_path / "state.db"}
    clock = [1.0]
    monkeypatch.setattr(safe, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(hub, "_watch", lambda: hub._parents.update({1: tmp_path}))
    assert hub.poll("sessions", paths) == paths
    clock[0] += 14.9
    assert not hub.poll("sessions", paths)
    clock[0] += 0.1
    assert hub.poll("sessions", paths) == paths


def test_sweep_discovered_busy_lead_rechecks_before_periodic_sweep(tmp_path, monkeypatch):
    clock = [100.0]
    stop = threading.Event()
    sweeper = thread_wake.Sweeper(lambda: [tmp_path])
    monkeypatch.setattr(thread_wake, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    monkeypatch.setattr(thread_wake, "_targets", {})
    monkeypatch.setattr(thread_wake, "_full_hint", False)
    monkeypatch.setattr(thread_wake.ts, "profile_of", lambda home: "default")
    monkeypatch.setattr(thread_wake.ts, "homes", lambda: {"default": tmp_path})
    changed = threading.Event()
    monkeypatch.setattr(thread_wake, "_changed", changed)
    monkeypatch.setattr(changed, "wait", lambda delay: clock.__setitem__(0, clock[0] + delay))
    monkeypatch.setattr(sweeper, "_discover_cached", lambda *a, **kw: {"default": {"lead"}})
    fired = []

    def deliver(home, profile, lead, *, trace, **kwargs):
        fired.append((lead, clock[0], trace["trigger"]))
        if clock[0] < 101:
            trace["busy"] = True
            return False
        stop.set()
        return True

    monkeypatch.setattr(thread_wake, "deliver", deliver)
    assert sweeper.sweep() == 0
    sweeper.run(stop)
    assert fired == [("lead", 100, "sweep"), ("lead", 101, "recheck")]
    assert not sweeper._rechecks


@pytest.fixture
def idle(monkeypatch):
    host = ComputeHost(stdout=io.StringIO(), heartbeat_secs=0)
    closed = []
    agent = SimpleNamespace(session_id="conversation", close=lambda: closed.append(True))
    session = dict(session_key="conversation", agent=agent, history_lock=threading.Lock(),
                   history=[{"role": "user", "content": "first"}], history_version=7,
                   last_active=10, running=False, _compute_host_boot_id=host._boot_id)
    monkeypatch.setattr(server, "_SESSION_TTL_S", 60)
    monkeypatch.setattr(server, "_sessions", {"tab": session})
    try:
        yield host, session, closed
    finally:
        host.close()


@pytest.mark.parametrize("work", ["approval", "subagent", "timer", "mcp", "notice"])
def test_each_owner_work_source_independently_pins_agent(idle, work, monkeypatch):
    from terminal_backends.process_registry import process_registry
    from tools.mcp.models import get_runtime_store
    host, session, closed = idle
    agent = session["agent"]
    with monkeypatch.context() as patch:
        def notice():
            notices = queue.Queue()
            notices.put({"owner_task_id": "conversation", "session_key": "conversation"})
            patch.setattr(process_registry, "completion_queue", notices)
            patch.setitem(session, "_turn_cancel_requested", True)

        arm = {
            "approval": lambda: patch.setattr("approval.gate.get_pending_gateway_approval",
                                              lambda key: key == "conversation"),
            "subagent": lambda: patch.setattr(agent, "_active_children", {object()}, raising=False),
            "timer": lambda: patch.setattr(agent, "_prompt_cache_warmer",
                                           SimpleNamespace(status={"state": "scheduled"}), raising=False),
            "mcp": lambda: patch.setitem(get_runtime_store().servers, "test", SimpleNamespace(session=object())),
            "notice": notice,
        }
        arm[work]()
        assert host.evict_idle_agents(now=90) == 0
        assert session["agent"] is agent and not closed
    assert host.evict_idle_agents(now=90) == 1
    assert session["agent"] is None and closed == [True]
    assert agent._end_session_on_close is False


def test_approval_arriving_at_final_eviction_check_pins_agent(idle, monkeypatch):
    host, session, closed = idle
    pending = set()
    monkeypatch.setattr("approval.gate.get_pending_gateway_approval", pending.__contains__)
    lock = session["history_lock"]

    @contextlib.contextmanager
    def after_arrival():
        pending.add(session["session_key"])
        with lock:
            yield

    with monkeypatch.context() as patch:
        patch.setitem(session, "history_lock", after_arrival())
        assert host.evict_idle_agents(now=90) == 0
    assert pending and not closed
    pending.clear()
    assert host.evict_idle_agents(now=90) == 1


def test_unwatched_process_from_before_compression_pins_agent(idle, monkeypatch):
    from terminal_backends.process_registry import ProcessSession, process_registry

    host, session, closed = idle
    session["agent"]._process_owner_task_ids = {"old"}
    proc = ProcessSession(id="silent", command="job", owner_task_id="old", session_key="old",
                          started_at=1, notify_on_complete=False)
    monkeypatch.setitem(process_registry._running, proc.id, proc)
    assert host.evict_idle_agents(now=90) == 0
    assert not closed
    proc.exited = True
    assert host.evict_idle_agents(now=90) == 1


def test_parked_notice_protects_agent_until_turn_claim(idle, monkeypatch):
    from terminal_backends.process_registry import process_registry
    from tui_gateway import notification_park

    host, session, closed = idle
    monkeypatch.setattr(notification_park, "_parked", [])
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    monkeypatch.setattr(host, "_construct_agent", lambda *a: pytest.fail("evicted during delivery"))
    event = dict(type="completion", session_id="job", session_key="conversation", owner_task_id="conversation")
    assert notification_park.park(event)
    attempts = []
    claim = server._notif_claim_turn

    def before_claim(owner):
        attempts.append((notification_park.parked(), host.evict_idle_agents(now=90)))
        return claim(owner)

    monkeypatch.setattr(server, "_notif_claim_turn", before_claim)
    monkeypatch.setattr(server, "_background_notifications_off", lambda owner: False)
    monkeypatch.setattr(server, "_emit", lambda *a: None)
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *a, **kw: True)
    monkeypatch.setattr("agent.completion_notices.rendering.format_process_notification", lambda e: "done")
    owners = {threading.Event(): ("tab", session)}
    assert not server._notif_route_snapshot(owners, [], process_registry)
    assert attempts == [([], 0)] and not closed
    assert session["running"]
    server._notif_release_turn(session)
    assert host.evict_idle_agents(now=90) == 1


def test_config_failure_refunds_only_undispatched_notices(idle, monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from terminal_backends.process_registry import process_registry
    from tui_gateway import notification_park

    _, session, _ = idle
    monkeypatch.setattr(notification_park, "_parked", [])
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    monkeypatch.setattr(server, "_emit", lambda *a: None)
    monkeypatch.setattr("agent.completion_notices.rendering.format_process_notification", lambda e: "done")
    events = [dict(type="completion", session_id=str(i), session_key="conversation") for i in range(4)]
    checks = iter([True, False])

    def policy(owner):
        try:
            return next(checks)
        except StopIteration:
            raise ConfigBackendUnavailable("offline") from None

    monkeypatch.setattr(server, "_background_notifications_off", policy)
    owners = {threading.Event(): ("tab", session)}
    assert server._notif_route_snapshot(owners, events, process_registry)
    assert list(process_registry.completion_queue.queue) == events[1:]
    assert not session["running"]


def test_config_failure_before_worker_start_releases_turn_and_refunds_batch(idle, monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from terminal_backends.process_registry import process_registry

    _, session, _ = idle
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda owner: True)
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *args: None)
    events = [dict(type="completion", session_id=str(i), session_key="conversation") for i in range(2)]
    deferred = []

    def unavailable():
        assert session["running"] and session["inflight_turn"]
        raise ConfigBackendUnavailable("offline")

    monkeypatch.setattr("agent.notification_presentation.notification_config_snapshot", unavailable)
    server._notif_dispatch_completions("tab", session, [(e, "done") for e in events], process_registry, deferred)
    assert deferred == events
    assert not session["running"] and not session.get("inflight_turn")
    assert "_notif_turn_claim" not in session


def test_idle_eviction_keeps_history_and_restores_once(idle, monkeypatch):
    host, session, closed = idle
    history = session["history"]
    assert host.evict_idle_agents(now=65) == 0
    assert host.evict_idle_agents(now=71) == 1
    assert host.evict_idle_agents(now=72) == 0
    builds = []
    monkeypatch.setattr(host, "_construct_agent", lambda *args: (builds.append(object()) or builds[-1], None))
    monkeypatch.setattr(server, "_wire_session_agent", lambda *args: None)
    for _ in range(2):
        assert host._ensure_server_session(server, {"sid": "tab"}) is session
    assert builds == [session["agent"]] and closed == [True]
    assert session["history"] is history and session["history_version"] == 7


def test_shared_poller_defers_busy_owner_without_blocking_sibling(monkeypatch):
    from terminal_backends.process_registry import process_registry
    from tui_gateway import notification_park
    from agent.subagents import background

    owners = {sid: dict(session_key=sid, history_lock=threading.Lock(), running=sid == "busy")
              for sid in ("busy", "ready")}
    monkeypatch.setattr(server, "_sessions", owners)
    monkeypatch.setattr(server, "_notif_tick", lambda *args: None)
    monkeypatch.setattr(server, "_notif_resolve_event_key", lambda key, session: key)
    monkeypatch.setattr(server, "_emit", lambda *args: None)
    monkeypatch.setattr(notification_park, "_parked", [])
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    monkeypatch.setattr("agent.completion_notices.rendering.format_process_notification", lambda e: e["session_key"])
    claims, submitted, refunds = [], [], []
    monkeypatch.setattr(background, "claim_event_delivery", lambda e, where: claims.append(e["session_key"]) or "token")
    monkeypatch.setattr(background, "defer_completion_delivery", lambda key, token: refunds.append((key, token)))
    monkeypatch.setattr(background, "complete_event_delivery", lambda *args: None)

    def submit(rid, sid, session, text, **kwargs):
        submitted.append((sid, text))
        return len(submitted) > 1

    monkeypatch.setattr(server, "_run_prompt_submit", submit)
    stops = [server._start_notification_poller(sid, session) for sid, session in owners.items()]
    workers = {worker for stop, worker in server._notification_pollers if stop in stops}
    try:
        assert len(workers) == 1
        for key in owners:
            process_registry.completion_queue.put(dict(type="async_delegation", delegation_id=key,
                                                       session_key=key, origin_ui_session_id=key, results=[]))
        wait_until(lambda: len(submitted) >= 2, timeout=5, what="sibling retry")
        assert submitted == [("ready", "ready")] * 2
        assert claims == ["ready", "ready"] and refunds == [("ready", "token")]
        owners["busy"]["running"] = False
        wait_until(lambda: len(submitted) == 3, timeout=5, what="busy owner release")
        assert submitted[-1] == ("busy", "busy") and claims[-1] == "busy"
    finally:
        for stop in stops:
            stop.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()


def test_metrics_share_one_bus_and_route_by_runtime():
    from agent.relay_runtime import RUNTIME_INSTANCE_KEY
    from hermes_cli.observability import relay_shared_metrics as metrics

    listeners, seen = {}, []

    def register(name, callback):
        assert not listeners
        listeners[name] = callback

    bus = SimpleNamespace(register=register, deregister=listeners.pop)
    a, b = lambda evt: seen.append("a"), lambda evt: seen.append("b")
    metrics._subscribe(bus, "one", a)
    metrics._subscribe(bus, "two", b)
    try:
        dispatch, = listeners.values()
        dispatch(SimpleNamespace(metadata={RUNTIME_INSTANCE_KEY: "one"}))
        metrics._unsubscribe(bus, "one", a)
        dispatch(SimpleNamespace(metadata={RUNTIME_INSTANCE_KEY: "one"}))
        dispatch(SimpleNamespace(metadata={RUNTIME_INSTANCE_KEY: "two"}))
        assert seen == ["a", "b"]
    finally:
        metrics._unsubscribe(bus, "one", a)
        metrics._unsubscribe(bus, "two", b)
    assert not listeners


def test_engagement_burst_is_one_ordered_rollup(tmp_path, monkeypatch):
    from hermes_cli.observability import shared_metrics_engagement as engagement
    from hermes_cli.observability.shared_metrics import SharedMetricsStore
    from hermes_cli.observability.shared_metrics_subscriber import SharedMetricsSubscriber

    store = SharedMetricsStore(tmp_path / "telemetry/shared_metrics/metrics.sqlite3", tmp_path / "outbox")
    subscriber = SharedMetricsSubscriber(store, "1.2.3")
    writes = []
    monkeypatch.setattr(engagement, "_root_home", lambda home: home)
    monkeypatch.setattr(engagement, "interaction_surface", lambda _: "cli")
    monkeypatch.setattr(engagement, "turn_route", lambda _: ("provider", "model"))
    monkeypatch.setattr(engagement, "_now_ms", iter((1000, 2000, 3000)).__next__)
    monkeypatch.setattr(store, "update_rollup_state", lambda key, apply: writes.append(apply(None)[0]))
    try:
        for _ in range(3):
            subscriber._record_engagement(None, [])
        assert not writes
        subscriber.flush()
        state, = writes
        assert state["surfaces"]["cli"] == [2000, 3000]
        assert state["models"]["provider model"] == 3
    finally:
        subscriber.deactivate()
        store.close()


def test_quiet_leads_skip_broad_hints_but_reconcile_each_minute(tmp_path, monkeypatch):
    monkeypatch.setattr(thread_wake.ts, "homes", lambda: {"default": tmp_path})
    sweeper = thread_wake.Sweeper(lambda: [tmp_path])
    store = {"default": {"a", "b"}}
    sweeper._discover_cache[tmp_path] = (1, 0, store)
    monkeypatch.setattr(sweeper, "_discover_cached", lambda *a, **kw: {"default": set(store["default"])})
    with contextlib.closing(thread_wake._PersistentWakeReaders()) as readers:
        def visit(now):
            return sweeper._dirty_leads({tmp_path: "default"}, readers, now)["default"]

        assert visit(0) == {"a", "b"}
        assert not visit(1)
        sweeper._rechecks[tmp_path, "b"] = (1, 100, None)
        assert visit(2) == {"b"}
        assert visit(60) == {"a", "b"}


def test_grant_watcher_ignores_session_churn_and_wakes_on_wal(tmp_path, monkeypatch):
    watchfiles = pytest.importorskip('watchfiles')
    from plugins.cloudseed_mobile.deliverables_warmer import DeliverablesWarmer

    seen = []
    index = SimpleNamespace(home=tmp_path, snapshot=lambda: {"warm_pending": False})
    warmer = DeliverablesWarmer(lambda: [index], initial_delay=0)

    def watch(*homes, watch_filter, stop_event, **kwargs):
        assert homes == (tmp_path,)
        assert not watch_filter(2, str(tmp_path / "state.db-wal"))
        assert watch_filter(2, str(tmp_path / "projects.db-wal"))
        seen.append(homes)
        if len(seen) == 2:
            stop_event.set()
        yield set()

    monkeypatch.setattr(watchfiles, "watch", watch)
    warmer._run()
    assert len(seen) == 2


def test_persisted_heartbeat_pins_idle_agent_until_paused(idle):
    from hermes_cli.heartbeat import HeartbeatState, save_heartbeat

    host, session, closed = idle
    timer = HeartbeatState("check", interval_seconds=600)
    save_heartbeat(session["session_key"], timer)
    try:
        assert host.evict_idle_agents(now=90) == 0
        assert not closed
    finally:
        timer.status = "paused"
        save_heartbeat(session["session_key"], timer)
    assert host.evict_idle_agents(now=90) == 1


def test_same_key_in_two_profiles_routes_only_to_matching_home(tmp_path, monkeypatch):
    from hermes_constants import get_hermes_home
    from tui_gateway import notification_park

    owners = {}
    for sid in ("first", "second"):
        home = tmp_path / sid
        home.mkdir()
        owners[threading.Event()] = (sid, dict(session_key="same", profile_home=str(home)))
    monkeypatch.setattr(server, "_sessions", dict(owners.values()))
    monkeypatch.setattr(server, "_notif_resolve_event_key", lambda key, session: key)
    monkeypatch.setattr(notification_park, "_parked", [])
    delivered = []

    def handle(sid, session, events, *args, **kwargs):
        delivered.append((sid, get_hermes_home().resolve(), events))

    monkeypatch.setattr(server, "_notif_handle_ready", handle)
    event = dict(type="completion", session_key="same", _process_result_home=str(tmp_path / "second"))
    registry = SimpleNamespace(completion_queue=queue.Queue())
    assert not server._notif_route_snapshot(owners, [event], registry)
    assert delivered == [("second", (tmp_path / "second").resolve(), [event])]
    assert not notification_park.parked()


def test_notification_worker_survives_transient_poll_exception_without_clearing_owners(monkeypatch):
    stop = threading.Event()
    owners = {stop: ("tab", {"session_key": "k1"})}
    calls = []

    def flaky_poll(regs):
        calls.append(len(regs))
        if len(calls) == 1:
            raise RuntimeError("transient poll boom")
        stop.set()

    monkeypatch.setattr(server, "_poll_notifications", flaky_poll)
    monkeypatch.setattr(server, "_NOTIF_REFUSAL_BACKOFF_S", 0.0)
    monkeypatch.setattr(server, "_notif_log_failure", lambda *a: None)
    server._run_notification_worker(owners, None)
    assert calls == [1, 1]
    assert owners == {}


def test_poll_display_changes_catches_config_backend_unavailable(monkeypatch):
    from hermes_cli.config_backend import ConfigBackendUnavailable

    monkeypatch.setattr(server, "_lease_watcher_started", threading.Event())
    server._lease_watcher_started.set()
    called = []

    def boom():
        called.append("lease")
        raise ConfigBackendUnavailable("config offline")

    monkeypatch.setattr(server, "_poll_lease_files", boom)
    server._poll_display_changes()
    assert called == ["lease"]
