"""execute_code state across terminal folder changes, and the notice when state is lost,
through real tool dispatch."""

import json
import os
import shlex
import shutil
import signal

import psutil
import pytest

from model_tools import handle_function_call
from tests.tools._child_env_fixtures import child_env, project_python  # fixtures, taken by name
from tests.tools.test_execute_code_deleted_cwd import _own_terminal_environments  # autouse
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.usefixtures("child_env")]

_LOST = "earlier execute_code calls is gone"


@pytest.fixture
def config(monkeypatch):
    """The live code_execution config; tests change it in place."""
    values = {"mode": "project", "timeout": 30}
    monkeypatch.setattr("tools.code_execution_tool._load_config", lambda: values)
    return values


def _cell(code, chat="chat-a", **args):
    return json.loads(handle_function_call("execute_code", {"code": code, **args}, task_id=chat, session_id=chat))


def _cd(directory, chat="chat-a"):
    directory.mkdir(exist_ok=True)
    moved = json.loads(handle_function_call(
        "terminal", {"command": f"cd {shlex.quote(str(directory))}"}, task_id=chat, session_id=chat))
    assert moved["exit_code"] == 0, moved


def _cwd(chat="chat-a"):
    result = _cell("import os; print(os.getcwd())", chat)
    assert result["status"] == "success", result
    return result["output"].strip()


def test_a_variable_survives_a_terminal_cd(config, tmp_path):
    _cd(tmp_path / "one")
    _cell("rows = [1, 2, 3]")
    _cd(tmp_path / "two")
    result = _cell("print(sum(rows))")
    assert result["status"] == "success", result
    assert result["output"].strip() == "6"
    assert "warning" not in result


def test_the_kernel_follows_the_terminal_but_keeps_a_cells_own_chdir(config, tmp_path):
    one, two, own = tmp_path / "one", tmp_path / "two", tmp_path / "own"
    own.mkdir()
    _cd(one)
    _cell("kept = 7")
    assert os.path.samefile(_cwd(), one)
    _cell(f"os.chdir({str(own)!r})")
    assert os.path.samefile(_cwd(), own)  # the terminal has not moved

    _cd(two)
    result = _cell("print(kept, os.getcwd())")
    assert result["status"] == "success", result
    kept, cwd = result["output"].split()
    assert kept == "7"
    assert os.path.samefile(cwd, two)


def test_a_deleted_folder_keeps_the_state_and_still_gives_the_notice(config, tmp_path):
    gone = tmp_path / "gone-dir"
    _cd(gone)
    _cell("kept = 7")
    shutil.rmtree(gone)
    result = _cell("import os; print(kept, os.getcwd())")
    assert result["status"] == "success", result
    kept, cwd = result["output"].split()
    assert kept == "7"
    assert os.path.samefile(cwd, tmp_path)  # TERMINAL_CWD, the next rung
    assert "gone-dir" in result["cwd_fallback"]
    assert f"ran in {cwd} instead" in result["cwd_fallback"]


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root enters any folder")
def test_a_cell_never_runs_in_the_old_folder_when_the_new_one_cannot_be_entered(config, tmp_path):
    locked = tmp_path / "locked"
    _cd(tmp_path / "one")
    _cell("kept = 7")
    _cd(locked)
    locked.chmod(0)
    try:
        for _ in range(2):
            refused = _cell("kept = 'ran'")
            assert refused["status"] == "error", refused
            assert "PermissionError" in refused["error"]
    finally:
        locked.chmod(0o700)
    result = _cell("import os; print(kept, os.getcwd())")
    kept, cwd = result["output"].split()
    assert kept == "7"
    assert os.path.samefile(cwd, locked)


def _helper(directory):
    directory.mkdir()
    (directory / "helper.py").write_text(f"WHERE = {directory.name!r}")
    return directory


@pytest.mark.parametrize("through_subfolder", [False, True])
def test_a_module_kept_from_the_old_folder_is_named_once_and_the_advice_works(config, tmp_path, through_subfolder):
    one, two = _helper(tmp_path / "one"), _helper(tmp_path / "two")
    _cd(tmp_path)  # a chat often starts above both folders
    _cell("pass")
    _cd(one)
    use = "import sys, os; sys.path.insert(0, os.getcwd()); import helper; print(helper.WHERE)"
    assert _cell(use)["output"].strip() == "one"
    if through_subfolder:
        _cd(one / "sub")
        assert "warning" not in _cell("pass")

    _cd(two)
    moved = _cell(use)
    assert moved["output"].strip() == "one"
    assert str(one) in moved["warning"] and "helper" in moved["warning"]
    assert "hermes_tools" not in moved["warning"]
    assert "warning" not in _cell("pass")
    # The advice, as written: the new folder is first on sys.path, then reload.
    assert "sys.path" in moved["warning"] and "importlib.reload" in moved["warning"]
    assert _cell("import importlib; importlib.reload(helper); print(helper.WHERE)")["output"].strip() == "two"
    assert "reset=true" in moved["warning"]
    assert _cell(use, reset=True)["output"].strip() == "two"


def test_moving_within_one_project_gives_no_warning(config, tmp_path):
    project = _helper(tmp_path / "project")
    _cd(project)
    _cell("import sys, os; sys.path.insert(0, os.getcwd()); import helper")
    for folder in (project / "sub", project):
        _cd(folder)
        result = _cell("print(helper.WHERE)")
        assert result["output"].strip() == "project"
        assert "warning" not in result


def test_a_relative_terminal_cwd_works_on_every_cell(config, tmp_path, monkeypatch):
    (tmp_path / "relative").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TERMINAL_CWD", "relative")
    for _ in range(2):
        assert os.path.samefile(_cwd(), tmp_path / "relative")


def test_two_chats_in_one_folder_never_share_state(config, tmp_path):
    for chat in ("chat-a", "chat-b"):
        _cd(tmp_path / f"{chat}-start", chat)
        _cell(f"owner = {chat!r}", chat)
        _cd(tmp_path / "shared", chat)
    for chat in ("chat-a", "chat-b"):
        assert _cell("print(owner)", chat)["output"].strip() == chat


@pytest.mark.usefixtures("project_python")
def test_another_interpreter_still_gets_its_own_state(config, tmp_path, monkeypatch):
    project_venv = tmp_path / "project-venv"
    _cell("which = 'hermes'")
    monkeypatch.setenv("VIRTUAL_ENV", str(project_venv))
    other = _cell("import sys; print(sys.prefix, 'which' in globals())")
    prefix, shared = other["output"].split()
    assert os.path.samefile(prefix, project_venv)
    assert shared == "False"
    monkeypatch.delenv("VIRTUAL_ENV")
    assert _cell("print(which)")["output"].strip() == "hermes"


def test_the_chat_whose_kernel_was_evicted_is_told_once(config):
    config["max_session_kernels"] = 4
    _cell("rows = 1")
    for index in range(4):
        assert "warning" not in _cell("rows = 2", f"other-{index}")
    told = _cell("print(rows)")
    assert "NameError" in told["error"]
    assert _LOST in told["warning"]
    assert "make room" in told["warning"]
    assert "warning" not in _cell("rows = 3")


def _kill_between_cells(config):
    kernel = psutil.Process(int(_cell("import os; print(os.getpid())")["output"]))
    kernel.send_signal(signal.SIGKILL)
    wait_until(lambda: not kernel.is_running() or kernel.status() == psutil.STATUS_ZOMBIE, what="kernel died")


def _time_out(config):
    config["timeout"] = 1
    assert _cell("import time; time.sleep(60)")["status"] == "timeout"
    config["timeout"] = 30


def _go_idle(config):
    from tools.code_kernel import _KERNELS, _reap_once
    config["kernel_idle_timeout"] = 1
    wait_until(lambda: (_reap_once(), not _KERNELS)[1], what="idle kernel reaped")


@pytest.mark.parametrize("lose, reason", [
    (_kill_between_cells, "process died"),
    (lambda config: _cell("import os; os._exit(3)"), "process died"),
    (_time_out, "timed out"),
    (lambda config: _cell("import sys; sys.exit(0)"), "sys.exit"),
    (_go_idle, "idle"),
], ids=["killed", "crashed", "timeout", "exit", "idle"])
def test_the_reply_after_a_loss_says_so(config, lose, reason):
    _cell("rows = 1")
    lose(config)
    told = _cell("print('rows' in globals())")
    assert told["output"].strip() == "False"
    assert _LOST in told["warning"]
    assert reason in told["warning"]


def test_asked_for_resets_are_not_reported_as_losses(config):
    from approval.gate import clear_session
    config["max_session_kernels"] = 1
    _cell("rows = 1")
    _cell("pass", "chat-b")  # evicts chat-a
    assert "warning" not in _cell("pass", reset=True)
    _cell("pass", "chat-b")
    clear_session("chat-a")  # /new
    assert "warning" not in _cell("pass")
