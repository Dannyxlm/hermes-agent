"""scripts/upstream_gate.py: which tests an upstream update has to run, and when it is red."""
import base64
import gzip
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import upstream_gate as gate

CORE = "LIMIT = 1\n\ndef ours():\n    return 1\n\ndef theirs():\n    return 1\n\nclass Store:\n    def fold_rows(self):\n        return 1\n\n    def close(self):\n        return 1\n"
CORE += "\nclass Queue:\n    def __init__(self):\n        self.size = 1\n\nclass Row:\n    width: int = 1\n"
TESTS = {
    "imports_changed": "from pkg.core import ours\n",
    "patches_changed": "def test(monkeypatch):\n    monkeypatch.setattr('pkg.core.ours', None)\n",
    "reads_through_alias": "import pkg.core as c\n\ndef test():\n    c.LIMIT\n",
    "calls_changed_method": "from pkg.core import Store\n\ndef test():\n    Store().fold_rows()\n",
    "builds_changed_class": "from pkg.core import Queue\n",
    "builds_changed_record": "from pkg.core import Row\n",
    "uses_untouched_code": "from pkg.core import theirs\n",
    "only_mentions_the_module": "import pkg.core\n",
    "same_name_elsewhere": "from pkg.other import ours\n",
    "shared_method_name": "from pkg.core import Store\n\ndef test():\n    Store().close()\n",
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "REPO", tmp_path)

    def commit():
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=tmp_path, check=True)
        return gate.git("rev-parse", "HEAD").strip()

    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    write("pkg/core.py", CORE)
    write("pkg/other.py", "def ours():\n    return 1\n" + "".join(f"\nclass C{i}:\n    def close(self):\n        return {i}\n" for i in range(4)))
    for i in range(4):
        write(f"pkg/more{i}.py", "class C:\n    def close(self):\n        return 1\n")
    for name, text in TESTS.items():
        write(f"tests/test_{name}.py", text)
    write("tests/e2e/test_needs_services.py", TESTS["imports_changed"])
    return commit, write


def test_runs_fork_tests_and_tests_of_changed_code_only(repo):
    commit, write = repo
    base = commit()
    write("pkg/core.py", CORE.replace("LIMIT = 1", "LIMIT = 2").replace("def ours():\n    return 1", "def ours():\n    return 2")
          .replace("fold_rows(self):\n        return 1", "fold_rows(self):\n        return 2")
          .replace("close(self):\n        return 1", "close(self):\n        return 2")
          .replace("size = 1", "size = 2").replace("width: int = 1", "width: int = 2"))
    write("tests/test_fork_own.py", "def test():\n    pass\n")
    commit()
    own, covering = gate.select(base)
    assert own == ["tests/test_fork_own.py"]
    assert {Path(name).stem.removeprefix("test_") for name in covering} == {
        "imports_changed", "patches_changed", "reads_through_alias", "calls_changed_method",
        "builds_changed_class", "builds_changed_record"}


def test_prompt_and_language_tests_run_for_inputs_that_are_not_python(repo, capsys, monkeypatch):
    commit, write = repo
    write("tests/ci/test_prompt_surface.py", "def test():\n    pass\n")
    write("tests/agent/test_words.py", "from agent import i18n\n")
    write("tests/conftest.py", "")
    base = commit()
    write("tests/test_fork_own.py", "def test():\n    pass\n")
    commit()
    assert list(gate.select(base)[1]) == ["tests/ci/test_prompt_surface.py"]
    write("locales/de.yaml", "a: b\n")
    write("tests/conftest.py", "import os\n")
    commit()
    assert list(gate.select(base)[1]) == ["tests/agent/test_words.py", "tests/ci/test_prompt_surface.py"]
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--base", base, "--list"])
    assert gate.main() == 0
    assert "1 changed test support files" in (out := capsys.readouterr().out) and "tests/conftest.py" in out


def test_only_a_failure_outside_the_list_is_new():
    rows = {"a": ["failed", "old"], "b": ["failed", "boom"], "c": ["passed", ""], "d": ["skipped", ""], "e": ["passed", ""]}
    known = {"a": "", "c": "", "d": "", "e": "unstable, 1 of 3 runs", "gone": ""}
    assert gate.verdict(rows, known) == ({"b": "boom"}, ["c"])


def test_a_listed_hang_does_not_excuse_a_file_that_no_longer_loads():
    known = {"tests/test_a.py": gate.UNFINISHED, "tests/test_b.py": f"{gate.NOT_LOADED}: ImportError"}
    broken = ["failed", f"{gate.NOT_LOADED}: ImportError"]
    assert f'"{gate.NOT_LOADED}: "' in gate._RECORDER
    assert list(gate.verdict({"tests/test_a.py": broken, "tests/test_b.py": broken}, known)[0]) == ["tests/test_a.py"]
    assert gate.verdict({"tests/test_a.py": ["failed", gate.UNFINISHED]}, known)[0] == {}


def test_green_names_listed_files_that_never_finish_and_another_commit_starts_over(repo, monkeypatch, tmp_path, capsys):
    commit, write = repo
    base = commit()
    name = "tests/test_fork_own.py"
    write(name, "def test():\n    pass\n")
    write(gate.KNOWN, json.dumps({"base": base, "known": {name: gate.UNFINISHED}}))
    saved = []
    report = {"rows": {name: ["failed", gate.UNFINISHED]}, "files": {name: 600.0}, "seconds": 1, "workers": "1", "host": "boat"}
    monkeypatch.setattr(gate, "run_part", lambda files, ref, at, hosts: saved.append(at) or report)
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--out", str(tmp_path / "out")])
    for change in ("a = 1\n", "a = 2\n"):
        write("later.py", change)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/x", commit()], cwd=tmp_path, check=True)
        assert gate.main() == 0
        assert "NOT every test in them ran" in (out := capsys.readouterr().out) and name in out
    assert saved[0] != saved[1]


@pytest.mark.parametrize("outcome, lost, code", [("passed", False, 0), ("failed", False, 1), ("passed", True, 2)])
def test_exit_code(repo, monkeypatch, tmp_path, capsys, outcome, lost, code):
    commit, write = repo
    base = commit()
    write("tests/test_fork_own.py", "def test():\n    pass\n")
    write(gate.KNOWN, json.dumps({"base": base, "known": {"tests/test_old.py::test": "known"}}))
    head = commit()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/x", head], cwd=tmp_path, check=True)
    rows = {"tests/test_fork_own.py::test": [outcome, "boom"], "tests/test_old.py::test": ["failed", "known"]}
    monkeypatch.setattr(gate, "run_part", lambda *a: None if lost else {"rows": rows, "files": {"tests/test_a.py": 40.2, "tests/test_b.py": 1.0}, "seconds": 1, "workers": "1", "host": "boat"})
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--out", str(tmp_path / "out")])
    assert gate.main() == code
    assert ("test_fork_own.py::test" in capsys.readouterr().out) == (code == 1)


def test_an_unpushed_commit_is_refused(repo, monkeypatch, tmp_path):
    commit, _ = repo
    base = commit()
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--base", base, "--out", str(tmp_path / "out")])
    (tmp_path / "tests/test_fork_own.py").write_text("def test():\n    pass\n")
    commit()
    monkeypatch.setattr(gate, "run_part", lambda *a: pytest.fail("started a machine"))
    assert gate.main() == 2


def test_no_selected_file_is_not_green(repo, monkeypatch, tmp_path):
    commit, _ = repo
    base = commit()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/x", base], cwd=tmp_path, check=True)
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--base", base, "--out", str(tmp_path / "out")])
    assert gate.main() == 2


def _report(rows, files=("tests/test_a.py",), status=0):
    report = {"rows": rows, "files": dict.fromkeys(files, 1.0), "exit": status, "tail": "the last lines"}
    packed = base64.b64encode(gzip.compress(json.dumps(report).encode())).decode()
    return f"{gate.STARTED}\nRESULT {packed[:20]}\nRESULT {packed[20:]}\nRESULT-END\n"


@pytest.fixture
def machines(monkeypatch):
    """Give compute-run's answers in order; returns the hosts asked and the waits."""
    starts, waits, real = [], [], gate.attempt

    def answer(*outputs):
        left = iter(outputs)

        def attempt(command, **kwargs):
            if Path(command[0]).name != "compute-run":
                return real(command, **kwargs)
            starts.append((command[2], kwargs["cwd"]))
            return next(left)

        monkeypatch.setattr(gate, "attempt", attempt)
        return starts, waits

    monkeypatch.setattr(gate, "time", SimpleNamespace(time=time.time, sleep=waits.append))
    return answer


BUSY = (75, "compute-run: job did not start\n")
LOST = (1, f"{gate.STARTED}\nconnection closed\n")
GOOD = (0, _report({"tests/test_a.py::test": ["passed", ""]}))


def test_a_part_waits_for_a_machine_and_a_finished_one_is_kept(machines, tmp_path):
    starts, waits = machines(BUSY, LOST, *[BUSY] * 3, GOOD)
    for _ in range(2):
        assert gate.run_part(["tests/test_a.py"], "ref", tmp_path / "part.json", ["boat", "colab"])["rows"] == {"tests/test_a.py::test": ["passed", ""]}
    assert [host for host, _ in starts] == ["boat", "colab"] * 3
    assert waits == [120, 120]  # only after every kind of machine was tried


def test_a_refused_start_is_not_a_lost_machine(machines, tmp_path):
    refused = (1, "too many starts, try again later\n")
    machines(refused, LOST, refused, GOOD)
    assert gate.run_part(["tests/test_a.py"], "ref", tmp_path / "part.json", ["boat"])


@pytest.mark.parametrize("bad", [
    LOST,
    (1, _report({"tests/test_a.py::test": ["passed", ""]}, status=137)),  # the runner died
    (0, _report({"tests/test_a.py::test": ["passed", ""]}, files=())),  # a file without a result
    (0, GOOD[1].replace("RESULT ", "RESULT x", 1)),
    (0, f"{gate.STARTED}\nRESULT H4sI\nRESULT-END\n"),
])
def test_a_part_without_a_whole_result_twice_is_no_result(machines, tmp_path, bad):
    machines(bad, bad)
    assert gate.run_part(["tests/test_a.py"], "ref", tmp_path / "part.json", ["boat"]) is None
    assert not (tmp_path / "part.json").exists()


def test_a_hermes_shell_can_start_a_part(machines, monkeypatch, tmp_path):
    inside = tmp_path / ".hermes/t"
    inside.mkdir(parents=True)
    monkeypatch.setattr("tempfile.tempdir", str(inside))
    starts, _ = machines(GOOD)
    assert gate.run_part(["tests/test_a.py"], "ref", tmp_path / "out/part.json", ["boat"])
    assert ".hermes" not in starts[0][1].parts  # compute-run refuses to copy anything from there


def test_only_linux_machines_that_do_not_serve_hermes(monkeypatch):
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--hosts", "boat,ava"])
    with pytest.raises(SystemExit):
        gate.main()


def test_a_kill_lets_the_borrowed_machine_go(tmp_path):
    """compute-run gives its machine back on SIGTERM only."""
    (tmp_path / "compute-run").write_text(
        "#!/bin/sh\ntrap 'echo released > released; exit 130' TERM\necho up > started\nwhile :; do sleep 0.05; done\n")
    code = ("import signal; from pathlib import Path; from scripts import upstream_gate as gate\n"
            "signal.signal(signal.SIGTERM, gate.interrupted)\n"
            f"gate.attempt(['sh', 'compute-run'], cwd=Path({str(tmp_path)!r}))")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=Path(gate.__file__).parents[1])
    end = time.monotonic() + 30
    while not (tmp_path / "started").exists() and time.monotonic() < end:
        time.sleep(0.02)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=30) == 128 + signal.SIGTERM
    assert (tmp_path / "released").exists()


def test_a_file_that_was_killed_is_a_failure_whatever_its_tests_say():
    names = ["slow", "red", "ok", "hung", "crashed", "left_early"]
    log = "".join(f"[ 10.0% | 1/2 | ✓1 | ✗1] {'✓' if name in ('ok', 'left_early') else '✗'} tests/test_{name}.py (1✗, 1.0s)\n" for name in names)
    log += "\n=== Failure output ===\n\n--- tests/test_red.py ---\n1 failed\n\n--- tests/test_hung.py ---\n(300s exceeded; process tree SIGKILL'd)\n1 failed\n"
    log += "\n--- tests/test_crashed.py ---\n1 failed\n(pytest child exit status 134)\n\n=== 4 files with failures ===\n"
    rows = {f"tests/test_{name}.py::test": ["failed", "known"] for name in ("red", "hung", "crashed")}
    ended = {f"tests/test_{name}.py" for name in names} - {"tests/test_left_early.py"}
    assert list(gate.unfinished(log, rows, ended)) == [f"tests/test_{name}.py" for name in ("crashed", "hung", "left_early", "slow")]


@pytest.mark.parametrize("body, ended", [
    ("pass", True),
    ("os._exit(0)", False),  # a green exit status, and the second test never ran
    ("os.fork() or sys.exit(0)\n    os.kill(os.getpid(), 9)", False),  # a child does not answer for its parent
])
def test_the_recorder_tells_a_finished_file_from_one_that_left(tmp_path, body, ended):
    (tmp_path / "upstream_gate_recorder.py").write_text(f"RESULTS = {str(tmp_path / 'out')!r}\n{gate._RECORDER}")
    (tmp_path / "plug").mkdir()  # a plugin can have its own pytest root
    (tmp_path / "plug/test_x.py").write_text(f"import os, sys\n\ndef test_first():\n    assert 0\n\ndef test_leaves():\n    {body}\n\ndef test_last():\n    pass\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST")} | {"PYTHONPATH": str(tmp_path)}
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "upstream_gate_recorder", "--rootdir", str(tmp_path / "plug"), "plug/test_x.py"],
                   cwd=tmp_path, env=env, check=False, timeout=60, capture_output=True)
    rows = [json.loads(line) for line in (tmp_path / "out").read_text().splitlines()]
    assert ["plug/test_x.py::test_first", "failed"] == rows[0][:2]
    assert (["plug/test_x.py", "ended", ""] in rows) == ended


def test_record_writes_todays_failures_and_keeps_the_unstable(repo, monkeypatch, tmp_path):
    commit, write = repo
    base = commit()
    write("tests/test_a.py", "def test():\n    pass\n")
    write(gate.KNOWN, json.dumps({"base": base, "known": {
        "tests/test_a.py::shaky": "unstable", "fixed": "x", "still": "reason", "tests/test_gone.py::t": "unstable", "tests/test_a.py": "unstable"}}))
    head = commit()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/x", head], cwd=tmp_path, check=True)
    rows = {"tests/test_a.py::shaky": ["passed", ""], "fixed": ["passed", ""], "still": ["failed", "other"], "new": ["failed", "boom in\n  /var/tmp/run-1/x"]}
    monkeypatch.setattr(gate, "run_part", lambda *a: {"rows": rows, "files": {"tests/test_a.py": 40.2, "tests/test_b.py": 1.0}, "seconds": 1, "workers": "1", "host": "boat"})
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--record", "--out", str(tmp_path / "out")])
    assert gate.main() == 0
    assert json.loads((tmp_path / gate.KNOWN).read_text()) == {
        "base": base, "commit": head, "known": {"new": "boom in TEMP", "still": "reason", "tests/test_a.py::shaky": "unstable"},
        "slow": {"tests/test_a.py": 40}}


def test_a_failure_that_does_not_repeat_is_named_but_not_red(repo, monkeypatch, tmp_path, capsys):
    commit, write = repo
    base = commit()
    write("tests/test_a.py", "def test():\n    pass\n")
    write("tests/test_b.py", "def test():\n    pass\n")
    head = commit()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/x", head], cwd=tmp_path, check=True)
    first = {"tests/test_a.py::test": ["failed", "once"], "tests/test_b.py": ["failed", "the file did not finish"]}
    second = {"tests/test_a.py::test": ["passed", ""], "tests/test_b.py::test": ["passed", ""]}
    asked = []

    def run_part(files, ref, saved, hosts):
        asked.append(files)
        return {"rows": second if "again" in saved.name else first, "files": {}, "seconds": 1, "workers": "1", "host": "boat"}

    monkeypatch.setattr(gate, "run_part", run_part)
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--base", base, "--out", str(tmp_path / "out")])
    assert gate.main() == 0
    assert "tests/test_a.py::test" in capsys.readouterr().out and asked[1] == ["tests/test_a.py", "tests/test_b.py"]
    second["tests/test_a.py::test"] = ["failed", "again"]
    assert gate.main() == 1


@pytest.mark.parametrize("second, new", [
    ({"a.py::one": ["passed", ""], "a.py::two": ["passed", ""]}, []),
    ({"a.py::one": ["passed", ""], "a.py::two": ["failed", "boom"]}, ["a.py::two"]),  # another test than the first time
    ({"a.py::one": ["passed", ""], "a.py::listed": ["failed", ""]}, []),
    ({"a.py::one": ["passed", ""], "a.py": ["failed", "the file did not finish"]}, ["a.py"]),
    ({"a.py::two": ["passed", ""]}, ["a.py::one"]),  # no pass, no pardon
])
def test_the_second_run_pardons_only_what_passed(second, new):
    assert list(gate.settle({"a.py::one": "boom"}, second, {"a.py::listed": "known"})[0]) == new


def test_a_file_that_hung_once_must_end_the_second_time():
    hung = {"a.py": "the file did not finish"}
    assert gate.settle(hung, {"a.py::one": ["passed", ""]}, {}) == ({}, hung)
    assert list(gate.settle(hung, {"a.py::one": ["passed", ""], "a.py": ["failed", "x"]}, {})[0]) == ["a.py"]
    assert list(gate.settle(hung, {}, {})[0]) == ["a.py"]


def test_slow_files_are_spread_over_the_parts():
    slow = {"a": 100, "b": 90, "c": 60, "d": 50}
    parts = gate.share_out(list("xyabcdz"), 2, slow)
    assert sorted("".join(name for part in parts for name in part)) == sorted("abcdxyz")
    assert [[name for name in part if name in slow] for part in parts] == [["a", "d"], ["b", "c"]]
