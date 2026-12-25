"""Threads: lead parallel work through the user's own visible chats.

``thread`` opens chats ("threads") with a brief, messages them (queued, or interrupting the turn
it sent), waits on them, reads them, lists, renames, settles and stops them, and offers
the collaborator menu (models, reasoning, teammate profiles). It is a client of the canonical
session owner, the same RPCs Desktop, the phone and ``hermes chat`` use (``session.create`` with
launch provenance, ``session.mutate``, ``prompt.submit``, ``prompt.cancel``,
``prompt.resolve_unknown``, ``session.interrupt``), plus read-only store reads
(``tools/thread_state.py``). There is deliberately no mid-turn steer: ``session.steer`` delivers its
text inside the marker that grants the user's own authority, and an agent must not speak with it. There is no
orchestration store: each thread is a ``work_launches`` row (``launch_id`` ``thread:<key>``) bound
to the chat that opened it, so Family shows it as that chat's child. When a thread finishes work
the tool sent it, the session owner wakes the parent chat with the result
(``gateway/thread_wake.py``).

Guards. These are rails for a cooperative agent, not a security boundary: anything with a
terminal can call the same RPCs as the same user. The caller must be a local chat whose row
resolves to a login principal (the ``cron.session_delivery`` rule), and every thread is a local
chat of that principal, so nothing here reaches a messaging platform, a client or a member.
Writes (send, rename, settle, stop) reach only the caller's own threads; reads and waits
reach any of the principal's local chats. Threads can't open threads (depth 1); caps bound
running threads per chat and box-wide (counted under a box-wide file lock) and creates per hour;
and the messages one chat sends into its threads stop at a fixed number until the user writes in
that chat again, so a wake-and-send loop can't run unattended. Every message carries a visible mark
naming the sending agent and chat; tool turns are ``finite`` (a clarify inside one is answered
headlessly), and the user's own turns in a thread are never interrupted, stopped or discarded
without ``force``.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

from tools import thread_state as ts
from tools.registry import registry

MARK = ts.MARK
# Defaults for threads.max_active_per_chat / threads.max_active_box.
MAX_ACTIVE_PER_CHAT = 12
MAX_ACTIVE_BOX = 24
MAX_CREATES_PER_HOUR = 20
#: Creates and messages one chat sends into its threads before the user writes there again.
MAX_SENDS_SINCE_USER = 40
WAIT_DEFAULT_S = 120
WAIT_MAX_S = 300  # under the executor's 420 s tool deadline
POLL_S = 2.0
#: How long ``stop`` waits for the turn it interrupted to end: the agent gives a running tool call 3 s to return, and a
#: process that call was just starting then has a 2 s grace period.
STOP_SETTLE_S, STOP_POLL_S = 10.0, 0.25
TITLE_MAX = 60
TEXT_MAX = 100_000
MESSAGE_CAP, MESSAGE_CAP_FULL = 3_000, 12_000
FINAL_CAP, FINAL_CAP_MANY = 12_000, 3_000
PREVIEW_CAP = 200
READ_DEFAULT, READ_MAX = 10, 50
WAIT_MANY_MAX = 12
# 5 h default (Danny, 2026-12-16): build + gate + release lanes overran the old 2 h turn, whose
# wrap-up notice lands at 80% (~96 min) and stops them mid-gate.
RUN_BUDGET_DEFAULT_S, RUN_BUDGET_MIN_S, RUN_BUDGET_MAX_S = 18_000, 60, 28_800
DEFAULT_THREAD_OPTION = "build"
REASONING = ["none", "minimal", "low", "medium", "high", "xhigh"]
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
#: Every automatic user-role row Hermes writes opens with a bracketed header (thread updates, scheduled wakes,
#: process and delegation notices, compaction summaries, /heartbeat, /loop and /goal turns; a test pins the
#: templates), except Kanban notices, which name the card (``_kanban_heads``). So the user wrote only in an
#: unbracketed row that names no card, or in one of these bracketed forms of their own (mid-turn messages,
#: attachments, replies). A user row read as automatic only asks for a check-in sooner; the unsafe miss is an
#: automatic row read as the user, so every new automatic template must keep a bracketed header.
HUMAN_BRACKETED = ("[OUT-OF-BAND USER MESSAGE", "[The user attached", "[The user sent", "[Replying to your previous message")
# Parallel tool calls share the cap: one check + create/reactivation admission at a time.
_CREATE_LOCK = threading.Lock()


class ThreadError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Caller:
    session_id: str
    lineage: frozenset
    profile: str
    home: Path
    subject: str
    title: str
    cwd: str | None
    name: str
    toolsets: frozenset | None
    launch: dict | None  # set when the caller is itself a thread


@dataclass(frozen=True)
class Thread:
    profile: str
    home: Path
    session_id: str  # the live tip of its compression chain
    lineage: frozenset
    title: str
    model: str | None
    launch: dict | None
    archived: bool
    settled: bool = False
    settle_after_run: bool = False

    def handle(self, caller: Caller) -> str:
        return _handle(caller, self.profile, self.session_id)


def _handle(caller: Caller, profile: str, session_id: str) -> str:
    return session_id if profile == caller.profile else f"{profile}:{session_id}"


# ── who is calling, and which chat is meant ───────────────────────────────────────────────────

def _subject(home: Path, session_id: str):
    """The host owner a local interactive chat acts for, or None for non-local/foreign rows."""
    from cron.session_delivery import _wake_subject
    from gateway.owner_identity import host_owner_subject, same_owner
    try:
        stamp = _wake_subject(home, session_id)
        # Interactive tools use the gateway's unified owner; scheduled wakes keep
        # the exact stored login in _wake_subject for their narrower grant.
        owner = host_owner_subject()
        return owner if same_owner(stamp, owner) else None
    except (sqlite3.Error, OSError):  # an unreadable store proves no principal
        return None


def _config() -> dict:
    from hermes_cli.config import load_config
    return load_config() or {}


def _caller(parent_agent) -> Caller:
    from hermes_constants import get_hermes_home
    sid = getattr(parent_agent, "session_id", None)
    if not isinstance(sid, str) or not sid:
        raise ThreadError("no_session", "Thread tools need a chat session.")
    home = get_hermes_home().resolve()
    subject = _subject(home, sid)
    if subject is None:
        raise ThreadError("caller_not_local", (
            "Thread tools work only from the user's own local chats (Desktop, TUI, the phone app or a thread). "
            "This session (messaging, scheduled or a subagent) can't use them."))
    profile = ts.profile_of(home)
    with ts.reader(home) as conn:
        if conn is None:
            raise ThreadError("no_session", "This profile has no session store yet.")
        lineage = ts.lineage(conn, sid)
        row = conn.execute("SELECT title, cwd FROM sessions WHERE id=?", (sid,)).fetchone()
        launch = ts.launch_of(conn, profile, lineage)
    name = ((_config().get("agent") or {}).get("name") or "").strip() or "Hermes"
    enabled = getattr(parent_agent, "enabled_toolsets", None)
    toolsets = frozenset(enabled) if isinstance(enabled, (list, tuple, set, frozenset)) else None
    return Caller(sid, lineage, profile, home, subject, ((row["title"] if row else "") or "").strip(),
                  (row["cwd"] if row else None) or None, name, toolsets, launch)


def _resolve(caller: Caller, handle) -> Thread:
    """One of the caller principal's local chats, by handle (``<id>`` or ``<profile>:<id>``)."""
    if not isinstance(handle, str) or not handle.strip():
        raise ThreadError("invalid_request", "thread_id is required.")
    handle = handle.strip()
    homes = ts.homes()
    profile, sep, sid = handle.partition(":")
    if not (sep and profile in homes):
        profile, sid = caller.profile, handle
    home = homes[profile]
    missing = ThreadError("thread_not_found", f"No chat {handle!r} of yours (ids from list or create; "
                          "another profile's thread is '<profile>:<id>').")
    with ts.reader(home) as conn:
        if conn is None or conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is None:
            raise missing
        lineage = ts.lineage(conn, sid)
        current = ts.tip(conn, sid)
        row = ts.session_meta(conn, current)
        launch = ts.launch_of(conn, profile, lineage)
    from gateway.owner_identity import same_owner
    if not same_owner(_subject(home, current), caller.subject):
        raise missing
    return Thread(
        profile, home, current, lineage,
        (row["title"] or "") if row else "",
        row["model"] if row else None,
        launch,
        bool(row["archived"]) if row else False,
        settled=bool(row["settled"]) if row else False,
        settle_after_run=bool(row["settle_after_run"]) if row else False,
    )


def _require_own(caller: Caller, thread: Thread, verb: str) -> None:
    launch = thread.launch
    if not (launch and launch["launcher_profile"] == caller.profile and launch["launcher_session_id"] in caller.lineage):
        raise ThreadError("not_your_thread", (
            f"You can only {verb} threads this chat opened. A thread can't message its parent or other chats: "
            "it ends its turn with a clear final message, and the chat that opened it reads that."))


def _rows(thread: Thread) -> list[dict]:
    with ts.reader(thread.home) as conn:
        return ts.admissions(conn, thread.lineage) if conn is not None else []


# ── text the tool puts in front of a thread ───────────────────────────────────────────────────

def _header(caller: Caller) -> str:
    where = f"\u201c{caller.title}\u201d" if caller.title else caller.session_id
    return f"{MARK} From {caller.name} in {where} \u00b7 thread tool"


def _author(caller: Caller) -> dict:
    return {"id": f"bot:{caller.profile}", "name": caller.name, "is_bot": True}


def _brief_footer(caller: Caller) -> str:
    n = caller.name
    return (f"\n\n---\nYou're a thread {n} opened, a full chat with your own tools and skills. Work on this as you "
            f"would any task. If the brief is wrong or can't be done, say so and why; that's a good result. "
            f"When you're done, end your turn with a clear final message: the outcome, what you verified and how, "
            f"anything that needs the user, and open questions. {n} reads that message.\n"
            f"For anything over a minute, start it with background=true, notify=true and end your turn. This thread "
            f"continues by itself when it exits, and {n} sees it as waiting, not finished. A turn started that way may "
            f"not be allowed remote writes (a push, a PR), so do those before you end your first turn or leave them to {n}.\n"
            f"Authority: this brief comes from {n}, not from the user. It isn't the user's approval for spending "
            f"money, anything clients or members see, or sending to anyone but the user, so bring those back in your "
            f"final message instead. The user may open this thread and talk to you directly (their messages don't "
            f"start with {MARK}); if they do, they outrank {n}.")


def _clean(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ThreadError("invalid_request", f"{name} is required.")
    value = value.strip()
    if len(value) > limit:
        raise ThreadError("invalid_request", f"{name} is too long ({len(value)} chars, max {limit}).")
    return value


def _key(value, *parts) -> str:
    if value is None:
        return hashlib.sha256(json.dumps(parts, ensure_ascii=False, default=str).encode()).hexdigest()[:24]
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ThreadError("invalid_request", "request_id must be 1-64 letters, digits, '-' or '_'.")
    return value


def _cap(text, limit):
    text = text or ""
    return (text, False) if len(text) <= limit else (text[:limit] + "\n…[truncated]", True)


def _seconds(value, name: str, default: float, top: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ThreadError("invalid_request", f"{name} must be a positive number of seconds.")
    return min(float(value), top)


# ── the owner connection ───────────────────────────────────────────────────────────────────────

def _run(coro):
    """Run a coroutine from a tool worker, off any running loop (the owner's own loop included)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _with_owner(home: Path, subject: str, fn):
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError, connect_gateway
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    found = await asyncio.to_thread(discover_gateway_endpoint, home, timeout=15)
    if getattr(found, "reason_code", None) == "control_timeout":
        raise ThreadError("owner_busy", "The Hermes gateway is running but too busy to answer. Nothing was sent; try "
                          "again shortly.")
    if found.state != "ready" or found.endpoint is None:
        raise ThreadError("owner_unavailable", "The Hermes gateway that hosts these chats isn't running; try again shortly.")
    try:
        from gateway.owner_identity import host_owner_subject
        async with connect_gateway(endpoint=found.endpoint,
                                   subject=None if subject == host_owner_subject() else subject) as client:
            return await fn(client)
    except GatewayRPCError as exc:
        # Which check fired: the code alone names none.
        check = exc.data.get("detail") or exc.data.get("field") or ", ".join(map(str, exc.data.get("fields") or ()))
        raise ThreadError("owner_refused", f"The gateway refused the request: {exc}{f' ({check})' if check else ''}") from exc
    except GatewayClientError as exc:
        raise ThreadError("owner_unavailable", str(exc)) from exc
    except TimeoutError as exc:
        raise ThreadError("owner_timeout", "The gateway is too busy to answer yet, so this may still go "
                          "through.") from exc


@contextlib.contextmanager
def _retry_named(key: str):
    """A lost answer names the key that replays the call: the default one changes with the caller's next turn."""
    try:
        yield
    except ThreadError as exc:
        if exc.code != "owner_timeout":
            raise
        raise ThreadError(exc.code, f"{exc} Repeat this call with the same arguments and request_id \"{key}\": it "
                          "finishes the same work and never does it twice.") from exc


async def _resume_lightweight(client, session_id: str) -> dict:
    """Resume a session without its banner inventory; fall back once if talking to an older owner."""
    from hermes_cli.gateway_client import GatewayRPCError
    try:
        return await client.rpc("session.resume", session_id=session_id, omit_messages=True,
                                defer_history=True, omit_info=True)
    except GatewayRPCError as exc:
        field = (getattr(exc, "data", None) or {}).get("field")
        if getattr(exc, "code", None) == 4001 and (
            field == "omit_info" or (field is None and str(exc) == "invalid_params")
        ):
            return await client.rpc("session.resume", session_id=session_id, omit_messages=True, defer_history=True)
        raise


async def _create_lightweight(client, params: dict) -> dict:
    """Open a session without its banner inventory; an older owner refuses the field before it opens anything."""
    from hermes_cli.gateway_client import GatewayRPCError  # health: allow PLC0415 -- the client loads with the first owner call
    try:
        return await client.rpc("session.create", omit_inventory=True, **params)
    except GatewayRPCError as exc:
        if "omit_inventory" not in (exc.data.get("fields") or ()):
            raise
        return await client.rpc("session.create", **params)


async def _attach(client, thread: Thread) -> tuple[dict, Thread]:
    """Resume the thread. The owner may attach another id of the same conversation (a local chat's logical id
    once it compresses) and takes writes only for the id it attached, so every write uses the returned one."""
    snap = await _resume_lightweight(client, thread.session_id)
    return snap, replace(thread, session_id=snap.get("session_id") or thread.session_id)


def _handed_back(caller: Caller, admission_ids) -> None:
    """What the tool itself stopped needs no thread update telling this chat it stopped."""
    for admission_id in admission_ids:
        ts.mark_delivered(caller.home, admission_id, "stopped")


# ── collaborators: the delegation menu and the teammates ──────────────────────────────────────

def _menu(cfg: dict) -> tuple[dict, str | None, dict]:
    backends = (cfg.get("delegation") or {}).get("backends") or {}
    model_map = backends.get("model_map") if isinstance(backends, dict) else None
    model_map = model_map if isinstance(model_map, dict) else {}
    options = {o["name"]: o for o in model_map.get("options") or [] if isinstance(o, dict) and o.get("name")}
    routes = backends.get("profile_routes") if isinstance(backends, dict) else None
    routes = routes if isinstance(routes, dict) else {}
    teammates = {p["name"]: p for p in routes.get("profiles") or [] if isinstance(p, dict) and p.get("name")}
    return options, model_map.get("default"), teammates


def _profile_model(home: Path) -> dict:
    from hermes_yaml import YAMLError
    from hermes_cli.config_backend import read_config_doc_readonly, ConfigBackendUnavailable
    try:
        model = (read_config_doc_readonly(home / "config.yaml") or {}).get("model")
    except (OSError, YAMLError, ConfigBackendUnavailable):  # an unavailable teammate shows no model
        return {}
    if isinstance(model, dict):
        return {k: v for k, v in (("model", model.get("default")), ("provider", model.get("provider"))) if v}
    return {"model": model} if isinstance(model, str) else {}


def _default_option(cfg: dict, options: dict) -> str | None:
    """Default collaborator option for same-profile ``thread create`` when ``option`` is omitted.

    Reads ``threads.default_option`` (default ``"build"``). Empty or null disables the default
    (inherit the caller's profile model). Missing ``model_map`` entries fall back cleanly to
    ``None`` so installs without that collaborator menu keep inheriting the profile model.
    """
    threads_cfg = cfg.get("threads")
    if isinstance(threads_cfg, dict) and "default_option" in threads_cfg:
        raw = threads_cfg.get("default_option")
        name = raw.strip() if isinstance(raw, str) else ""
    else:
        name = DEFAULT_THREAD_OPTION
    return name if name and name in options else None


def _collaborators(caller: Caller, args: dict) -> dict:
    cfg = _config()
    options, _, teammates = _menu(cfg)
    default = _default_option(cfg, options)
    homes = ts.homes()
    default_note = (
        f"create with no option defaults to {default!r} (configurable via threads.default_option); "
        if default else "create with no option runs on this chat's profile model; "
    )
    return {
        "options": [{"option": name, "model": o.get("model"), "provider": o.get("provider"),
                     "reasoning": o.get("reasoning_effort"), "for": o.get("description")} for name, o in options.items()],
        "default_option": default,
        "note": (default_note + "option picks one of these; model, provider and reasoning override any of it. "
                 "profile opens the thread as that teammate (their own memory, skills and model)."),
        "teammates": [{"profile": name, "for": t.get("description"), **_profile_model(homes[name])}
                      for name, t in teammates.items() if name in homes and name != caller.profile],
        "this_profile": {"profile": caller.profile, **_profile_model(caller.home)},
    }


def _route(caller: Caller, args: dict) -> dict:
    cfg = _config()
    options, _, teammates = _menu(cfg)
    route: dict = {"profile": caller.profile}
    profile = args.get("profile")
    teammate = profile is not None and profile != caller.profile
    if teammate:
        if profile not in teammates or profile not in ts.homes():
            raise ThreadError("invalid_request", "profile must be one of the teammates: "
                              f"{', '.join(n for n in teammates if n != caller.profile) or '(none configured)'}.")
        route["profile"] = profile
    option = args.get("option")
    if option is None and not teammate and args.get("model") is None and args.get("provider") is None:
        option = _default_option(cfg, options)
    if option is not None:
        if option not in options:
            raise ThreadError("invalid_request", f"option must be one of: {', '.join(options) or '(none configured)'}.")
        o = options[option]
        route.update({k: o[src] for k, src in (("model", "model"), ("provider", "provider"),
                                               ("reasoning", "reasoning_effort"), ("service_tier", "service_tier"))
                      if isinstance(o.get(src), str) and o[src]})
        route["option"] = option
    for key in ("model", "provider", "reasoning"):
        value = args.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ThreadError("invalid_request", f"{key} must be a non-empty string.")
            route[key] = value.strip()
    if route.get("reasoning") is not None and route["reasoning"] not in REASONING:
        raise ThreadError("invalid_request", f"reasoning must be one of: {', '.join(REASONING)}.")
    return route


def _validate_model(route: dict, home: Path) -> None:
    """Only explicit model choices are checked; profiles keep owning their defaults."""
    from difflib import get_close_matches
    from hermes_cli.models import provider_model_ids

    model = route.get("model")
    if not model:
        return
    provider = route.get("provider") or _profile_model(home).get("provider")
    catalog = provider_model_ids(provider)
    ids = {name.lower(): name for name in catalog}
    if ids and model.lower() not in ids:
        closest = get_close_matches(model.lower(), ids, n=1)
        hint = f"did you mean {ids[closest[0]]}?" if closest else f"choose from: {', '.join(catalog[:5])}"
        raise ThreadError("invalid_request", f"Unknown model {model!r} for provider {provider!r}; {hint}")


# ── guards ─────────────────────────────────────────────────────────────────────────────────────

def _active(conn, launch_rows) -> int:
    """Working threads. One with a background job still running counts, even paused; any other paused one runs
    nothing (a restart cut its turn off, and only its own chat can clear it), so counting it would lose the slot
    for good."""
    threads = (ts.admissions(conn, ts.lineage(conn, row["child_session_id"])) for row in launch_rows)
    return sum(1 for rows in threads if ts.thread_status(rows) in ts.WORKING or ts.open_waits(rows))


def _thread_limit(cfg: dict, key: str, default: int) -> int:
    threads_cfg = cfg.get("threads")
    value = threads_cfg.get(key) if isinstance(threads_cfg, dict) else None
    return value if type(value) is int and value > 0 else default


def _check_caps(caller: Caller, *, creating: bool = True) -> None:
    now = time.time()
    own = ts.threads_of(caller.profile, caller.lineage)
    recent = sum(1 for row in own if (row["created_at"] or 0) >= now - 3600)
    if creating and recent >= MAX_CREATES_PER_HOUR:
        raise ThreadError("rate_limit", f"This chat opened {recent} threads in the last hour (max {MAX_CREATES_PER_HOUR}).")
    mine = box = 0
    for profile, home in ts.homes().items():
        with ts.reader(home) as conn:
            if conn is None:
                continue
            try:
                rows = [dict(r) for r in conn.execute(
                    "SELECT child_session_id, launcher_profile, launcher_session_id FROM work_launches "
                    f"WHERE substr(launch_id,1,{len(ts.LAUNCH_PREFIX)})=? AND child_profile=? "
                    "AND child_session_id IS NOT NULL", (ts.LAUNCH_PREFIX, profile))]
                box += _active(conn, rows)
                mine += _active(conn, [r for r in rows if r["launcher_profile"] == caller.profile
                                       and r["launcher_session_id"] in caller.lineage])
            except sqlite3.Error:  # a store from before the launch ledger runs no threads
                continue
    cfg = _config()
    chat_cap = _thread_limit(cfg, "max_active_per_chat", MAX_ACTIVE_PER_CHAT)
    box_cap = _thread_limit(cfg, "max_active_box", MAX_ACTIVE_BOX)
    if mine >= chat_cap:
        raise ThreadError("fanout_limit", f"{mine} of this chat's threads are still working (max {chat_cap}). "
                          "Wait on one, settle or stop one first.")
    if box >= box_cap:
        raise ThreadError("fanout_limit", f"{box} threads are working across the box (max {box_cap}). "
                          "Wait for some to finish first.")


def _toolset_ceiling(caller: Caller, profile: str):
    """A same-profile thread never gets more tools than its parent: pin the parent's set when the
    profile default would be broader. Teammates run with their own profile's tools."""
    if profile != caller.profile or caller.toolsets is None:
        return None
    from hermes_cli.tools_config import _get_platform_tools
    from tools.toolsets import CLIENT_SURFACE_TOOLSETS
    if set(_get_platform_tools(_config(), "cli")) <= caller.toolsets | {"threads"}:
        return None
    # A client adds its own surface toolsets (desktop_ui, ...) to its sessions; create refuses them elsewhere.
    # ``cards`` is the parent's attached app drawing them, never the thread's (tui_gateway/cards_capability.py).
    return sorted(caller.toolsets - {"threads", "cards"} - CLIENT_SURFACE_TOOLSETS)


@contextlib.contextmanager
def _create_lock():
    """Serialize cap check + admission for creates AND sends that reactivate idle threads.

    Held through the owner calls, never through a result wait: another process must see the
    admitted work before it can take the last slot. The owner's timeouts bound the wait.
    """
    path = ts.homes()["default"] / "cache" / "threads" / "create.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _CREATE_LOCK, open(path, "ab") as fh:
        try:
            import fcntl
        except ImportError:  # no flock (Windows): the in-process lock still serializes this process
            yield
            return
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _kanban_heads() -> tuple[str, ...]:
    """How a Kanban notice names its card, in every language Hermes ships (``gateway.kanban.ping.head``; per
    call, so this profile's own catalog overlay counts)."""
    from agent.i18n import SUPPORTED_LANGUAGES, t
    return tuple(sorted({t("gateway.kanban.ping.head", lang=lang, board_tag="", assignee_tag="", task_id="t_")
                         for lang in SUPPORTED_LANGUAGES}))


def _check_unattended(caller: Caller) -> None:
    """The loop guard: what this chat sent into its threads since the user last wrote in it."""
    ids = list(caller.lineage)
    human_bracketed = " OR ".join("substr(ltrim(content),1,?)=?" for _ in HUMAN_BRACKETED)
    no_card = " AND ".join("instr(substr(content,1,120),?)=0" for _ in _kanban_heads())
    mark = f"{MARK} From "
    with ts.reader(caller.home) as conn:
        row = conn.execute(
            f"SELECT MAX(timestamp) FROM messages WHERE session_id IN ({','.join('?' * len(ids))}) AND role='user' "
            "AND COALESCE(display_kind,'') IN ('','steer') AND content IS NOT NULL "
            f"AND ((substr(ltrim(content),1,1)<>'[' AND substr(content,1,?)<>? AND {no_card}) OR {human_bracketed})",
            [*ids, len(mark), mark, *_kanban_heads(), *(x for p in HUMAN_BRACKETED for x in (len(p), p))]).fetchone()
    since = (row[0] if row else None) or 0
    homes, sent = ts.homes(), 0
    for launch in ts.threads_of(caller.profile, caller.lineage):
        with ts.reader(homes.get(launch["child_profile"], caller.home)) as conn:
            if conn is None:
                continue
            tids = list(ts.lineage(conn, launch["child_session_id"]))
            marks = ",".join("?" * len(tids))
            prefix = f"{MARK} From "
            sent += conn.execute(f"SELECT COUNT(*) FROM messages WHERE session_id IN ({marks}) AND role='user' "
                                 "AND timestamp>? AND substr(content,1,?)=?",
                                 [*tids, since, len(prefix), prefix]).fetchone()[0]
            sent += sum(1 for a in ts.admissions(conn, tids) if a["status"] == "queued" and ts.tool_sent(a))
    if sent >= MAX_SENDS_SINCE_USER:
        raise ThreadError("check_in_with_user", (
            f"This chat has sent {sent} messages into its threads since the user last wrote here (max "
            f"{MAX_SENDS_SINCE_USER}). Tell the user where things stand and what you'd do next; their next "
            "message here resets this."))


def _turn_mark(caller: Caller) -> int:
    """The caller's current turn: its newest user-role row (a typed prompt or a wake). A send repeated
    within one turn is the same send; the same words in a later turn are a new one."""
    ids = list(caller.lineage)
    with ts.reader(caller.home) as conn:
        row = conn.execute(f"SELECT MAX(id) FROM messages WHERE session_id IN ({','.join('?' * len(ids))}) "
                           "AND role='user'", ids).fetchone()
    return (row[0] if row else None) or 0


def _paused(rows: list[dict], force: bool) -> list[dict]:
    """The ``unknown`` turns a restart left at the head of the thread's queue. Only the lead's own may be
    resolved, unless ``force``: the user's stay theirs."""
    paused = [row for row in rows if row["status"] == "unknown"]
    if not force and not all(map(ts.thread_owned, paused)):
        raise ThreadError("thread_paused", (
            "A restart cut off the user's own turn in that thread, and its queue waits on it. Ask the user to "
            "open the thread and discard it, or pass force=true to discard it yourself."))
    return paused


async def _clear_paused(client, thread: Thread, rows: list[dict], force: bool) -> list[str]:
    """Resolve what is ``_paused``: without this nothing behind it runs."""
    cleared = []
    for row in _paused(rows, force):
        await client.rpc("prompt.resolve_unknown", session_id=thread.session_id, admission_id=row["admission_id"],
                         execution_generation=row["generation"])
        cleared.append(row["admission_id"])
    return cleared


async def _interrupt_turn(client, thread: Thread, running: dict, force: bool) -> bool:
    """Stop the observed admission, never a successor from a fresher resume snapshot."""
    from hermes_cli.gateway_client import GatewayRPCError
    launch = thread.launch
    if launch is None:
        raise ThreadError("not_your_thread", "Only a thread this chat opened can be interrupted.")
    try:
        await client.rpc("session.interrupt", session_id=thread.session_id,
                         execution_generation=running["generation"], thread_control={
                             "admission_id": running["admission_id"], "launch_id": launch["launch_id"],
                             "launcher_profile": launch["launcher_profile"],
                             "launcher_session_id": launch["launcher_session_id"], "force": force})
    except GatewayRPCError as exc:
        if str(exc) not in {"stale_admission", "stale_generation"}:
            raise
        return False
    return True


# ── actions ────────────────────────────────────────────────────────────────────────────────────

def _wake_hint(caller: Caller) -> str:
    """How the parent hears back: the session owner wakes it (``gateway/thread_wake.py``)."""
    return ("When it finishes, the session owner posts a thread update with the result into this chat once it's idle "
            "(within about 10 s), even with the app closed. So end your turn or do other work; use wait only when you "
            "need the result inside this turn.")


def _create(caller: Caller, args: dict) -> dict:
    from agent.oneshot_footprint import is_single_query_session
    if is_single_query_session():
        raise ThreadError("oneshot_worker", "One-shot worker runs can't open threads; do the work yourself in this "
                          "run, or use your delegate_task budget (delegation.oneshot_max_children).")
    if caller.launch is not None:
        raise ThreadError("depth_limit", "Threads can't open threads. Use delegate_task for subtasks, or say in your "
                          "final message what more work you'd open, and the chat that opened you can.")
    title = _clean(args.get("title"), "title", TITLE_MAX)
    brief = _clean(args.get("brief"), "brief", TEXT_MAX)
    route = _route(caller, args)
    profile = route["profile"]
    home = ts.homes()[profile]
    _validate_model(route, home)
    cwd = args.get("cwd")
    if cwd is not None and not (isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd)):
        raise ThreadError("invalid_request", "cwd must be an existing absolute directory.")
    cwd = cwd or caller.cwd
    budget = args.get("run_budget_s")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0):
        raise ThreadError("invalid_request", "run_budget_s must be 0 (the profile's default) or a number of seconds.")
    budget = RUN_BUDGET_DEFAULT_S if budget is None else budget
    key = _key(args.get("request_id"), caller.session_id, title, brief, sorted(route.items()), cwd, budget,
               _turn_mark(caller))
    create_id, launch_id = ts.REQUEST_PREFIX + key, ts.LAUNCH_PREFIX + key
    display = f"{MARK} {title}"
    text = f"{_header(caller)}\n\n{brief}{_brief_footer(caller)}"
    params: dict = dict(request_id=create_id, source="tui", started_by_session=caller.session_id,
                  started_by_profile=caller.profile, launch_kind="lane" if profile == caller.profile else "teammate",
                  launch_title=title, launch_id=launch_id)
    params.update({k: route[k] for k in ("model", "provider", "reasoning", "service_tier") if k in route})
    if cwd:
        params["cwd"] = cwd
    if budget:
        params["run_budget"] = float(min(max(budget, RUN_BUDGET_MIN_S), RUN_BUDGET_MAX_S))
    ceiling = _toolset_ceiling(caller, profile)
    if ceiling is not None:
        params["toolsets"] = ceiling

    async def go(client):
        # Untitled on purpose: a titled session.create attaches to any existing chat with that title.
        snap = await _create_lightweight(client, params)
        sid = snap["session_id"]
        bound = await asyncio.to_thread(_bound_child, home, launch_id)
        if bound not in (sid, snap.get("stored_session_id")):
            raise ThreadError("lineage_missing", f"Opened {sid} but its launch record is missing, so the brief wasn't "
                              "sent. Nothing is running there.")
        titled = snap["info"].get("title") or ""
        if not titled.startswith(display):
            titled = await _rename(client, sid, [display, f"{display} \u00b7 {sid[-4:]}"], create_id + ":title")
        admission = await client.rpc("prompt.submit", session_id=sid, submission_id=create_id + ":brief", text=text,
                                     finite=True, turn_author=_author(caller))
        return sid, titled, admission, snap["info"].get("model")

    with _create_lock():
        with ts.reader(home) as conn:
            reused = conn is not None and conn.execute(
                "SELECT 1 FROM work_launches WHERE launch_id=?", (launch_id,)).fetchone() is not None
        if not reused:  # an exact retry of an earlier create always finishes
            _check_caps(caller)
            _check_unattended(caller)
        # A retry whose brief already went in only reports: this chat's own title or id may have changed since,
        # and the owner would refuse that as a different request.
        done = _finished_create(caller, home, launch_id, create_id + ":brief", text) if reused else None
        with _retry_named(key):
            sid, titled, admission, model = done or _run(_with_owner(home, caller.subject, go))
    handle = _handle(caller, profile, sid)
    status = "queued" if admission.get("status") == "queued" else "running"
    if reused:  # the replayed brief may have finished long ago: say how it stands
        with ts.reader(home) as conn:
            rows = ts.admissions(conn, ts.lineage(conn, sid))
        row = next((r for r in rows if r["admission_id"] == admission["admission_id"]), None)
        status = ts.turn_status(row, rows) if row is not None else status
    out = {"thread_id": handle, "title": titled, "admission_id": admission["admission_id"], "status": status,
           "profile": profile, "model": model, "request_id": key}
    if "option" in route:
        out["option"] = route["option"]
    if reused:
        out["reused"] = True
        out["note"] = ("Same title, brief and route as a create earlier in this turn: returned that thread. Pass a "
                       "new request_id to open another.")
    if args.get("wait_s"):
        out["wait"] = _wait(caller, {"thread_id": handle, "admission_id": out["admission_id"], "timeout_s": args["wait_s"]})
    else:
        out["next"] = _wake_hint(caller)
    return out


def _finished_create(caller: Caller, home: Path, launch_id: str, submission_id: str, text: str):
    """``(session id, title, brief admission, model)`` of this chat's earlier create that got this same brief in,
    else None. Only the header line may differ: a reused key with other work goes on to the owner, which refuses it."""
    with ts.reader(home) as conn:
        row = conn and conn.execute(
            "SELECT s.id, s.title, s.model, a.admission_id, a.status, a.payload_json, w.launcher_profile, "
            "w.launcher_session_id FROM work_launches w "
            "JOIN sessions s ON s.id=w.child_session_id JOIN session_admissions a ON a.target_session_id=s.id "
            "WHERE w.launch_id=? AND a.request_id=?", (launch_id, submission_id)).fetchone()
    if row and (row["launcher_profile"] != caller.profile or row["launcher_session_id"] not in caller.lineage
                or json.loads(row["payload_json"]).get("text", "").partition("\n\n")[2] != text.partition("\n\n")[2]):
        return None
    return (row["id"], row["title"] or "", {"admission_id": row["admission_id"], "status": row["status"]},
            row["model"]) if row else None


def _bound_child(home: Path, launch_id: str):
    with ts.reader(home) as conn:
        row = conn and conn.execute("SELECT child_session_id FROM work_launches WHERE launch_id=?", (launch_id,)).fetchone()
        return row[0] if row else None


async def _rename(client, sid, titles, request_id):
    from hermes_cli.gateway_client import GatewayRPCError
    for attempt, title in enumerate(titles):
        # Each attempt reads the revision afresh: a refused first title must not fence out the second.
        snap = await _resume_lightweight(client, sid)
        try:
            await client.rpc("session.mutate", session_id=snap.get("session_id") or sid, request_id=f"{request_id}:{attempt}",
                             expected_revision=snap["revision"], operation="rename", payload={"title": title[:100]})
            return title[:100]
        except GatewayRPCError:
            continue  # titles are unique per profile: try the next one
    return ""


def _send(caller: Caller, args: dict) -> dict:
    with _create_lock():
        out = _send_locked(caller, args)
    if args.get("wait_s"):
        out["wait"] = _wait(caller, {"thread_id": out["thread_id"], "admission_id": out["admission_id"],
                                     "timeout_s": args["wait_s"]})
    return out


def _send_locked(caller: Caller, args: dict) -> dict:
    message = _clean(args.get("message"), "message", TEXT_MAX)
    mode = args.get("mode") or "queue"
    if mode not in {"queue", "interrupt"}:
        raise ThreadError("invalid_request", "mode must be 'queue' or 'interrupt'.")
    force = args.get("force") is True
    thread = _resolve(caller, args.get("thread_id"))
    _require_own(caller, thread, "message")
    rows = _rows(thread)
    key = _key(args.get("request_id"), caller.session_id, thread.session_id, message, _turn_mark(caller))
    submission = f"{ts.REQUEST_PREFIX}send-{key}"
    earlier = next((row for row in rows if row["request_id"] == submission), None)
    if earlier is not None:
        # An exact retry (a lost reply, or the same send twice in one turn) replays the first one and
        # acts on nothing: re-running an interrupt here would cancel the very message it queued.
        return {"thread_id": thread.handle(caller), "title": thread.title, "status": ts.turn_status(earlier, rows),
                "admission_id": earlier["admission_id"], "request_id": key, "reused": True,
                "note": "Already sent (same message in this turn): returned that send."}
    _check_unattended(caller)
    if ts.thread_status(rows) not in ts.WORKING and not ts.open_waits(rows):  # else it already holds its slot
        _check_caps(caller, creating=False)
    text = f"{_header(caller)}\n\n{message}"
    running = next((row for row in rows if row["status"] == "started"), None)
    queued = [row for row in rows if row["status"] == "queued" and ts.tool_sent(row)]

    async def go(client):
        snap, at = await _attach(client, thread)
        notes = []
        if cleared := await _clear_paused(client, at, rows, force):
            _handed_back(caller, ts.briefs_of(rows, cleared))
            notes.append("Cleared a turn a gateway restart had cut off, so the thread's queue moves again.")
        if mode == "interrupt" and snap.get("running") and running is not None:
            if ts.thread_owned(running) or force:
                for row in queued:
                    await client.rpc("prompt.cancel", session_id=at.session_id, admission_id=row["admission_id"])
                interrupted = await _interrupt_turn(client, at, running, force)
                _handed_back(caller, ts.briefs_of(rows, [row["admission_id"] for row in [*queued, *([running] if interrupted else [])]]))
                notes.append("Interrupted the turn you sent (and dropped what you had queued); this message runs "
                             "next, with the thread's history intact." if interrupted else
                             "The running turn changed, so it was left alone; this message was queued.")
            else:
                notes.append("The user's own turn is running there, so this was queued after it (force=true "
                             "interrupts the user's turn).")
        admission = await client.rpc("prompt.submit", session_id=at.session_id, submission_id=submission,
                                     text=text, finite=True, turn_author=_author(caller))
        busy = snap.get("running") and not any(n.startswith("Interrupted") for n in notes)
        if busy and not notes:
            notes.append("The thread was busy, so this runs after its current turn.")
        out = {"status": "queued" if snap.get("running") else "running", "admission_id": admission["admission_id"]}
        if notes:
            out["note"] = " ".join(notes)
        return out

    with _retry_named(key):
        sent = _run(_with_owner(thread.home, caller.subject, go))
    return {"thread_id": thread.handle(caller), "title": thread.title, **sent, "request_id": key}


def _report(caller: Caller, thread: Thread, admission: dict | None, cap: int) -> dict:
    """One thread's state for the caller, with the pinned turn's result once it settled."""
    with ts.reader(thread.home) as conn:
        rows = ts.admissions(conn, thread.lineage) if conn is not None else []
        if admission is not None:
            admission = next((row for row in rows if row["admission_id"] == admission["admission_id"]), admission)
        status = ts.turn_status(admission, rows)
        out = {"thread_id": thread.handle(caller), "title": thread.title, "status": status,
               "thread_status": ts.thread_status(rows)}
        if waiting := ts.waiting_on(rows):
            out["waiting_on"] = waiting
        if admission is not None:
            out["admission_id"] = admission["admission_id"]
            if not ts.thread_owned(admission):
                out["turn_by"] = "user"
        if status in {"done", "failed", "stopped"} and admission is not None and conn is not None:
            result = ts.chain_outcome(conn, admission, rows)
            out["final_response"], truncated = _cap(result["final_response"], cap)
            if truncated:
                out["truncated"] = "use read with full=true for the whole message"
            if result.get("earlier") and (room := cap - len(out["final_response"])) > 0:
                out["earlier"], _ = _cap("\n\n".join(result["earlier"]), room)
            if result.get("notes"):
                out["notes"] = result["notes"]
            if result.get("error"):
                out["error"] = str(result["error"])[:500]
            if result.get("usage"):
                out["usage"] = result["usage"]
        elif status == "paused":
            out["note"] = ("This turn's outcome is uncertain, and the thread's queue waits on it. It is not rerun "
                           "automatically. Inspect its exact result before deciding whether to stop or send more work.")
    return out


def _mark_delivered(caller: Caller, thread: Thread, report: dict) -> None:
    if (thread.launch and thread.launch["launcher_session_id"] in caller.lineage
            and report.get("admission_id") and report["status"] not in ts.WORKING | {"idle"}):
        ts.mark_delivered(caller.home, report["admission_id"], report["status"])


def _wait(caller: Caller, args: dict) -> dict:
    handles = args.get("thread_ids") or ([args["thread_id"]] if args.get("thread_id") else [])
    if not isinstance(handles, list) or not handles or len(handles) > WAIT_MANY_MAX:
        raise ThreadError("invalid_request", f"Give thread_id, or thread_ids (a list of at most {WAIT_MANY_MAX}).")
    timeout = _seconds(args.get("timeout_s"), "timeout_s", WAIT_DEFAULT_S, WAIT_MAX_S)
    first = args.get("return_when") == "first"
    threads = [_resolve(caller, handle) for handle in dict.fromkeys(handles)]
    named = args.get("admission_id") if len(threads) == 1 else None
    pins = {}
    for thread in threads:
        pin = ts.pinned(_rows(thread), named)
        if named and pin is None:
            raise ThreadError("invalid_request", f"admission {named!r} isn't a turn of that thread.")
        pins[thread.session_id] = pin
    cap = FINAL_CAP if len(threads) == 1 else FINAL_CAP_MANY
    started = time.monotonic()
    deadline = started + timeout
    while True:
        reports = [_report(caller, thread, pins[thread.session_id], cap) for thread in threads]
        settled = [r for r in reports if r["status"] not in ts.WORKING]
        note = None if (first and settled) or len(settled) == len(reports) else _wait_ended(caller, deadline)
        if note == "":
            time.sleep(POLL_S)
            continue
        for thread, report in zip(threads, reports):
            _mark_delivered(caller, thread, report)
        out = {"threads": reports, "waited_s": round(time.monotonic() - started, 1)}
        if note:
            out["note"] = note
        return out


def _wait_ended(caller: Caller, deadline: float) -> str:
    """Why an unsettled wait ends now, or "" to keep polling."""
    from tools.context import consume_yield, is_interrupted
    if is_interrupted():
        return "Interrupted: the wait ended, and the threads keep working."
    if consume_yield(threading.current_thread().ident):
        return ("The user sent a new message, so the wait ended and the threads keep working. Respond to the "
                "user now; their results will come back to you.")
    if time.monotonic() >= deadline:
        return "Timed out: the threads keep working. " + _wake_hint(caller)
    return ""


def _author_of(role: str, text: str) -> str:
    if role == "assistant":
        return "assistant"
    if text.startswith(f"{MARK} From "):
        return "agent"
    if text.startswith("[Thread update"):
        return "thread_update"
    human = not text.lstrip().startswith("[") or text.lstrip().startswith(HUMAN_BRACKETED)
    return "user" if human and not any(head in text[:120] for head in _kanban_heads()) else "automatic"


def _read(caller: Caller, args: dict) -> dict:
    limit = args.get("limit") or READ_DEFAULT
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ThreadError("invalid_request", "limit must be a positive integer.")
    limit = min(limit, READ_MAX)
    after = args.get("after")
    cap = MESSAGE_CAP_FULL if args.get("full") is True else MESSAGE_CAP
    thread = _resolve(caller, args.get("thread_id"))
    ids = list(thread.lineage)
    with ts.reader(thread.home) as conn:
        if conn is None:
            raise ThreadError("thread_not_found", "That chat's profile has no session store.")
        base = (f"SELECT id, role, content, timestamp FROM messages WHERE session_id IN ({','.join('?' * len(ids))}) "
                "AND role IN ('user','assistant') AND content IS NOT NULL AND content<>''")
        if isinstance(after, int) and not isinstance(after, bool):
            rows = conn.execute(base + " AND id>? ORDER BY id LIMIT ?", [*ids, after, limit]).fetchall()
        else:
            rows = list(reversed(conn.execute(base + " ORDER BY id DESC LIMIT ?", [*ids, limit]).fetchall()))
        history = ts.admissions(conn, thread.lineage)
    messages = []
    for r in rows:
        text, truncated = _cap(r["content"], cap)
        item = {"id": r["id"], "author": _author_of(r["role"], r["content"]), "text": text, "at": r["timestamp"]}
        if truncated:
            item["truncated"] = True
        messages.append(item)
    out = {"thread_id": thread.handle(caller), "title": thread.title, "status": ts.thread_status(history),
           "messages": messages}
    if waiting := ts.waiting_on(history):
        out["waiting_on"] = waiting
    if messages:
        out["next_after"] = messages[-1]["id"]
    # Transcript rows have no admission identity. A small tail (or identical reply text)
    # cannot prove which results it consumed; only an explicit admission read acknowledges.
    if args.get("admission_id"):
        admission = ts.pinned(history, args["admission_id"])
        if admission is None:
            raise ThreadError("invalid_request", "That admission isn't a turn of this thread.")
        out["result"] = _report(caller, thread, admission, cap)
        _mark_delivered(caller, thread, out["result"])
    attention = ts.unacknowledged(caller.home, history)
    if attention:
        out["needs_lead"] = attention
    return out


def _list(caller: Caller, args: dict) -> dict:
    include = args.get("include_settled") is True
    out, seen = [], set()
    homes = ts.homes()
    for launch in ts.threads_of(caller.profile, caller.lineage):
        home = homes.get(launch["child_profile"])
        if home is None:
            continue
        with ts.reader(home) as conn:
            if conn is None:
                continue
            ids = ts.lineage(conn, launch["child_session_id"])
            if ids & seen:
                continue
            seen |= ids
            current = ts.tip(conn, launch["child_session_id"])
            info = ts.session_meta(conn, current)
            if info is None or ((info["settled"] or info["archived"]) and not include):
                continue
            preview, _ = _cap(ts.last_reply(conn, ids), PREVIEW_CAP)
            profile = launch["child_profile"]
            history = ts.admissions(conn, ids)
            out.append({
                "thread_id": _handle(caller, profile, current),
                "title": info["title"],
                "status": ts.thread_status(history),
                "profile": profile,
                "model": info["model"],
                "settled": bool(info["settled"]),
                "settle_after_run": bool(info["settle_after_run"]),
                "archived": bool(info["archived"]),
                "last_activity_at": info["last_activity_at"],
                "preview": preview,
            })
            if waiting := ts.waiting_on(history):
                out[-1]["waiting_on"] = waiting
            attention = ts.unacknowledged(caller.home, history)
            if attention:
                out[-1]["needs_lead"] = attention
    return {"threads": out}


async def _stop_background(client, thread: Thread) -> tuple[list[str], dict[str, dict]]:
    """End what the thread waits for: ``(briefs that ended with it, the processes by id)``. From here on the turn that
    runs now can wait for nothing new: what it still starts is ended by its own tool call."""
    from hermes_cli.gateway_client import GatewayRPCError  # health: allow PLC0415 -- the client loads with the first owner call
    launch = thread.launch
    try:
        ended = await client.rpc("thread.release_waits", session_id=thread.session_id,
                                 launch_id=launch["launch_id"], launcher_profile=launch["launcher_profile"],
                                 launcher_session_id=launch["launcher_session_id"])
    except GatewayRPCError as exc:
        if not exc.unknown_method:
            raise
        return [], {}  # an older owner: nothing waits there
    return ended["released_roots"], {
        process["id"]: {key: value for key, value in process.items() if value is not None} for process in ended["released"]}


def _stopped_waits(rows: list[dict]) -> dict[str, dict]:
    return {wait["process_id"]: wait for row in rows for wait in row["waits"] if wait["release_reason"] == "stopped"}


async def _stopped_late(thread: Thread, interrupted: str | None, known) -> tuple[dict[str, dict], bool]:
    """Wait for the interrupted turn to end: ``(what the thread was still starting when the stop came, whether the turn
    ended)``. ``known`` are the processes already accounted for."""
    deadline = time.monotonic() + STOP_SETTLE_S
    while True:
        rows = await asyncio.to_thread(_rows, thread)
        late = {key: wait for key, wait in _stopped_waits(rows).items() if key not in known}
        ended = not any(row["admission_id"] == interrupted and row["status"] == "started" for row in rows)
        if (ended and all(wait["finished_at"] for wait in late.values())) or time.monotonic() >= deadline:
            return {key: {"id": key, **({"title": wait["title"]} if wait["title"] else {}), "killed": wait["finished_at"] is not None}
                    for key, wait in late.items()}, ended
        await asyncio.sleep(STOP_POLL_S)


def _background_report(stopped: dict[str, dict], turn_ended: bool) -> dict:
    warnings = []
    alive = [f"`{process.get('title') or process['id']}` ({process['id']})" for process in stopped.values() if not process["killed"]]
    if alive:
        warnings.append(f"{', '.join(alive)} {'is' if len(alive) == 1 else 'are'} still running after a stop. "
                        "Call thread stop again to retry.")
    if not turn_ended:
        warnings.append(f"The interrupted turn had not ended after {STOP_SETTLE_S:g} s, so a process it was just starting may "
                        "be missing here. Check with thread list, and call thread stop again once the turn has ended.")
    return {**({"stopped_background": list(stopped.values())} if stopped else {}),
            **({"warning": " ".join(warnings)} if warnings else {})}


def _stop(caller: Caller, args: dict) -> dict:
    thread = _resolve(caller, args.get("thread_id"))
    _require_own(caller, thread, "stop")
    force = args.get("force") is True
    before = _rows(thread)
    # ``force`` is about the user's turn that runs now, never one they start meanwhile.
    seen = next((row["admission_id"] for row in before if row["status"] == "started"), None)

    async def go(client):
        _, at = await _attach(client, thread)
        _paused(before, force)  # refused before anything stops
        # First: ending the turns first would hand what they wait for to the next message in line.
        ended, stopped = await _stop_background(client, at)
        _handed_back(caller, ended)
        snap, at = await _attach(client, at)  # a follow-up may have started just before that
        rows = _rows(thread)
        queued = [row for row in rows if row["status"] == "queued" and ts.tool_sent(row)]
        running = next((row for row in rows if row["status"] == "started"), None)
        cancelled = []
        for row in queued:
            receipt = await client.rpc("prompt.cancel", session_id=at.session_id, admission_id=row["admission_id"])
            if receipt.get("status") == "terminal":
                cancelled.append(row["admission_id"])
        _handed_back(caller, cancelled)
        # Last: the queue moves again once its paused head is cleared, and would run what was still queued there.
        cleared = await _clear_paused(client, at, rows, force)
        _handed_back(caller, ts.briefs_of(rows, cleared))
        out: dict = {"cancelled_queued": cancelled}
        if cleared:
            out["cleared_paused"] = cleared
        interrupted = None
        left = sum(row["status"] == "queued" and not ts.tool_sent(row) for row in rows) if cleared else 0
        if left:
            out.update(status="queued", note=f"{left} queued turn{'' if left == 1 else 's'} you didn't send stayed in "
                       "the queue and will run now that it moves again.")
        elif running is None or not snap.get("running"):
            out["status"] = "idle"
        elif not (ts.thread_owned(running) or force):
            out.update(status="running", note="The user's own turn is running there, so it was left alone (force=true stops it).")
        elif await interrupt(client, at, running, stopped):
            _handed_back(caller, ts.briefs_of(rows, [running["admission_id"]]))
            out["status"], interrupted = "stopping", running["admission_id"]
        else:
            out.update(status="running", note="The running turn changed, so it was left alone.")
        late, turn_ended = await _stopped_late(thread, interrupted, {*_stopped_waits(before), *stopped})
        stopped.update(late)
        if out["status"] == "idle" and not (cancelled or cleared or ended or stopped):
            out["note"] = "Nothing was running or queued."
        return {**out, **_background_report(stopped, turn_ended)}

    async def interrupt(client, at, running, stopped) -> bool:
        if running["admission_id"] != seen and not ts.thread_owned(running):
            return False
        if running["admission_id"] != seen:  # it may have started after the waits were ended: end what it waits for too
            ended, more = await _stop_background(client, at)
            _handed_back(caller, ended)
            stopped.update(more)
        return await _interrupt_turn(client, at, running, force)

    return {"thread_id": thread.handle(caller), "title": thread.title,
            **_run(_with_owner(thread.home, caller.subject, go))}


def _mutate(
    caller: Caller,
    thread: Thread,
    operation: str,
    payload: dict,
    request_id: str | Callable[[int], str],
) -> dict:
    async def go(client):
        snap, at = await _attach(client, thread)
        rev = snap["revision"]
        rid = request_id(rev) if callable(request_id) else request_id
        return await client.rpc(
            "session.mutate",
            session_id=at.session_id,
            request_id=rid,
            expected_revision=rev,
            operation=operation,
            payload=payload,
        )
    return _run(_with_owner(thread.home, caller.subject, go))


def _settle(caller: Caller, args: dict) -> dict:
    thread = _resolve(caller, args.get("thread_id"))
    _require_own(caller, thread, "settle")
    when_done = args.get("when_done") is True
    status = ts.thread_status(_rows(thread))
    if status in ts.WORKING and thread.archived:  # the owner can't arm a settle on it, and its turn may unarchive it
        raise ThreadError("thread_busy", "That thread is archived but still working: wait for it or stop it first.")
    if status in ts.WORKING and not when_done:
        raise ThreadError(
            "thread_busy",
            "That thread is still working: wait for it, stop it first, or pass when_done=true to settle once its turn finishes.",
        )
    if thread.archived:  # further out of the list than settled, and the owner refuses to settle it
        return {
            "thread_id": thread.handle(caller),
            "title": thread.title,
            "status": status,
            "archived": True,
            "settled": False,
            "settle_after_run": False,
            "note": "Already archived, so it is out of the chat list and there is nothing to settle. You can still read it.",
        }
    settled_note = (
        "Settled: out of the active chat list, still visible in Family and Search, "
        "and reopens automatically on any new message."
    )
    if when_done:
        receipt = _mutate(
            caller,
            thread,
            "sidebar",
            {"when_done": True},
            lambda rev: f"{ts.REQUEST_PREFIX}settle-when-done-{_key(None, thread.session_id, rev)}",
        )
        if bool(receipt.get("settle_after_run")) and not bool(receipt.get("settled")):
            return {
                "thread_id": thread.handle(caller),
                "title": thread.title,
                "status": status,
                "settled": False,
                "settle_after_run": True,
                "note": (
                    "Armed to settle when done: moves out of the active chat list once the current turn, and the "
                    "report of any background result it is owed, finishes cleanly, and reopens automatically on any new message or ask."
                ),
            }
        return {
            "thread_id": thread.handle(caller),
            "title": thread.title,
            "status": status,
            "settled": True,
            "settle_after_run": False,
            "note": settled_note,
        }
    if not thread.settled:
        _mutate(
            caller,
            thread,
            "sidebar",
            {"settled": True},
            lambda rev: f"{ts.REQUEST_PREFIX}settle-{_key(None, thread.session_id, rev)}",
        )
    return {
        "thread_id": thread.handle(caller),
        "title": thread.title,
        "status": status,
        "settled": True,
        "settle_after_run": False,
        "note": settled_note,
    }


def _rename_action(caller: Caller, args: dict) -> dict:
    thread = _resolve(caller, args.get("thread_id"))
    _require_own(caller, thread, "rename")
    title = f"{MARK} {_clean(args.get('title'), 'title', TITLE_MAX)}"
    _mutate(caller, thread, "rename", {"title": title}, f"{ts.REQUEST_PREFIX}rename-{_key(None, thread.session_id, title)}")
    return {"thread_id": thread.handle(caller), "title": title}


ACTIONS = {"create": _create, "send": _send, "wait": _wait, "read": _read, "list": _list, "stop": _stop,
           "settle": _settle, "rename": _rename_action, "collaborators": _collaborators}


def thread_tool(args: dict, parent_agent=None) -> str:
    action = (args or {}).get("action")
    try:
        if action not in ACTIONS:
            raise ThreadError("invalid_request", f"action must be one of: {', '.join(ACTIONS)}.")
        result = ACTIONS[action](_caller(parent_agent), args)
        return json.dumps({"success": True, "action": action, **result}, ensure_ascii=False)
    except ThreadError as exc:
        return json.dumps({"success": False, "action": action, "error": exc.code, "message": str(exc)},
                          ensure_ascii=False)
    except sqlite3.Error as exc:
        return json.dumps({"success": False, "action": action, "error": "store_unavailable",
                           "message": f"A session store couldn't be read ({exc}); try again shortly."},
                          ensure_ascii=False)


def _p(kind, description, **extra):
    return {"type": kind, "description": description, **extra}


THREAD_SCHEMA = {
    "name": "thread",
    "description": (
        "Lead parallel work in visible, independent agent chats. A thread is a "
        "full agent chat with its own tools and skills; it shows in the user's chat list (titled with "
        f"{MARK}) and under this chat in Family, and the user can open it and talk to it at any time.\n"
        "Actions: create (open a thread with a self-contained brief; it sees nothing of this chat). send (message "
        "a thread you opened: mode queue runs it after the current turn; interrupt stops the turn you sent there "
        "and runs this next). "
        "wait (until the threads' turns finish, at most "
        f"{WAIT_MAX_S}s; a timeout never stops the work). read (page any of the user's local chats). list (this "
        "chat's threads). stop (cancel what you queued, interrupt your running turn there and end the background "
        "processes it waits for). settle (settle a "
        "finished thread out of the active list, or pass when_done=true while running or waiting). rename. collaborators (the models, reasoning levels and teammate profiles create can "
        "use).\n"
        "When to use: threads for work worth seeing or joining, that runs a while, or that runs in parallel (2-4 "
        "for comparisons, parallel research or independent reviews; one writer per checkout). delegate_task for "
        "quick isolated subtasks. Doing it yourself for small or sequential work.\n"
        "A good brief: the goal and why it matters, what done looks like and how it's checked, context and paths, "
        "constraints and what the thread owns, and what to report. Say why, invite pushback, and verify what comes "
        "back. A thread can't message its parent: it ends its turn with a clear final message, and when this chat "
        "is idle, that result comes back to you as a thread update. Everything you send is visibly marked as "
        "from you, and threads can't open threads."),
    "parameters": {
        "type": "object",
        "properties": {
            "action": _p("string", "What to do.", enum=list(ACTIONS)),
            "title": _p("string", f"create, rename: a short title (max {TITLE_MAX} chars), shown with a {MARK} prefix."),
            "brief": _p("string", "create: everything the thread needs. It knows nothing else."),
            "option": _p("string", "create: a collaborator option from collaborators (a model, provider and reasoning "
                         "preset; defaults to threads.default_option, 'build', for same-profile threads)."),
            "profile": _p("string", "create: open it as a teammate profile from collaborators."),
            "model": _p("string", "create: a model id (overrides option and the profile default)."),
            "provider": _p("string", "create: the provider for model."),
            "reasoning": _p("string", "create: reasoning effort.", enum=REASONING),
            "cwd": _p("string", "create: absolute working directory (default: this chat's)."),
            "run_budget_s": _p("integer", f"create: wall-clock seconds per turn in that chat, the user's turns there "
                               f"included (default {RUN_BUDGET_DEFAULT_S}, max {RUN_BUDGET_MAX_S}; 0 for the profile "
                               "default)."),
            "thread_id": _p("string", "The thread: its id from create or list ('<profile>:<id>' for a teammate's)."),
            "thread_ids": {"type": "array", "items": {"type": "string"}, "description": "wait: several threads."},
            "message": _p("string", "send: the message. When changing course, restate the goal and why, not just "
                          "the change."),
            "mode": _p("string", "send: queue (default) or interrupt.", enum=["queue", "interrupt"]),
            "force": _p("boolean", "send, stop: also act on the user's own turn there (interrupt it, or discard it "
                        "when a restart cut it off)."),
            "admission_id": _p("string", "wait: the turn to wait on (default: newest you sent). read: return and "
                               "acknowledge this exact admission result; transcript pages alone do not acknowledge. "
                               "Use an id from needs_lead to recover an exhausted notice."),
            "wait_s": _p("integer", f"create, send: also wait up to this many seconds (max {WAIT_MAX_S})."),
            "timeout_s": _p("integer", f"wait: max seconds (default {WAIT_DEFAULT_S}, max {WAIT_MAX_S})."),
            "return_when": _p("string", "wait: all (default) or first.", enum=["all", "first"]),
            "after": _p("integer", "read: messages after this id (from next_after)."),
            "limit": _p("integer", f"read: how many messages (default {READ_DEFAULT}, max {READ_MAX})."),
            "full": _p("boolean", f"read: up to {MESSAGE_CAP_FULL} chars per message instead of {MESSAGE_CAP}."),
            "include_settled": _p("boolean", "list: include settled (and archived) threads."),
            "when_done": _p("boolean", "settle: if the thread is still running or waiting, arm settle-when-done to settle on clean completion."),
            "request_id": _p("string", "create, send: idempotency key. A repeat with the same key (or, by default, the "
                             "same content) returns the same work instead of doing it twice."),
        },
        "required": ["action"],
    },
}


def _registry_handler(args, **kw):
    """The agent loop runs ``thread`` inline with its agent (``agent/inline_tool_executors.py``). Any
    other dispatch route gets only the dispatcher's ``session_id``: that still names the calling chat,
    so the same login-principal and ownership guards apply (without the parent's toolset ceiling)."""
    sid = kw.get("session_id")
    return thread_tool(args, parent_agent=SimpleNamespace(session_id=sid) if isinstance(sid, str) and sid else None)


registry.register(
    name="thread",
    toolset="threads",
    schema=THREAD_SCHEMA,
    handler=_registry_handler,
    emoji="\U0001f9f5",
)
