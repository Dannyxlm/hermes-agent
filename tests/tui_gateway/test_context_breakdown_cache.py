"""``session.context_breakdown`` caching: any input the breakdown reads must reach the next answer."""

from __future__ import annotations

import copy
import os
import threading
from collections import Counter
from types import SimpleNamespace

import pytest

from agent import context_file_sources
from hermes_constants import get_hermes_home
from tui_gateway import context_breakdown_cache as cache
from tui_gateway import server


@pytest.fixture(autouse=True)
def _empty_cache():
    cache.clear_context_breakdown_cache()
    yield
    cache.clear_context_breakdown_cache()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A project directory below its git root, as the discovery cwd."""
    cwd = tmp_path / "repo" / "pkg"
    cwd.mkdir(parents=True)
    (tmp_path / "repo" / ".git").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "SOUL.md").write_text("identity")  # else the first build seeds one, a real change
    monkeypatch.setenv("TERMINAL_CWD", str(cwd))
    monkeypatch.setenv("HERMES_HOME", str(home))
    return cwd


def _tool(description: str = "Read a file") -> dict:
    return {"type": "function", "function": {"name": "read_file", "description": description}}


def _agent(**extra) -> SimpleNamespace:
    return SimpleNamespace(**{"model": "m", "provider": "p", "tools": [_tool()], "platform": "cli", **extra})


class _Breakdown:
    """The cache under test in front of a counted build that reads the real context files."""

    def __init__(self, agent: SimpleNamespace | None = None, key: str = "s") -> None:
        self.agent = agent or _agent()
        self.session = {"session_key": key, "cwd": "/w", "profile_home": None}
        self.history = [
            {"role": "user", "content": "alpha"},
            {"role": "user", "content": [{"type": "text", "text": "alpha"}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a"}'}}]},
        ]
        self.builds = 0

    def build(self) -> dict:
        self.builds += 1
        return {"estimated_total": self.builds, "categories": [{"id": "conversation"}],
                "context_files": context_file_sources.context_file_sources_for_agent(self.agent)}

    def ask(self) -> dict:
        return cache.cached_context_breakdown(self.session, self.agent, copy.deepcopy(self.history), self.build)

    def rebuilt_after(self, change) -> bool:
        self.ask()
        self.ask()
        assert self.builds == 1, "an unchanged session must be a hit"
        change()
        self.ask()
        return self.builds == 2


def test_same_name_tool_schema_edit_rebuilds(workspace):
    ask = _Breakdown()

    assert ask.rebuilt_after(lambda: ask.agent.tools.__setitem__(0, _tool("Read a file, with line numbers")))


def _edit_text(history):
    history[0]["content"] = "omega"


def _edit_part(history):
    history[1]["content"][0]["text"] = "omega"


def _edit_tool_call(history):
    history[2]["tool_calls"][0]["function"]["arguments"] = '{"path": "b"}'


@pytest.mark.parametrize("edit", [_edit_text, _edit_part, _edit_tool_call])
def test_equal_length_history_edit_rebuilds(workspace, edit):
    ask = _Breakdown()

    assert ask.rebuilt_after(lambda: edit(ask.history))


@pytest.mark.parametrize("location", [
    "repo/pkg/AGENTS.md", "repo/AGENTS.override.md", "repo/pkg/.hermes.md", "repo/HERMES.md", "repo/pkg/CLAUDE.md",
    "repo/pkg/.cursorrules", "repo/pkg/.cursor/rules/style.mdc"])
def test_newly_created_context_file_rebuilds(workspace, tmp_path, location):
    ask, path = _Breakdown(), tmp_path / location

    def create():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Be brief.")

    assert ask.rebuilt_after(create)
    assert str(path) in {source["path"] for source in ask.build()["context_files"]}


def test_soul_edit_rebuilds(workspace, tmp_path):
    ask = _Breakdown()

    assert ask.rebuilt_after(lambda: (tmp_path / "home" / "SOUL.md").write_text("identiti"))


def test_every_discovered_file_is_a_watched_location(workspace, tmp_path):
    rules = workspace / ".cursor" / "rules"
    rules.mkdir(parents=True)
    for path in (workspace / ".hermes.md", workspace / "AGENTS.md", tmp_path / "repo" / "AGENTS.md",
                 workspace / "CLAUDE.md", workspace / ".cursorrules", rules / "a.mdc", tmp_path / "home" / "SOUL.md"):
        path.write_text(f"rules in {path.name}")

    found = {source["path"] for source in context_file_sources.context_file_sources_for_agent(_agent())}

    assert len(found) == 7
    assert found <= set(map(str, context_file_sources.context_file_watch_paths(_agent())))


def test_refused_symlink_is_never_followed(workspace, tmp_path, monkeypatch):
    outside, elsewhere = tmp_path / "outside.md", tmp_path / "elsewhere.md"
    outside.write_text("private")
    elsewhere.write_text("private too")
    link = workspace / "AGENTS.md"
    link.symlink_to(outside)
    ask = _Breakdown()
    assert {source["label"]: source["status"] for source in ask.ask()["context_files"]}["AGENTS.md"] == "skipped"
    followed = Counter()
    real_stat = os.stat

    def stat(path, *args, follow_symlinks=True, **kwargs):
        followed[str(path)] += follow_symlinks
        return real_stat(path, *args, follow_symlinks=follow_symlinks, **kwargs)

    monkeypatch.setattr(cache.os, "stat", stat)
    outside.write_text("private, and now longer")
    ask.ask()
    assert (ask.builds, followed[str(link)]) == (1, 0)

    link.unlink()
    link.symlink_to(elsewhere)
    signature = cache._file_sig(str(link))
    assert not next(w for w in cache._CACHE["s", id(ask.agent)].watched if w.path == str(link)).unchanged()
    assert signature is not None and followed[str(link)] == 0


def test_edit_behind_an_accepted_symlink_rebuilds(workspace):
    shared = workspace / "shared.md"
    shared.write_text("Rule 1")
    (workspace / "AGENTS.md").symlink_to(shared)
    ask = _Breakdown()

    assert ask.rebuilt_after(lambda: shared.write_text("Rule 2"))


def test_file_that_changes_during_the_build_is_not_recorded_as_seen(workspace):
    rules = workspace / "AGENTS.md"
    rules.write_text("Rule 1")
    ask = _Breakdown()
    build = ask.build

    def racing_build():
        payload = build()
        if ask.builds == 1:
            rules.write_text("Rule 1, amended")
        return payload

    ask.build = racing_build
    ask.ask()
    ask.ask()

    assert ask.builds == 2


def test_unversioned_inputs_are_bounded_by_a_short_ttl(workspace, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: now[0]))
    ask = _Breakdown()

    def expire():
        now[0] += cache._TTL_S

    assert ask.rebuilt_after(expire)
    assert cache._TTL_S <= 60


def test_a_growing_session_keeps_one_fixed_size_entry(workspace):
    ask = _Breakdown()
    for turn in range(20):
        ask.history.append({"role": "user", "content": f"turn {turn}"})
        ask.ask()

    assert ask.builds == 20
    assert list(cache._CACHE) == [("s", id(ask.agent))]
    assert len(cache._CACHE["s", id(ask.agent)].signature) == 16


def test_a_callers_edits_do_not_reach_the_cache(workspace):
    ask = _Breakdown()
    for _ in range(2):
        payload = ask.ask()
        payload["categories"][0]["id"] = "mutated"
        payload["categories"].append({})

    assert ask.ask()["categories"] == [{"id": "conversation"}]


def test_slow_clock_read_of_one_profile_does_not_block_another(workspace, monkeypatch):
    reading, release = threading.Event(), threading.Event()
    reads: Counter = Counter()

    def clock(agent):
        reads[agent.model] += 1
        if agent.model == "slow":
            reading.set()
            assert release.wait(20)
        return {"read": reads[agent.model]}

    monkeypatch.setattr(cache, "cache_window_payload", clock)
    slow, fast = (_Breakdown(_agent(model=name), key=name) for name in ("slow", "fast"))
    for ask in (slow, fast):
        ask.session["profile_home"] = f"/profiles/{ask.session['session_key']}"
        ask.build = lambda: {"prompt_cache": {"read": 0}, "context_files": []}
        assert ask.ask()["prompt_cache"] == {"read": 0}  # a build carries its own reading

    out: dict = {}
    worker = threading.Thread(target=lambda: out.update(slow.ask()))
    worker.start()
    try:
        assert reading.wait(20)
        # The slow profile still holds its read here, so this returning at all proves nothing is shared.
        assert cache._CACHE_LOCK.acquire(timeout=20)
        cache._CACHE_LOCK.release()
        assert fast.ask()["prompt_cache"] == {"read": 1}
    finally:
        release.set()
        worker.join(20)

    assert out["prompt_cache"] == {"read": 1}
    assert reads == {"slow": 1, "fast": 1}


def test_a_hit_reads_the_clock_under_the_sessions_profile(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "b"
    profile.mkdir(parents=True)
    (profile / "SOUL.md").write_text("identity")  # else first use of the profile seeds one, a real change
    homes: list[str] = []
    monkeypatch.setattr(cache, "cache_window_payload", lambda _agent: homes.append(str(get_hermes_home())))
    monkeypatch.setattr("agent.context_breakdown.compute_session_context_breakdown",
                        lambda _agent, _history: {"prompt_cache": None})
    monkeypatch.setitem(server._sessions, "sid", {
        "session_key": "stored", "agent": _agent(), "history": [], "history_lock": threading.Lock(),
        "profile_home": str(profile), "cwd": str(tmp_path), "transport": server._stdio_transport})

    for _ in range(2):
        assert "result" in server._methods["session.context_breakdown"]("r", {"session_id": "sid"})

    assert homes == [str(profile)]
