"""A gateway serving one or more profiles over their real stores, with a scripted model.

Real: the runner, the session authorities and their queues, the process registry, its watchers, receipts and
checkpoints, delivery, the lead's ``thread`` tool and thread updates, and the stop and boot phases. Replaced: the agent's
turn, which runs the next script of its chat with the same turn scopes bound, the socket between a tool and the gateway,
and the wait between a watcher's polls.
"""
import asyncio
import contextlib
import json
import os
import shlex
import threading
from pathlib import Path
from types import SimpleNamespace

from agent.client_lifecycle import ClientLifecycleMixin
from gateway import run, systemd_scope, thread_wake
from gateway.config import GatewayConfig
from gateway.owner_identity import host_owner_subject
from gateway.run import GatewayRunner, _profile_runtime_scope
from gateway.session_authorities import SessionAuthorities
from gateway.session_authority import initialize_session_authority
from gateway.session_context import clear_session_vars, get_session_env, set_session_vars
from gateway.session_contract import SessionActor, SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from gateway.session_finite import current_continuation
from gateway.session_local import create_local_session
from gateway.session_local_recovery import recover_local_sessions
from gateway.session_results import execution_result
from hermes_cli.gateway_client import GatewayRPCError
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from terminal_backends.process_registry import ProcessRegistry, process_registry
from tests.waiting import async_wait_until, wait_until
from tools import thread_tool
from tools.process_manage_tool import _handle_process
from tools.process_registry_delivery import restore_process_completions
from tools.terminal_tool import terminal_tool

_CAPABILITIES = frozenset({"session:create", "session:submit", "session:read", "session:control"})


class _Agent(ClientLifecycleMixin):
    """A chat's cached agent: closing it releases what its turns started, as production does."""

    def __init__(self, session_id):
        self.session_id = session_id
        self._process_owner_task_ids = {session_id}
        self.interrupted = threading.Event()

    def interrupt(self, *_reason):
        self.interrupted.set()

    def close(self):
        self._close_task_resources(self.session_id)


class Chat:
    """One local chat of one profile. ``scripts`` are its next turns; a turn without one just answers."""

    def __init__(self, gateway, profile, session_id):
        self.gateway, self.profile, self.id = gateway, profile, session_id
        self.scripts, self.turns = [], []
        self.agent = _Agent(session_id)

    @property
    def authority(self):
        return self.gateway.authorities[self.profile]

    @property
    def store(self):
        return self.authority.persistence

    @property
    def ref(self):
        return SessionRef(self.authority.profile_id, self.id)

    @property
    def route(self):
        return self.authority.sessions[self.id].route

    async def submit(self, text, *, request_id=None, finite=False, script=None):
        if script is not None:
            self.scripts.append(script)
        actor = SessionActor(host_owner_subject(), self.authority.profile_id, _CAPABILITIES, "fixture")
        return await self.authority.submit(actor, Submission(
            request_id or text, self.ref, {"text": text, **({"finite": True} if finite else {})}, "queue"))

    async def brief(self, name, script=None):
        """A message the lead's ``thread`` tool sent, run to its end."""
        receipt = await self.submit(name, request_id="thread-send-" + name, finite=True, script=script)
        await self.idle()
        return receipt.admission_id

    async def idle(self):
        live = self.authority.sessions[self.id]
        await async_wait_until(lambda: live.task is None or live.task.done(), what=f"{self.id} to go idle", timeout=20)

    def compress(self):
        """The agent compressed this chat: its route goes on under a new session id, which is returned."""
        sessions, tip = self.gateway.runner.session_store, self.id + "-2"
        with self.gateway.scope(self.profile):
            current = sessions.lookup_by_session_key(self.route).session_id
            assert self.store.coordination.try_acquire_compression_lock(session_id=current, holder="fixture")
            self.store.lineage.publish_compression_child(
                current, CompressionChild(session_id=tip, source="gui"),
                [NewMessage.from_live({"role": "user", "content": "so far"})], compression_lock_holder="fixture")
            self.store.coordination.release_compression_lock(session_id=current, holder="fixture")
            assert sessions.advance_compression_session(self.route, current, tip)
        return tip

    def rows(self):
        return self.store.admissions.list(session_id=self.id, pending_only=False)

    def follow_ups(self):
        return [row for row in self.rows() if row.principal_id.startswith("automation:")]

    def wait(self, process_id):
        return self.store.sessions.get_wait("process:" + process_id)


class WaitingGateway:
    def __init__(self, root, monkeypatch, *profiles):
        self.root = Path(root)
        monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", False)
        monkeypatch.setattr(run, "_hermes_home", self.root)
        for name, value in {"HERMES_HOME": self.root, "TERMINAL_CWD": self.root, "TERMINAL_ENV": "local"}.items():
            monkeypatch.setenv(name, str(value))
        monkeypatch.delenv("HERMES_BACKGROUND_NOTIFICATIONS", raising=False)
        self.homes = {"default": self.root, **{name: self.root / "profiles" / name for name in profiles}}
        for home in self.homes.values():
            home.mkdir(parents=True, exist_ok=True)
            (home / "config.yaml").write_text('database:\n  synchronous: "OFF"\n', encoding="utf-8")
        monkeypatch.setattr(thread_tool, "_with_owner", self._with_owner)
        self.chats, self.jobs, self.runner = {}, [], None
        self._gates = self.root / "gates"
        self._gates.mkdir()

    async def boot(self):
        """Start a gateway over whatever the last one left, as production does: authorities, then processes, then
        receipts, then the chats' queues."""
        ProcessRegistry.__init__(process_registry)
        self.loop = asyncio.get_running_loop()
        multiplexed = len(self.homes) > 1
        self.runner = GatewayRunner(GatewayConfig(multiplex_profiles=multiplexed, sessions_dir=self.root / "sessions"))
        self.runner._handle_message = self._turn
        self.runner._completion_notification_batch_window = 0
        self.runner.session_authorities = SessionAuthorities(self.root, multiplexed=multiplexed)
        self.authorities = {}
        for name, home in self.homes.items():
            with self.scope(name):
                authority = await initialize_session_authority(
                    self.runner, profile_id=str(home), instance_id="owner",
                    persistence=open_persistence(profile_scope(home=home)), register=name == "default")
            self.runner.session_authorities.add(home, authority, name=None if name == "default" else name)
            self.authorities[name] = authority
        self.runner._recover_process_checkpoints(process_registry)
        self.offer_receipts()
        for name, authority in self.authorities.items():
            with self.scope(name):
                recover_local_sessions(authority, schedule=True)
        for chat in self.chats.values():
            await chat.idle()
        return self

    @contextlib.contextmanager
    def scope(self, profile):
        with _profile_runtime_scope(self.homes[profile], hydrate_secrets=False):
            yield

    def chat(self, name, profile="default", *, thread=False):
        """A new local chat; ``thread`` makes it one another chat's ``thread`` tool started, or that of the given lead."""
        authority = self.authorities[profile]
        actor = SessionActor(host_owner_subject(), authority.profile_id, _CAPABILITIES, "fixture")
        with self.scope(profile):
            ref = create_local_session(authority, actor, {
                "request_id": name, "source": "gui", "model": "fixture", "toolsets": []})
        if thread:
            launch = "thread:" + ref.session_id
            lead = thread if isinstance(thread, Chat) else SimpleNamespace(profile="default", id="lead")
            authority.persistence.sessions.record_launch(
                launch, kind="lane", launcher_profile=lead.profile, launcher_session_id=lead.id, child_profile=profile,
                title=name)
            authority.persistence.sessions.bind_launch(launch, child_session_id=ref.session_id)
        self.chats[ref.session_id] = chat = Chat(self, profile, ref.session_id)
        return chat

    async def _turn(self, event):
        key = event.metadata.get("gateway_session_key") if event.metadata else None
        chat = next(c for c in self.chats.values()
                    if key == c.route or event.source is c.authority.sessions[c.id].source)
        entry = self.runner.session_store.lookup_by_session_key(chat.route)
        chat.turns.append(SimpleNamespace(text=event.text, continuation=current_continuation()))
        chat.agent.interrupted.clear()
        self.runner._running_agents[chat.route] = chat.agent
        self.runner._agent_cache[chat.route] = (chat.agent, "fixture")
        try:
            reply = await self._run(chat, entry.session_id, event, chat.scripts.pop(0)) if chat.scripts else "ok"
        finally:
            self.runner._running_agents.pop(chat.route, None)
        stopped = chat.agent.interrupted.is_set()
        execution_result.get()["result"] = {
            "final_response": "" if stopped else reply, "messages": [], "completed": not stopped, "interrupted": stopped}
        return reply

    @staticmethod
    async def _run(chat, session_id, event, script):
        tokens = set_session_vars(platform="local", chat_id=chat.id, chat_type="dm", user_id="owner",
                                  session_key=chat.route, session_id=session_id, turn_event=event)
        try:
            return await asyncio.to_thread(script) or "ok"
        finally:
            clear_session_vars(tokens)

    # ── the lead ────────────────────────────────────────────────────────────

    async def tool(self, lead, **args):
        """The lead calls its ``thread`` tool."""
        def call():
            with self.scope(lead.profile):
                return json.loads(thread_tool.thread_tool(args, parent_agent=SimpleNamespace(session_id=lead.id)))
        return await asyncio.to_thread(call)

    async def status(self, lead):
        """What ``thread list`` says of the lead's only thread."""
        [thread] = (await self.tool(lead, action="list"))["threads"]
        return thread["status"]

    async def update(self, lead):
        """One look of the sweeper at this lead: the text of the update its turn got, or None when there was none."""
        def look():
            return thread_wake.deliver(self.homes[lead.profile].resolve(), lead.profile, lead.id)
        if not await asyncio.to_thread(look):
            return None
        await lead.idle()
        await asyncio.to_thread(look)  # the next look acknowledges it
        return lead.turns[-1].text

    async def frame(self, chat, method, **params):
        """A window with that chat open sends one request, as a person's click does."""
        async def send(client):
            await client.rpc("session.resume", session_id=chat.id)
            return await client.rpc(method, session_id=chat.id, **params)
        return await self._with_owner(self.homes[chat.profile], host_owner_subject(), send)

    async def _with_owner(self, home, subject, fn):
        """``thread_tool._with_owner`` without the socket: the same frames, dispatched on the gateway's own loop."""
        profile = next(name for name, path in self.homes.items() if path.resolve() == Path(home).resolve())
        authority = self.authorities[profile]
        connection = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {  # a native local grant
            "provider": "local", "user_id": subject, "profile_id": authority.profile_id,
            "instance_id": authority.instance_id, "capabilities": _CAPABILITIES})

        async def dispatch(method, params):
            with self.scope(profile):
                return await connection.dispatch({"id": 1, "method": method, "params": params})

        async def rpc(method, **params):
            reply = await self._on_loop(dispatch(method, params))
            if "error" in reply:
                raise GatewayRPCError(reply["error"]["message"], code=reply["error"]["code"], data=reply["error"].get("data"))
            return reply["result"]

        try:
            return await fn(SimpleNamespace(rpc=rpc))
        finally:
            await self._on_loop(connection.close())

    async def _on_loop(self, coro):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))

    # ── processes ───────────────────────────────────────────────────────────

    def job(self, name="job", code=0):
        """A command that runs until ``release`` and then prints ``<name> built``."""
        gate = self._gates / name
        os.mkfifo(gate)
        return f"read _ < {shlex.quote(str(gate))}; echo {name} built; exit {code}"

    def starts(self, *names, **args):
        """A turn script: start those jobs in the background and end the turn. The replies land in ``jobs``."""
        def script():
            args.setdefault("notify_on_complete", True)
            for name in names or ("job",):
                self.jobs.append(json.loads(terminal_tool(
                    self.job(name), background=True, task_id=get_session_env("HERMES_SESSION_CHAT_ID"), **args)))
            return "started, I will report when it is done"
        return script

    def works_until_stopped(self, chat, *first):
        """A turn script: do ``first``, then work on until somebody interrupts the turn."""
        def script():
            for step in first:
                step()
            assert chat.agent.interrupted.wait(20), "nobody stopped the turn"
        return script

    @staticmethod
    def reads(job, reply):
        """A turn script: read the output of a job (``jobs[...]``, looked up when the turn runs) and answer."""
        def script():
            read = WaitingGateway.manage("wait", job()["session_id"], timeout=20)
            assert read["status"] == "exited" and "built" in read["output"], read
            return reply
        return script

    @staticmethod
    def manage(action, process_id, **args):
        """The running turn's own ``process_manage`` call."""
        return json.loads(_handle_process({"action": action, "session_id": process_id, **args},
                                          task_id=get_session_env("HERMES_SESSION_CHAT_ID")))

    @property
    def process_ids(self):
        return [job["session_id"] for job in self.jobs]

    @property
    def process_id(self):
        return self.process_ids[-1]

    def finish(self, name="job"):
        """Let that job end, and wait until the registry has filed its result."""
        process = next(p for p in process_registry._running.values() if f"echo {name} built" in p.command)
        self._open(name)
        wait_until(process._completion_event.is_set, what=f"{name} ended")

    def end_adopted(self, name="job"):
        """Let a job end that an earlier gateway started, or that one which just crashed left behind."""
        [process] = [p for p in process_registry._running.values() if f"echo {name} built" in p.command]
        self._open(name)
        wait_until(lambda: not process_registry._is_host_pid_alive(process.pid), what=f"{name} ended")

    def _open(self, name):
        with open(self._gates / name, "w", encoding="utf-8") as gate:
            gate.write("go\n")

    def offer_receipts(self):
        """Queue every saved result nobody has taken yet: at boot, and again on each 30 s sweep."""
        restore_process_completions(process_registry.completion_queue, process_registry.awaited_completion_queue)
        self.runner._restore_secondary_completion_ledgers(self.homes.items())

    async def deliver(self, settle=True):
        """What the gateway's watchers and its idle loop do once a process has ended, and the turns that start. The
        watcher of a job that still runs would never return, so it is left for later."""
        from gateway.process_completion_delivery import drain_awaited_completions
        runs = {p.id for p in process_registry._running.values() if not p.detached}
        ended = [w for w in process_registry.pending_watchers if w["session_id"] not in runs]
        process_registry.pending_watchers[:] = [w for w in process_registry.pending_watchers if w["session_id"] in runs]
        await asyncio.gather(*(self.runner._run_process_watcher({**w, "check_interval": 0}) for w in ended))
        await drain_awaited_completions(self.runner)
        await self.runner._drain_watch_notifications(process_registry.completion_queue)
        for chat in self.chats.values() if settle else ():
            await chat.idle()

    def receipt(self, process_id, profile="default"):
        """The process's saved result in that profile, or None."""
        path = self.homes[profile] / "logs" / "process-results" / f"{process_id}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def disposition(self, process_id, profile="default"):
        notification = (self.receipt(process_id, profile) or {}).get("notification") or {}
        return notification.get("status"), notification.get("reason")

    # ── endings ─────────────────────────────────────────────────────────────

    async def stop(self, **how):
        """The production stop (SIGTERM, or a restart)."""
        self.runner._running = True
        await self.runner.stop(**how)
        await self._close()

    async def crash(self):
        """The gateway dies where it stands. Its jobs live on; the threads that read them die with it."""
        for process in list(process_registry._running.values()):
            process.id = "proc_" + "0" * 12  # this interpreter's reader outlives the "crash": it must not file anything
        for authority in self.authorities.values():
            for live in authority.sessions.values():
                if live.task is not None:
                    live.task.cancel()
        await self._close()

    async def _close(self):
        for authority in self.authorities.values():
            authority.persistence.close()
        self.runner.close_all_session_db_handles()
        self.runner.session_store.close_all_db_handles()

    async def close(self):
        """End every job by itself, then this gateway."""
        gates = [os.open(gate, os.O_RDWR | os.O_NONBLOCK) for gate in self._gates.iterdir()]
        try:
            for gate in gates:
                os.write(gate, b"go\n")
            await async_wait_until(lambda: all(p["status"] != "running" for p in process_registry.list_sessions()),
                                   what="the jobs ended", timeout=20)
        finally:
            for gate in gates:
                os.close(gate)
        await self._close()
        ProcessRegistry.__init__(process_registry)
