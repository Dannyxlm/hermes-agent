"""Local bash reads its script from an inherited fd, so ``pkill -f`` in a command cannot match, and
kill, the shell that is running it."""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import uuid

import pytest

from terminal_backends import process_registry as registry_module
from terminal_backends import process_registry_ownership
from terminal_backends import shell_launch as launch_module
from terminal_backends.local import LocalEnvironment
from terminal_backends.shell_launch import shell_launch
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux", "macos")

_BASH = shutil.which("bash") or "/bin/bash"
_POSIX_SH = [shell for shell in (shutil.which("sh"), shutil.which("dash")) if shell]


@pytest.fixture(name="registry")
def _registry(monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", _BASH)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(registry_module, "_checkpoint_path", lambda: tmp_path / "processes.json")
    return registry_module.ProcessRegistry()


@pytest.fixture(name="local_env")
def _local_env(tmp_path):
    env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    yield env
    env.cleanup()


@pytest.fixture(name="target")
def _target():
    """A process whose argv holds a unique token: the thing ``pkill -f`` is after."""
    token = f"hermes-pkill-{uuid.uuid4().hex}"
    proc = subprocess.Popen([sys.executable, "-c", "import time; print(flush=True); time.sleep(300)", token],
                            stdout=subprocess.PIPE)
    proc.stdout.readline()  # it has exec'd: its argv is the one above
    yield token, proc
    proc.kill()
    proc.wait(timeout=10)
    proc.stdout.close()


def _run(script, *, flags=("-c",), shell=_BASH, **kwargs):
    with shell_launch(shell, flags, script) as launch:
        return subprocess.run(launch.argv, pass_fds=launch.pass_fds, capture_output=True, timeout=30, check=False, **kwargs)


def _run_c(script, **kwargs):
    return subprocess.run([_BASH, "-c", script], capture_output=True, timeout=30, check=False, **kwargs)


# --- pkill -f through every launcher -------------------------------------------------------------

@pytest.mark.parametrize("sig", ["TERM", "KILL"])
def test_pkill_in_a_foreground_command_spares_its_own_shell(local_env, target, sig):
    token, proc = target
    result = local_env.execute(f"pkill -{sig} -f {token}; echo pkill=$?")
    assert (result["returncode"], result["output"].strip()) == (0, "pkill=0"), result
    assert proc.wait(timeout=10) == -signal.Signals[f"SIG{sig}"]


@pytest.mark.parametrize("sig", ["TERM", "KILL"])
@pytest.mark.parametrize("launcher", ["owned", "popen", "pty"])
def test_pkill_in_a_background_job_spares_its_own_shell(registry, target, monkeypatch, launcher, sig):
    """KILL is the case that used to fail here: these shells are interactive, and bash -i ignores TERM."""
    token, proc = target
    monkeypatch.setattr(registry, "_owns_job", lambda persist: launcher == "owned")
    owned = []
    real_spawn_owned = process_registry_ownership.spawn_owned
    monkeypatch.setattr(process_registry_ownership, "spawn_owned",
                        lambda *a, **k: owned.append(1) or real_spawn_owned(*a, **k))
    session = registry.spawn_local(f"pkill -{sig} -f {token}; echo pkill=$?", use_pty=launcher == "pty")
    assert not session.pty_fallback
    assert bool(owned) == (launcher == "owned") and (session._pty is not None) == (launcher == "pty")
    wait_until(lambda: session.exited, timeout=30)
    assert session.exit_code == 0, session.output_buffer
    assert "pkill=0" in session.output_buffer
    assert proc.wait(timeout=10) == -signal.Signals[f"SIG{sig}"]


@pytest.mark.parametrize("use_pty", [False, True])
def test_a_background_script_larger_than_one_argument_runs(registry, use_pty):
    session = registry.spawn_local("x='" + "y" * 240_000 + "'\necho len=${#x}", use_pty=use_pty)
    wait_until(lambda: session.exited, timeout=30)
    assert not session.pty_fallback
    assert session.exit_code == 0 and "len=240000" in session.output_buffer


def test_a_foreground_script_larger_than_one_argument_runs(local_env):
    result = local_env.execute("x='" + "y" * 240_000 + "'\necho len=${#x}")
    assert (result["returncode"], result["output"].strip()) == (0, "len=240000")


# --- parity with ``bash -c`` ---------------------------------------------------------------------

@pytest.mark.parametrize("script", [
    pytest.param('echo "$0" "$#"', id="dollar-zero"),
    pytest.param("echo $LINENO\n\necho $LINENO\nf() { echo $LINENO; }\nf", id="lineno"),
    pytest.param('echo "${#BASH_SOURCE[@]}" "${BASH_SOURCE[0]-none}"', id="bash-source"),
    pytest.param("return 3\necho after=$?", id="top-level-return"),
    pytest.param("set -u\necho before\necho $nope\necho after", id="nounset"),
    pytest.param("set -e\necho before\nfalse\necho after", id="errexit"),
    pytest.param("", id="empty"),
    pytest.param("# a comment first\necho ran", id="comment-first"),
    pytest.param("\n\n  echo ran\n", id="blank-lines-first"),
    pytest.param("cat <<EOF\n$((1+1)) \\$x\nEOF\ncat <<'EOF'\n$x \\\nEOF", id="heredocs"),
    pytest.param("trap 'echo bye=$?' EXIT\ntrap 'echo err=$LINENO' ERR\nfalse\nexit 4", id="traps"),
    pytest.param("kill -TERM $$", id="killed-by-signal"),
    pytest.param("shopt -s expand_aliases\nalias zz='echo aliased'\nzz", id="alias"),
    pytest.param("printf %s '\x01\x7f\udcff\u00e9\u96ea\\' | od -An -c", id="raw-bytes"),
    pytest.param("cat; echo; exit 7", id="stdin-and-status"),
    pytest.param('echo "${__cmd_fd_src-unset}"; declare -p | grep -c __cmd_fd_src', id="no-leaked-variable"),
])
def test_a_script_behaves_as_under_dash_c(script):
    ran, expected = _run(script, input=b"from stdin"), _run_c(script, input=b"from stdin")
    assert (ran.returncode, ran.stdout, ran.stderr) == (expected.returncode, expected.stdout, expected.stderr)


def test_a_syntax_error_reports_the_same_line_and_status():
    ran, expected = _run("echo a\nif then\necho b"), _run_c("echo a\nif then\necho b")
    assert (ran.returncode, ran.stdout) == (expected.returncode, expected.stdout) == (2, b"a\n")
    assert b"line 2: syntax error" in ran.stderr


def test_a_script_starting_with_a_dash_is_a_command_not_an_option():
    ran = _run("-x --version")
    assert ran.returncode == 127 and b"-x: command not found" in ran.stderr


@pytest.mark.parametrize("flags, shellopts", [(("-e", "-c"), None), (("-c",), "errexit"), (("-e", "-c"), "errexit:nounset")])
def test_errexit_shells_start_the_script(flags, shellopts):
    env = {**os.environ, **({"SHELLOPTS": shellopts} if shellopts else {})}
    ran = _run("echo ran", flags=flags, env=env)
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, b"ran\n", b"")


def test_the_script_fd_is_closed_before_the_script_runs():
    with shell_launch(_BASH, ("-c",), "") as launch:
        fd = launch.pass_fds[0]
    # Same process, same free numbers: the next launch gets the same fd.
    assert _run(f"{{ : <&{fd}; }} 2>/dev/null; echo open=$?").stdout == b"open=1\n"


# --- failures and fd lifetime --------------------------------------------------------------------

def test_a_missing_script_fd_fails_instead_of_passing():
    with shell_launch(_BASH, ("-c",), "echo ran") as launch:
        ran = subprocess.run(launch.argv, capture_output=True, timeout=30, check=False)  # no pass_fds
    assert ran.returncode != 0 and ran.stdout == b""


def test_a_truncated_script_fails_instead_of_running():
    with shell_launch(_BASH, ("-c",), "echo ran") as launch:
        os.ftruncate(launch.pass_fds[0], len("echo ran"))  # the closing NUL is gone
        ran = subprocess.run(launch.argv, pass_fds=launch.pass_fds, capture_output=True, timeout=30, check=False)
    assert ran.returncode != 0 and ran.stdout == b""


@pytest.mark.parametrize("shell", [_BASH, *_POSIX_SH])
def test_a_nul_byte_is_refused_before_anything_starts(shell):
    with pytest.raises(ValueError, match="NUL byte"), shell_launch(shell, ("-c",), "echo a\0b"):
        pytest.fail("a launch was built")


def test_a_nul_byte_is_refused_by_both_launchers(registry, local_env, tmp_path):
    marker = tmp_path / "ran"
    with pytest.raises(ValueError, match="NUL byte"):
        local_env.execute(f"touch {marker} \0")
    for use_pty in (False, True):
        with pytest.raises(ValueError, match="NUL byte"):
            registry.spawn_local(f"touch {marker} \0", use_pty=use_pty)
    assert not marker.exists() and not registry._running


def test_the_parents_fd_closes_even_when_the_spawn_fails():
    with pytest.raises(FileNotFoundError), shell_launch(_BASH, ("-c",), "true") as launch:
        fd = launch.pass_fds[0]
        assert not os.get_inheritable(fd)  # another thread's spawn must not carry it off
        raise FileNotFoundError
    with pytest.raises(OSError):
        os.fstat(fd)


def test_the_unlinked_file_fallback_runs_the_same_script(monkeypatch):
    """Hosts without memfd (macOS) use an unlinked temporary file."""
    monkeypatch.delattr(os, "memfd_create", raising=False)
    ran = _run("x='" + "y" * 240_000 + "'\necho len=${#x}")
    assert (ran.returncode, ran.stdout) == (0, b"len=240000\n")


def test_other_inherited_fds_reach_the_script_unchanged():
    """A command's secrets arrive on their own fds beside the script's."""
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"s3cret\n")
        with shell_launch(_BASH, ("-c",), f"IFS= read -r secret <&{read_fd}; echo got=$secret") as launch:
            ran = subprocess.run(launch.argv, pass_fds=(*launch.pass_fds, read_fd), capture_output=True, timeout=30, check=False)
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert (ran.returncode, ran.stdout) == (0, b"got=s3cret\n"), ran


def test_secret_exports_still_cross_foreground_commands(local_env):
    assert local_env.execute("export DEMO_API_KEY=kept-in-memory")["returncode"] == 0
    assert local_env.execute("echo \"$DEMO_API_KEY\"")["output"].strip() == "kept-in-memory"


_LOW_FD_CHILD = """
import subprocess, sys
from terminal_backends.shell_launch import shell_launch
with shell_launch(sys.argv[1], ("-lic",), "echo ran") as launch:
    sys.exit(subprocess.run(launch.argv, pass_fds=launch.pass_fds, stdin=subprocess.DEVNULL).returncode)
"""


def test_a_login_file_that_takes_low_fds_does_not_lose_the_script(tmp_path):
    """`exec 3>&1` in a profile is legal and persistent; a fresh process has 3..9 free, so the script must not sit there."""
    (tmp_path / ".bash_profile").write_text("".join(f"exec {fd}</dev/null\n" for fd in range(3, 10)))
    ran = subprocess.run([sys.executable, "-c", _LOW_FD_CHILD, _BASH], capture_output=True, timeout=60, check=False,
                         env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(filter(None, sys.path))})
    assert (ran.returncode, ran.stdout) == (0, b"ran\n"), ran.stderr


# --- shells that keep -c -------------------------------------------------------------------------

@pytest.mark.parametrize("shell", _POSIX_SH)
def test_other_shells_keep_the_script_in_argv(registry, monkeypatch, shell):
    with shell_launch(shell, ("-c",), "echo ran") as launch:
        assert (launch.argv, launch.pass_fds) == ([shell, "-c", "echo ran"], ())
    assert _run("echo ran", shell=shell).stdout == b"ran\n"

    monkeypatch.setenv("SHELL", shell)
    for use_pty in (False, True):
        session = registry.spawn_local("echo from-$0", use_pty=use_pty)
        wait_until(lambda: session.exited, timeout=30)
        assert session.exit_code == 0 and f"from-{shell}" in session.output_buffer, session.output_buffer
        assert not session.pty_fallback


@pytest.mark.parametrize("shell", ["/bin/zsh", "/bin/sh", "/usr/bin/ksh", "/usr/bin/mksh", "/bin/dash", "bash.exe"])
def test_only_bash_reads_its_script_from_an_fd(shell):
    assert launch_module.reads_script_from_fd("/opt/homebrew/bin/bash")
    assert not launch_module.reads_script_from_fd(shell)


# --- Fable review hardening (background termination + bootstrap resilience) ----------------------

def test_truncated_fd_reports_distinct_status_and_stderr():
    with shell_launch(_BASH, ("-c",), "echo ran") as launch:
        os.ftruncate(launch.pass_fds[0], len("echo ran"))
        ran = subprocess.run(launch.argv, pass_fds=launch.pass_fds, capture_output=True, timeout=30, check=False)
    assert ran.returncode == 126
    assert b"failed to read script fd" in ran.stderr
    assert ran.stdout == b""


def test_trailing_incomplete_utf8_and_shadowed_read_builtin_succeed():
    # Incomplete multibyte UTF-8 tail must not swallow the closing NUL under UTF-8 locales.
    ran = _run("echo ok #\udce2")
    assert (ran.returncode, ran.stdout) == (0, b"ok\n")

    # Exported bash function named `read` must not shadow the bootstrap's `builtin read`.
    env = {**os.environ, "BASH_FUNC_read%%": "() { return 0; }"}
    ran_shadow = _run("echo survived", env=env)
    assert (ran_shadow.returncode, ran_shadow.stdout) == (0, b"survived\n")


def test_oserror_during_fd_setup_falls_back_to_dash_c(monkeypatch):
    def boom():
        raise OSError("memfd blocked")

    monkeypatch.setattr(launch_module, "_script_file", boom)
    with shell_launch(_BASH, ("-c",), "echo fallback") as launch:
        assert launch.argv == [_BASH, "-c", "echo fallback"]
        assert launch.pass_fds == ()
        ran = subprocess.run(launch.argv, capture_output=True, timeout=30, check=False)
    assert (ran.returncode, ran.stdout) == (0, b"fallback\n")


def test_background_kill_simple_command_finishes_under_one_second(registry):
    import time

    session = registry.spawn_local("sleep 300", use_pty=False)
    wait_until(lambda: not session.exited and session.pid is not None, timeout=10)
    # Wait briefly for bash -lic to spawn sleep.
    import psutil
    wait_until(lambda: bool(psutil.Process(session.pid).children()), timeout=10)
    started = time.monotonic()
    registry.kill_process(session.id)
    wait_until(lambda: session.exited, timeout=10)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"expected prompt kill < 1.0s, took {elapsed:.2f}s"


def test_background_kill_gives_leader_sigterm_before_child(registry, tmp_path):
    import psutil

    log_file = tmp_path / "order.log"
    child_code = (
        "import signal, sys, time\n"
        f"log = {str(log_file)!r}\n"
        "def on_term(*_):\n"
        "    open(log, 'a').write('child\\n')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "time.sleep(60)\n"
    )
    parent_code = (
        "import signal, subprocess, sys, time\n"
        f"log = {str(log_file)!r}\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
        "def on_term(*_):\n"
        "    open(log, 'a').write('parent\\n')\n"
        "    child.terminate()\n"
        "    child.wait(timeout=5)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "print('READY', flush=True)\n"
        "time.sleep(60)\n"
    )
    cmd = f"{sys.executable} -c {shlex.quote(parent_code)}"
    session = registry.spawn_local(cmd, use_pty=False)
    wait_until(lambda: "READY" in session.output_buffer, timeout=15)
    wait_until(lambda: len(psutil.Process(session.pid).children(recursive=True)) >= 2, timeout=10)
    registry.kill_process(session.id)
    wait_until(lambda: session.exited, timeout=10)
    lines = log_file.read_text().splitlines()
    assert lines == ["parent", "child"], f"unexpected termination order: {lines}"
