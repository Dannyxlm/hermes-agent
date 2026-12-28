"""scripts/upstream_gate.py: which tests an upstream update has to run, and when it is red."""
import base64
import gzip
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import upstream_gate as gate

CORE = "LIMIT = 1\n\ndef ours():\n    return 1\n\ndef theirs():\n    return 1\n\nclass Store:\n    def fold_rows(self):\n        return 1\n\n    def close(self):\n        return 1\n"
TESTS = {
    "imports_changed": "from pkg.core import ours\n",
    "patches_changed": "def test(monkeypatch):\n    monkeypatch.setattr('pkg.core.ours', None)\n",
    "reads_through_alias": "import pkg.core as c\n\ndef test():\n    c.LIMIT\n",
    "calls_changed_method": "from pkg.core import Store\n\ndef test():\n    Store().fold_rows()\n",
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
          .replace("close(self):\n        return 1", "close(self):\n        return 2"))
    write("tests/test_fork_own.py", "def test():\n    pass\n")
    commit()
    own, covering = gate.select(base)
    assert own == ["tests/test_fork_own.py"]
    assert {Path(name).stem.removeprefix("test_") for name in covering} == {
        "imports_changed", "patches_changed", "reads_through_alias", "calls_changed_method"}


def test_only_a_failure_outside_the_list_is_new():
    rows = {"a": ["failed", "old"], "b": ["failed", "boom"], "c": ["passed", ""], "d": ["skipped", ""], "e": ["passed", ""]}
    known = {"a": "", "c": "", "d": "", "e": "unstable, 1 of 3 runs", "gone": ""}
    assert gate.verdict(rows, known) == ({"b": "boom"}, ["c"])


@pytest.mark.parametrize("outcome, lost, code", [("passed", False, 0), ("failed", False, 1), ("passed", True, 2)])
def test_exit_code(repo, monkeypatch, tmp_path, capsys, outcome, lost, code):
    commit, write = repo
    base = commit()
    write("tests/test_fork_own.py", "def test():\n    pass\n")
    write(gate.KNOWN, json.dumps({"base": base, "known": {"tests/test_old.py::test": "known"}}))
    head = commit()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/x", head], cwd=tmp_path, check=True)
    rows = {"tests/test_fork_own.py::test": [outcome, "boom"], "tests/test_old.py::test": ["failed", "known"]}
    monkeypatch.setattr(gate, "run_part", lambda *a: None if lost else {"rows": rows, "seconds": 1, "workers": "1", "host": "boat"})
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--out", str(tmp_path / "out")])
    assert gate.main() == code
    assert ("test_fork_own.py::test" in capsys.readouterr().out) == (code == 1)


def test_an_unpushed_commit_is_refused(repo, monkeypatch, tmp_path):
    commit, _ = repo
    base = commit()
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--base", base, "--out", str(tmp_path / "out")])
    with pytest.raises(SystemExit):
        gate.main()


def test_a_part_waits_for_a_machine_and_a_finished_one_is_kept(monkeypatch, tmp_path):
    outputs = iter(["compute-run: job did not start\n", "lost\n"] + ["compute-run: job did not start\n"] * 3 + ["noise\n" + _report({"t": ["passed", ""]})])
    starts, waits = [], []
    real = gate.run

    def run(command, **kwargs):
        if command[0] != "compute-run":
            return real(command, **kwargs)
        starts.append(command)
        return next(outputs)

    monkeypatch.setattr(gate, "run", run)
    monkeypatch.setattr(gate, "time", SimpleNamespace(time=time.time, sleep=waits.append))
    saved = tmp_path / "part.json"
    for _ in range(2):
        assert gate.run_part(["tests/test_a.py"], "ref", saved, ["boat", "colab"])["rows"] == {"t": ["passed", ""]}
    assert [command[2] for command in starts] == ["boat", "colab"] * 3
    assert waits == [120, 120]  # only after every kind of machine was tried


def test_a_part_lost_twice_is_no_result(monkeypatch, tmp_path):
    real = gate.run
    monkeypatch.setattr(gate, "run", lambda command, **kwargs: "lost\n" if command[0] == "compute-run" else real(command, **kwargs))
    monkeypatch.setattr(gate, "time", SimpleNamespace(time=time.time, sleep=lambda seconds: None))
    assert gate.run_part(["tests/test_a.py"], "ref", tmp_path / "part.json", ["boat"]) is None


def _report(rows):
    packed = base64.b64encode(gzip.compress(json.dumps({"rows": rows}).encode())).decode()
    return f"RESULT {packed[:20]}\nRESULT {packed[20:]}\nRESULT-END\n"


def test_a_file_that_was_killed_is_a_failure():
    log = "[ 10.0% | 1/2 | ✓1 | ✗1] ✗ tests/test_slow.py (300.0s)\n[ 20.0% | 1/2 | ✓1 | ✗2] ✗ tests/test_red.py (1✗, 1.0s)\n[ 30.0% | 1/2] ✓ tests/test_ok.py (1✓, 1.0s)\n"
    assert list(gate.unfinished(log, {"tests/test_red.py::test": ["failed", ""]})) == ["tests/test_slow.py"]


def test_record_writes_todays_failures_and_keeps_the_unstable(repo, monkeypatch, tmp_path):
    commit, write = repo
    base = commit()
    write("tests/test_a.py", "def test():\n    pass\n")
    write(gate.KNOWN, json.dumps({"base": base, "known": {"shaky": "unstable", "fixed": "x", "still": "reason", "gone": "unstable"}}))
    head = commit()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/x", head], cwd=tmp_path, check=True)
    rows = {"shaky": ["passed", ""], "fixed": ["passed", ""], "still": ["failed", "other"], "new": ["failed", "boom in\n  /var/tmp/run-1/x"]}
    monkeypatch.setattr(gate, "run_part", lambda *a: {"rows": rows, "seconds": 1, "workers": "1", "host": "boat"})
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--record", "--out", str(tmp_path / "out")])
    assert gate.main() == 0
    assert json.loads((tmp_path / gate.KNOWN).read_text()) == {
        "base": base, "commit": head, "known": {"new": "boom in TEMP", "shaky": "unstable", "still": "reason"}}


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
        return {"rows": second if "again" in saved.name else first, "seconds": 1, "workers": "1", "host": "boat"}

    monkeypatch.setattr(gate, "run_part", run_part)
    monkeypatch.setattr("sys.argv", ["upstream_gate.py", "--base", base, "--out", str(tmp_path / "out")])
    assert gate.main() == 0
    assert "tests/test_a.py::test" in capsys.readouterr().out and asked[1] == ["tests/test_a.py", "tests/test_b.py"]
    second["tests/test_a.py::test"] = ["failed", "again"]
    assert gate.main() == 1


def test_a_file_that_hangs_twice_has_not_passed():
    assert not gate.passed_again("tests/test_b.py", {"tests/test_b.py::test": ["passed", ""], "tests/test_b.py": ["failed", ""]})
    assert not gate.passed_again("tests/test_b.py", {})
