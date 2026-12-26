"""What a human is shown before a gated write, and that the approved change is the only one that runs.

The write tools plan a gated call without side effects, show that plan, and hold the real call to it.
These tests answer the real gateway queue, so each one covers the prompt and the write after it."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from approval import context as approval_context, gate as approval
from terminal_backends.local import LocalEnvironment
from tools import approval_diff, write_consent
from tools.builtin.files import native as file_operations_native, tool as file_tools
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.tool import patch_tool, read_file_tool, write_file_tool

SESSION = "write-consent-session"


class Desk:
    """The person answering. ``answers`` maps the nth prompt (0-based) to a choice or a callable that acts
    first and returns one; prompts past the list are approved once."""

    def __init__(self) -> None:
        self.cards: list[dict] = []
        self.answers: list = []

    def notify(self, data: dict) -> None:
        turn = len(self.cards)
        self.cards.append(dict(data))
        answer = self.answers[turn] if turn < len(self.answers) else "once"
        approval.resolve_gateway_approval(SESSION, answer() if callable(answer) else answer)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    (tmp_path / "hermes-home").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    token = approval_context.set_current_session_key(SESSION)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    desk = Desk()
    approval.register_gateway_notify(SESSION, desk.notify)
    yield desk
    approval.unregister_gateway_notify(SESSION)
    approval.clear_session(SESSION)
    approval_context.reset_current_session_key(token)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


class RemoteEnv:
    """A sandbox whose paths are spelled like the controller's but live under ``disk``."""
    env_type = "ssh"
    uses_host_filesystem = False

    def __init__(self, namespace: Path, disk: Path) -> None:
        self.namespace, self.disk = str(namespace), str(disk)
        self.cwd = self.namespace
        self.down = False
        self.prelude = ""  # shell run before every command
        self.commands: list[str] = []

    def execute(self, command: str, cwd: str = "", stdin_data: str | None = None, **_kwargs) -> dict:
        self.commands.append(command)
        if self.down:
            return {"output": "ssh: connection lost", "returncode": 255}
        done = subprocess.run(
            ["bash", "-c", (self.prelude + command).replace(self.namespace, self.disk)], cwd=self.disk, capture_output=True,
            input=(stdin_data or "").encode("utf-8", "surrogateescape"), timeout=30, check=False)
        return {"output": done.stdout.decode("utf-8", "surrogateescape").replace(self.disk, self.namespace),
                "returncode": done.returncode}


@pytest.fixture
def remote(project, tmp_path, monkeypatch):
    disk = tmp_path / "remote-disk"
    disk.mkdir()
    env = RemoteEnv(project, disk)
    ops = ShellFileOperations(env, cwd=str(project))
    monkeypatch.setattr(file_tools, "_get_file_ops", lambda _task="default": ops)
    return env


def _write(path: Path, content: str) -> dict:
    return json.loads(write_file_tool(str(path), content))


def _rewrite(path: Path, before: str, after: str) -> dict:
    """A whole-file rewrite by a task that has read the file."""
    path.write_text(before)
    read_file_tool(str(path))
    return _write(path, after)


def _v4a(*sections: str) -> dict:
    return json.loads(patch_tool(mode="patch", patch="\n".join(["*** Begin Patch", *sections, "*** End Patch"])))


def _update(path: Path, old: str, new: str) -> str:
    return f"*** Update File: {path}\n@@\n-{old}\n+{new}"


# ── The backend that will write is the only one that is read ─────────────

def test_a_failing_remote_reader_never_falls_back_to_the_same_named_local_file(desk, project, remote):
    (project / "AGENTS.md").write_text("LOCAL-SENTINEL\n")
    remote.down = True
    result = _write(project / "AGENTS.md", "new rules\n")
    assert "BLOCKED" in result["error"]
    assert desk.cards == [], "a target nobody could identify was put to the user"
    assert "LOCAL-SENTINEL" not in json.dumps(result)


def test_a_remote_change_is_previewed_from_the_remote_file(desk, project, remote):
    (project / "AGENTS.md").write_text("LOCAL-SENTINEL\n")
    remote_file = Path(remote.disk) / "AGENTS.md"
    remote_file.write_text("remote rule\n")
    result = json.loads(patch_tool(path=str(project / "AGENTS.md"), old_string="remote rule", new_string="new rule"))
    assert not result.get("error"), result
    assert "-remote rule\n+new rule\n" in desk.cards[0]["diff"]
    assert "LOCAL-SENTINEL" not in json.dumps(desk.cards)
    assert remote_file.read_text() == "new rule\n"
    assert (project / "AGENTS.md").read_text() == "LOCAL-SENTINEL\n"


def test_a_remote_file_changed_during_review_is_not_overwritten(desk, project, remote):
    remote_file = Path(remote.disk) / "AGENTS.md"
    remote_file.write_text("one\n")
    desk.answers = [lambda: remote_file.write_text("two\n") and "once", "deny"]
    result = _write(project / "AGENTS.md", "mine\n")
    assert "BLOCKED" in result["error"]
    assert [("-one\n" in c["diff"], "-two\n" in c["diff"]) for c in desk.cards] == [(True, False), (False, True)]
    assert remote_file.read_text() == "two\n"


# ── What cannot be shown is left out, and still bound ────────────────────

@pytest.mark.parametrize("content", [b"\x00\x01SECRET-BYTES\x00", b"text \xff\xfe SECRET-BYTES\n"])
def test_binary_content_is_never_put_on_the_card(desk, project, content):
    target = project / "AGENTS.md"
    target.write_bytes(content)
    _write(target, "plain text now\n")
    assert "diff" not in desk.cards[0]
    assert desk.cards[0]["paths"] == [str(target)]
    assert "SECRET-BYTES" not in json.dumps(desk.cards)


def test_an_oversized_file_is_not_shown_but_an_edit_to_it_during_review_is_caught(desk, project):
    target = project / "AGENTS.md"
    body = "x" * (write_consent.MAX_PREVIEW_FILE_BYTES + 1)
    target.write_text(body)
    desk.answers = [lambda: target.write_text(body[:-1] + "y") and "once", "deny"]
    result = _v4a(f"*** Delete File: {target}")
    assert result.get("error")
    assert len(desk.cards) == 2, "the drifted deletion must be asked about again"
    assert not any("xxxx" in c.get("diff", "") for c in desk.cards)
    assert target.read_text().endswith("y"), "the changed file must survive"


def test_a_file_growing_after_it_was_measured_is_read_no_further_than_the_cap(project, monkeypatch):
    target = project / "AGENTS.md"
    target.write_text("y" * 10_000)
    ops = ShellFileOperations(LocalEnvironment(cwd=str(project)), cwd=str(project))
    monkeypatch.setattr(ops, "_probe_regular_file", lambda _path: (10, "ok"))  # the size it had a moment ago
    read = ops.read_file_raw(str(target), max_bytes=1_000)
    assert write_consent.classify_read(read) is write_consent.Evidence.OVERSIZED
    assert not read.content


def test_read_failures_are_not_reported_as_absence(project, remote):
    ops = file_tools._get_file_ops()
    missing = write_consent.classify_read(ops.read_file_raw(str(project / "nope.md")))
    remote.down = True
    failed = write_consent.classify_read(ops.read_file_raw(str(project / "nope.md")))
    assert (missing, failed) == (write_consent.Evidence.ABSENT, write_consent.Evidence.UNREADABLE)


# ── Policy first ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("order", [1, -1])
def test_a_denied_sibling_ends_the_patch_before_anything_is_read(desk, project, monkeypatch, order):
    agents = project / "AGENTS.md"
    agents.write_text("old rule\n")
    denied = Path(os.environ["HOME"]) / ".ssh" / "id_rsa"
    denied.parent.mkdir()
    denied.write_text("SYNTHETIC-KEY\n")
    reads: list[str] = []
    for name in ("read_file_raw", "entry_snapshot", "plan_replace"):
        original = getattr(ShellFileOperations, name)
        monkeypatch.setattr(ShellFileOperations, name, lambda self, path, *a, _o=original, **k: (
            reads.append(path), _o(self, path, *a, **k))[1])
    sections = [_update(agents, "old rule", "new rule"), _update(denied, "SYNTHETIC-KEY", "x")]
    result = _v4a(*sections[::order])
    assert "denied" in result["error"].lower()
    assert (desk.cards, reads) == ([], [])
    assert agents.read_text() == "old rule\n"


def _opened(monkeypatch) -> list[str]:
    """Every file this process opens for reading bytes, by the real path it leads to."""
    opened: list[str] = []
    real = os.open
    monkeypatch.setattr(os, "open", lambda path, *a, **k: (opened.append(os.path.realpath(path)), real(path, *a, **k))[1])
    return opened


@pytest.mark.parametrize("through_link", [False, True])
def test_a_read_denied_file_in_a_gated_call_is_never_opened(desk, project, monkeypatch, through_link):
    agents, secret = project / "AGENTS.md", project / ".env"
    secret.write_text("TOKEN=synthetic\n")
    if through_link:
        agents.symlink_to(secret)
    else:
        agents.write_text("old rule\n")
    opened = _opened(monkeypatch)
    result = _v4a(_update(agents, "TOKEN=synthetic" if through_link else "old rule", "x"),
                  *([] if through_link else [_update(secret, "TOKEN=synthetic", "x")]))
    assert "BLOCKED" in result["error"] and "synthetic" not in json.dumps(result)
    assert (desk.cards, opened) == ([], [])
    assert secret.read_text() == "TOKEN=synthetic\n"


def test_a_link_turned_to_a_read_denied_file_during_binding_is_not_opened(desk, project, monkeypatch):
    agents, secret, rules = project / "AGENTS.md", project / ".env", project / "rules.md"
    secret.write_text("TOKEN=synthetic\n")
    rules.write_text("rule\n")
    agents.symlink_to(rules)
    readlink = os.readlink

    def turn(path, *args, **kwargs):  # after the real path passed policy, before the bytes are read
        target = readlink(path, *args, **kwargs)
        if str(path) == str(agents) and target == str(rules) and turning:
            agents.unlink()
            agents.symlink_to(secret)
        return target
    turning = []
    ops = ShellFileOperations(LocalEnvironment(cwd=str(project)), cwd=str(project))
    monkeypatch.setattr(file_operations_native, "_kind", lambda mode, _k=file_operations_native._kind: (
        turning.append(1), _k(mode))[1])
    monkeypatch.setattr(os, "readlink", turn)
    opened = _opened(monkeypatch)
    snapshot = ops.entry_snapshot(str(agents))
    assert turning and snapshot.error and snapshot.sha256 is None
    assert str(secret) not in opened


@pytest.mark.parametrize("denied", [".env", "home/.ssh/authorized_keys"])
def test_a_remote_link_to_a_denied_file_is_refused_before_its_content_is_hashed(desk, project, remote, monkeypatch,
                                                                                denied):
    disk = Path(remote.disk)
    secret = disk / denied
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("TOKEN=synthetic\n")
    monkeypatch.setenv("HOME", str(project / "home"))
    (disk / "AGENTS.md").symlink_to(secret)
    before = os.stat(secret).st_atime_ns
    os.utime(secret, ns=(before - 10**15, os.stat(secret).st_mtime_ns))  # any read now moves atime (relatime)
    unread = os.stat(secret).st_atime_ns
    result = _write(project / "AGENTS.md", "mine\n")
    assert "BLOCKED" in result["error"] and "denied" in result["error"].lower()
    assert desk.cards == []
    assert os.stat(secret).st_atime_ns == unread, "the denied file was read on the backend"
    assert secret.read_text() == "TOKEN=synthetic\n"


def test_a_write_nobody_is_asked_about_builds_no_preview(desk, project, monkeypatch):
    def planned(*_a, **_k):
        raise AssertionError("a pre-approved write paid for a preview")
    monkeypatch.setattr(write_consent, "_build_plan", planned)
    rc = Path(os.environ["HOME"]) / ".bashrc"
    monkeypatch.setattr(approval, "is_approved", lambda _session, key: key == "shell_rc_write")
    assert not _write(rc, "alias a=b\n").get("error")
    monkeypatch.setattr(approval, "is_approved", lambda *_a: False)
    monkeypatch.setattr(approval, "_yolo_active", lambda: True)
    assert not _write(rc, "alias a=c\n").get("error")
    assert not _write(project / "notes.md", "ordinary\n").get("error")
    assert desk.cards == []


# ── The approved change is the one that runs ─────────────────────────────

def test_a_change_to_a_target_beyond_the_display_cap_is_caught(desk, project, monkeypatch):
    monkeypatch.setattr(write_consent, "MAX_PATHS", 2)
    files = [project / f"n{i:02}" / "AGENTS.md" for i in range(write_consent.MAX_PATHS + 2)]
    for file in files:
        file.parent.mkdir()
        file.write_text("old\n")
    desk.answers = [lambda: files[-1].write_text("old\nadded by someone else\n") and "once", "deny"]
    result = _v4a(*(_update(file, "old", "new") for file in files))
    assert "BLOCKED" in result["error"]
    assert len(desk.cards) == 2 and len(desk.cards[0]["paths"]) == write_consent.MAX_PATHS
    assert [f.read_text() for f in files[:-1]] == ["old\n"] * (len(files) - 1)


def test_a_symlink_swapped_for_another_to_the_same_file_is_a_different_target(desk, project):
    real = project / "rules.md"
    real.write_text("rule\n")
    link = project / "AGENTS.md"
    link.symlink_to(real)

    def swap():
        link.unlink()
        link.symlink_to("./rules.md")
        return "once"
    desk.answers = [swap, "deny"]
    result = _v4a(f"*** Delete File: {link}")
    assert result.get("error")
    assert len(desk.cards) == 2
    assert link.is_symlink() and real.read_text() == "rule\n"


def test_a_target_that_changes_during_both_reviews_is_never_written(desk, project):
    target = project / "AGENTS.md"
    target.write_text("v1\n")
    desk.answers = [lambda: target.write_text("v2\n") and "once", lambda: target.write_text("v3\n") and "once"]
    result = _write(target, "mine\n")
    assert "changed on disk while awaiting approval" in result["error"]
    assert len(desk.cards) == 2
    assert target.read_text() == "v3\n"


@pytest.mark.parametrize("tool", ["write", "patch"])
def test_a_drifted_change_that_left_every_gate_is_not_run_unasked(desk, project, tool):
    notes, rules = project / "notes.md", project / "AGENTS.md"
    rules.write_text("rule\n")
    notes.symlink_to(rules)

    def swap():
        notes.unlink()
        notes.write_text("rule\n")  # an ordinary file now: no gate asks about it
        return "once"
    desk.answers = [swap]
    if tool == "write":
        read_file_tool(str(notes))
    result = _write(notes, "mine\n") if tool == "write" else _v4a(_update(notes, "rule", "mine"))
    assert "changed on disk while awaiting approval" in result["error"]
    assert len(desk.cards) == 1
    assert (notes.read_text(), rules.read_text()) == ("rule\n", "rule\n")


def test_a_link_swapped_while_the_new_content_is_staged_is_not_written_through(desk, project, monkeypatch):
    link, approved, other = project / "AGENTS.md", project / "rules.md", project / "other.md"
    for file in (approved, other):
        file.write_text("rule\n")
    link.symlink_to(approved)
    stage = file_operations_native.atomic_write

    def swap_then_stage(path, data, **kwargs):  # the guard has already passed this write
        link.unlink()
        link.symlink_to(other)
        return stage(path, data, **kwargs)
    monkeypatch.setattr(file_operations_native, "atomic_write", swap_then_stage)
    result = json.loads(patch_tool(path=str(link), old_string="rule", new_string="mine"))
    assert "changed on disk after it was approved" in result["error"]
    assert (approved.read_text(), other.read_text()) == ("rule\n", "rule\n")
    assert sorted(p.name for p in project.iterdir()) == ["AGENTS.md", "other.md", "rules.md"], "a temp was left"


def test_an_edit_landing_while_the_new_content_is_staged_survives(desk, project, monkeypatch):
    target = project / "AGENTS.md"
    target.write_text("rule\n")
    chmod = os.fchmod
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: (chmod(fd, mode), target.write_text("theirs\n"))[0])
    result = json.loads(patch_tool(path=str(target), old_string="rule", new_string="mine"))
    assert "changed on disk after it was approved" in result["error"]
    assert target.read_text() == "theirs\n"


@pytest.mark.parametrize("operation", ["delete", "move"])
def test_an_approved_entry_operation_leaves_no_process_spawn_to_race(desk, project, monkeypatch, operation):
    target = project / "AGENTS.md"
    target.write_text("rule\n")
    spawn, spawned = ShellFileOperations._exec, []

    def swap_then_spawn(self, command, *args, **kwargs):
        if "b64decode" in command or command.startswith("mv "):  # the Delete snippet travels encoded
            spawned.append(command)
            target.write_text("theirs\n")
        return spawn(self, command, *args, **kwargs)
    monkeypatch.setattr(ShellFileOperations, "_exec", swap_then_spawn)
    moved = project / "MOVED.md"
    result = _v4a(f"*** Delete File: {target}" if operation == "delete" else f"*** Move File: {target} -> {moved}")
    assert not result.get("error"), result
    assert (spawned, target.exists()) == ([], False)
    assert operation == "delete" or moved.read_text() == "rule\n"


@pytest.mark.parametrize("swap", ["target", "middle link", "same target"])
def test_a_remote_link_swapped_between_consent_and_apply_is_a_different_target(desk, project, remote, swap):
    disk = Path(remote.disk)
    for name in ("one.md", "two.md"):
        (disk / name).write_text("rule\n")  # equal bytes: only identity tells them apart
    entry, middle = disk / "AGENTS.md", disk / "current"
    middle.symlink_to("one.md")
    entry.symlink_to("current" if swap == "middle link" else "one.md")

    def change():
        link, leads_to = {"target": (entry, "two.md"), "middle link": (middle, "two.md"),
                          "same target": (entry, "one.md")}[swap]
        link.unlink()
        link.symlink_to(leads_to)
        return "once"
    desk.answers = [change, "deny"]
    result = json.loads(patch_tool(path=str(project / "AGENTS.md"), old_string="rule", new_string="mine"))
    assert result.get("error")
    assert len(desk.cards) == 2, "the swapped link was taken for the approved one"
    assert [(disk / name).read_text() for name in ("one.md", "two.md")] == ["rule\n"] * 2


def test_a_remote_file_replaced_by_an_identical_one_is_a_different_target(desk, project, remote):
    entry, twin = Path(remote.disk) / "AGENTS.md", Path(remote.disk) / "twin"
    for file in (entry, twin):
        file.write_text("rule\n")
    desk.answers = [lambda: twin.replace(entry) and "once", "deny"]
    assert _write(project / "AGENTS.md", "mine\n").get("error")
    assert len(desk.cards) == 2


def test_a_remote_link_whose_target_is_replaced_by_an_identical_file_is_a_different_target(desk, project, remote):
    disk = Path(remote.disk)
    for name in ("one.md", "twin"):
        (disk / name).write_text("rule\n")
    (disk / "AGENTS.md").symlink_to("one.md")
    desk.answers = [lambda: (disk / "twin").replace(disk / "one.md") and "once", "deny"]
    assert _write(project / "AGENTS.md", "mine\n").get("error")
    assert len(desk.cards) == 2, "the file put in the target's place was taken for the approved one"
    assert (disk / "one.md").read_text() == "rule\n"


@pytest.mark.parametrize("linked, stat", [(False, "return 1"), (True, "return 1"),
                                          (True, '[ "$1" != -L ] && command stat "$@"')])
def test_an_existing_remote_file_without_stat_metadata_is_refused(desk, project, remote, linked, stat):
    disk = Path(remote.disk)
    (disk / "one.md").write_text("rule\n")
    if linked:
        (disk / "AGENTS.md").symlink_to("one.md")
    else:
        (disk / "one.md").rename(disk / "AGENTS.md")
    remote.prelude = f"stat() {{ {stat}; }}; "
    assert "cannot tell which file it is" in _write(project / "AGENTS.md", "mine\n")["error"]
    assert desk.cards == [], "a target nobody could identify was put to the user"
    assert (disk / "AGENTS.md").read_text() == "rule\n"


def test_a_remote_file_that_loses_its_stat_metadata_between_two_steps_is_not_written_again(desk, project, remote):
    path, remote_file = project / "AGENTS.md", Path(remote.disk) / "AGENTS.md"
    remote_file.write_text("one\n")
    remote.prelude = f'stat() {{ ! grep -q two {remote_file} && command stat "$@"; }}; '
    assert _v4a(_update(path, "one", "two"), _update(path, "two", "three")).get("error")
    assert remote_file.read_text() == "two\n"


@pytest.mark.parametrize("grant", ["session", "always"])
def test_a_standing_grant_does_not_cover_a_version_the_user_never_saw(desk, monkeypatch, grant):
    rc = Path(os.environ["HOME"]) / ".bashrc"
    rc.write_text("alias a=1\n")
    desk.answers = [lambda: rc.write_text("alias a=2\n") and grant, "deny"]
    result = json.loads(patch_tool(path=str(rc), old_string="alias", new_string="export"))
    assert result.get("error")
    assert len(desk.cards) == 2, "the grant answered for a file that had changed since"
    assert rc.read_text() == "alias a=2\n"


def test_a_change_landing_between_two_files_of_one_patch_stops_the_rest(desk, project, monkeypatch):
    first, second = project / "a" / "AGENTS.md", project / "b" / "AGENTS.md"
    for file in (first, second):
        file.parent.mkdir()
        file.write_text("old\n")
    original = ShellFileOperations._atomic_write

    def write_then_race(self, path, content, *args, **kwargs):
        done = original(self, path, content, *args, **kwargs)
        if path == str(first):
            second.write_text("old\nraced\n")
        return done
    monkeypatch.setattr(ShellFileOperations, "_atomic_write", write_then_race)
    result = _v4a(_update(first, "old", "new"), _update(second, "old", "new"))
    assert result.get("error")
    assert second.read_text() == "old\nraced\n"


def test_an_unidentifiable_target_is_refused_rather_than_asked_about(desk, project):
    (project / "AGENTS.md").mkdir()
    assert "BLOCKED" in _write(project / "AGENTS.md", "x\n")["error"]
    assert desk.cards == []


# ── The card shows the operation that is applied ─────────────────────────

def _applied_equals_shown(card: dict, before: str, after: str) -> None:
    shown = approval_diff.render_changes([approval_diff.FileChange(card["paths"][0], before, after)])
    assert {k: card[k] for k in shown} == shown


def test_patch_forms_show_the_text_that_lands(desk, project):
    target = project / "AGENTS.md"
    before = "# Rules\r\n\r\n    keep   it short\r\nlast\r\n"
    target.write_bytes(before.encode())
    # Fuzzy whitespace match, bare-LF replacement in a CRLF file.
    result = json.loads(patch_tool(path=str(target), old_string="keep it short", new_string="keep it\nvery short"))
    assert not result.get("error"), result
    _applied_equals_shown(desk.cards[0], before, target.read_bytes().decode())

    before = target.read_bytes().decode()
    assert not _v4a(_update(target, "last", "final")).get("error")
    _applied_equals_shown(desk.cards[1], before, target.read_bytes().decode())

    before = target.read_bytes().decode()
    assert not _v4a(f"*** Delete File: {target}").get("error")
    _applied_equals_shown(desk.cards[2], before, None)
    assert (desk.cards[2]["change"], desk.cards[2]["additions"]) == ("delete", 0)
    assert desk.cards[2]["deletions"] == before.count("\n")


def test_planning_a_change_leaves_no_trace_when_it_is_denied(desk, project):
    target = project / "AGENTS.md"
    target.write_text("old\n")
    before = os.stat(target)
    desk.answers = ["deny"]
    assert _v4a(_update(target, "old", "new"), f"*** Add File: {project}/new/AGENTS.md\n+x").get("error")
    after = os.stat(target)
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert sorted(p.name for p in project.iterdir()) == ["AGENTS.md"]


def test_missing_final_newlines_keep_their_own_lines(desk, project):
    target = project / "AGENTS.md"
    assert not _rewrite(target, "before", "after").get("error")
    marker = "\\ No newline at end of file"
    assert desk.cards[0]["diff"].splitlines()[-4:] == ["-before", marker, "+after", marker]
    assert (desk.cards[0]["additions"], desk.cards[0]["deletions"]) == (1, 1)


def test_content_that_looks_like_diff_headers_is_counted_as_content(desk, project):
    target = project / "AGENTS.md"
    result = _rewrite(target, "-- old sql comment\n--- a/x\nkeep\n", "++ plus\n+++ b/x\n++i;\nkeep\n")
    assert not result.get("error"), result
    assert (desk.cards[0]["additions"], desk.cards[0]["deletions"]) == (3, 2)


def test_proposed_text_past_the_budget_is_not_rendered(desk, project, monkeypatch):
    monkeypatch.setattr(write_consent, "render_changes", lambda _c: pytest.fail("rendered an oversized proposal"))
    target = project / "AGENTS.md"
    assert not _write(target, "z" * (write_consent.MAX_PREVIEW_FILE_BYTES + 1)).get("error")
    assert "diff" not in desk.cards[0]
    target.write_text("a" * 1000)
    grown = json.loads(patch_tool(path=str(target), old_string="a", new_string="b" * 2000, replace_all=True))
    assert not grown.get("error"), grown
    assert "diff" not in desk.cards[1]


def test_a_fuzzy_replace_all_that_outgrows_the_budget_is_not_rendered(desk, project, monkeypatch):
    """No line holds old_string literally, so only the matches a fuzzy strategy finds show the real size."""
    monkeypatch.setattr(write_consent, "render_changes", lambda _c: pytest.fail("rendered an oversized replacement"))
    target = project / "AGENTS.md"
    before = "a  b\n" * 300
    target.write_text(before)
    assert before.count("a b") == 0
    grown = json.loads(patch_tool(path=str(target), old_string="a b", new_string="z" * 2048, replace_all=True))
    assert not grown.get("error"), grown
    assert "diff" not in desk.cards[0]
    assert target.stat().st_size > write_consent.MAX_PREVIEW_FILE_BYTES


def test_an_oversized_expansion_ends_the_plan_itself(project):
    target = project / "AGENTS.md"
    target.write_text("a  b\n" * 100)  # 100 matches of 256 KiB
    ops = ShellFileOperations(LocalEnvironment(cwd=str(project)), cwd=str(project))
    plan = ops.plan_replace(str(target), "a b", "z" * (256 * 1024), True, max_bytes=write_consent.MAX_PREVIEW_FILE_BYTES)
    assert "too large to preview" in plan.error


def test_local_symlink_identical_content_target_replacement_is_drift(tmp_path):
    from tools.builtin.files.native import entry_snapshot

    target = tmp_path / "real.txt"
    target.write_text("same-bytes\n")
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    before = entry_snapshot(str(link), lambda _p: None)
    assert before.error is None
    assert before.kind == "symlink"
    assert before.target_id is not None

    replacement = tmp_path / "real.new"
    replacement.write_text("same-bytes\n")
    replacement.replace(target)

    after = entry_snapshot(str(link), lambda _p: None)
    assert after.error is None
    assert after.sha256 == before.sha256
    assert after.entry_id == before.entry_id
    assert after.target_id != before.target_id
    assert after != before


@pytest.mark.parametrize("bad_ctime", ["?", "%z", "garbage", "2026-12-22", "-1", "2026-99-99 99:99:99 +9999", "2026-02-30 12:00:00 +0000", "2026-12-22 12:00:00 +1500"])
def test_remote_symlink_rejects_malformed_ctime_metadata(bad_ctime):
    from tools.builtin.files.operations import ShellFileOperations

    ops = ShellFileOperations(object())
    ops._fenced_read = lambda *_a, **_kw: (
        ["symlink", "file", f"a1ff 10 20 {bad_ctime}", "10 30", "/real.txt", "/real.txt", "vetted aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
        0,
        type("R", (), {"cwd_error": None})(),
    )
    snap = ops._shell_entry_snapshot("/link.txt", "/real.txt")
    assert snap.error is not None


@pytest.mark.parametrize("good_ctime", [
    "2026-09-05 03:06:44.980000000 -0400",
    "2026-12-22 04:53:17 +0000",
    "2026-12-22 04:53:17Z",
    "1797915792.123456789",
    "1797915792",
])
def test_remote_symlink_accepts_valid_gnu_and_bsd_ctime_metadata(good_ctime):
    from tools.builtin.files.operations import ShellFileOperations

    ops = ShellFileOperations(object())
    ops._fenced_read = lambda *_a, **_kw: (
        ["symlink", "file", f"a1ff 10 20 {good_ctime}", "10 30", "/real.txt", "/real.txt", "vetted aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
        0,
        type("R", (), {"cwd_error": None})(),
    )
    snap = ops._shell_entry_snapshot("/link.txt", "/real.txt")
    assert snap.error is None
    assert snap.target_id == ("10", "30")
