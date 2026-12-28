"""A foreground command that would sleep a minute or more is refused, unrun, with the background + notify
call that replaces it. Helpers instead get wait or handoff guidance."""

import json
import re
import time

import pytest

import model_tools
import tools.terminal_tool as tt
from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, delegated_child_context
from gateway.session_context import clear_session_vars, set_session_vars
from gateway.session_display import submission_turn_scope
from gateway.session_finite import TurnContinuation, continuation_scope, finite_turn_scope
from tools.builtin.files.tracking import programmatic_file_read
from tools.terminal_hints import annotate_failure
from tools.terminal_tool_background import _SILENT_BACKGROUND_HINT
from tools.terminal_tool_guards import _FOREGROUND_GUIDANCE, foreground_wait_guidance

LOG_POLL = "for i in $(seq 1 38); do grep -q DONE run.log && break; sleep 10; done; tail -20 run.log"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    for name in ("HERMES_INTERACTIVE", "HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION", "HERMES_KANBAN_TASK",
                 "HERMES_BACKGROUND_NOTIFICATIONS", DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def chat():
    """A messaging chat's turn, as the gateway binds it."""
    tokens = set_session_vars(platform="slack", chat_id="C1", session_key="wait-guard", session_id="wait-guard", cron_session="")
    yield
    clear_session_vars(tokens)


def _terminal(**args):
    return json.loads(model_tools.handle_function_call(
        "terminal", args, task_id="wait-guard", skip_pre_tool_call_hook=True,
        skip_tool_request_middleware=True, skip_tool_execution_middleware=True))


def test_long_sleep_is_not_run_and_the_named_call_works(chat, tmp_path):
    from terminal_backends.process_registry import process_registry

    command = f"touch {tmp_path}/ran; sleep 300; tail -5 run.log"
    refused = _terminal(command=command, timeout=330)
    assert not (tmp_path / "ran").exists()
    call = re.search(r"terminal\(command=(\".*\"), background=true, notify=true\)", refused["error"])
    assert call and json.loads(call[1]) == command

    started = _terminal(command=json.loads(call[1]), background=True, notify=True)
    try:
        assert started["error"] is None and started["notify_on_complete"] is True
    finally:
        process_registry.kill_process(started["session_id"])


@pytest.fixture
def job():
    """Start a background job as this chat would, and end whatever is left of it."""
    from terminal_backends.process_registry import process_registry

    started = []

    def start(command, **args):
        started.append(_terminal(command=command, background=True, **args)["session_id"])
        return started[-1]

    yield start
    for session_id in started:
        process_registry.kill_process(session_id)


def test_refused_sleep_names_the_running_job_and_a_wait_that_ends_with_it(chat, job):
    """The sleep guesses when the job ends; the named call returns the moment it does."""
    job("true")  # ended: nothing to wait for
    running = job("sleep 2; echo built")
    refused = _terminal(command="sleep 300; tail -5 run.log", timeout=330)["error"]
    call = re.search(r'process_manage\(action="(\w+)", session_id="(\w+)"\)', refused)
    assert call and call[2] == running and refused.count("proc_") == 2

    began = time.monotonic()
    done = json.loads(model_tools.handle_function_call(
        "process_manage", {"action": call[1], "session_id": call[2]}, task_id="wait-guard",
        skip_pre_tool_call_hook=True, skip_tool_request_middleware=True, skip_tool_execution_middleware=True))
    assert done["status"] == "exited" and "built" in done["output"]
    assert time.monotonic() - began < 30


def test_refused_sleep_beside_a_notifying_job_says_to_end_the_turn(chat, job):
    running = job("sleep 30", notify=True)
    refused = _terminal(command="sleep 300", timeout=330)["error"]
    assert running in refused and "end your turn" in refused.split("Otherwise")[0]
    assert "process_manage" not in refused


def test_refused_sleep_never_names_another_conversations_job(chat, job):
    job("sleep 30")
    tokens = set_session_vars(platform="slack", chat_id="C2", session_key="other", session_id="other", cron_session="")
    try:
        assert "proc_" not in foreground_wait_guidance("sleep 300", 400, "other-task")
        assert "proc_" not in foreground_wait_guidance("sleep 300", 400)
    finally:
        clear_session_vars(tokens)


def test_subagent_is_told_of_its_own_jobs_only(chat, job):
    job("sleep 30")
    with delegated_child_context("child"):
        assert "proc_" not in foreground_wait_guidance("sleep 300", 400, "child")
        assert 'process_manage(action="wait"' in foreground_wait_guidance("sleep 300", 400, "wait-guard")


@pytest.mark.parametrize("command", [
    "sleep 60",
    "sleep 1m; cat run.log",
    "cd /srv && sleep 285 && grep -c ok run.log",
    "sleep 40; tail a.log; sleep 40; tail a.log",
    'echo "don\'t"; sleep 300; echo \'x\'',
    "(sleep 300; tail run.log)",
    LOG_POLL,
    "for i in {1..30}; do sleep 10; gh pr checks 7; done",
    "for ((i=0; i<30; i++)); do sleep 5; tail -1 run.log; done",
    "while ! grep -q DONE run.log; do sleep 5; done",
    "until [ -f done.json ]; do sleep 2; done; cat done.json",
    "while sleep 30; do tail -1 run.log; done",
    "for p in a b c; do for i in $(seq 10); do test -f $p && break; sleep 5; done; done",
    "until curl -sf https://ci.example.com/42 | grep -q passed; do sleep 10; done",
])
def test_long_waits_are_refused(chat, command):
    assert "background=true, notify=true" in foreground_wait_guidance(command, 180)


@pytest.mark.parametrize("command, timeout", [
    ("npm test", 180),
    ("sleep 2", 180),
    ("./server start; sleep 15; curl -s localhost:3000/health", 180),
    ("for i in 1 2 3; do ./flaky && break; sleep 5; done", 180),
    # a server coming up ends the loop in seconds, whatever its ceiling
    ("for i in $(seq 1 120); do curl -sf localhost:4613/ready && break; sleep 1; done; node probe.mjs", 400),
    ('until curl -sf "http://127.0.0.1:8080/health"; do sleep 2; done', 180),
    ("until pg_isready -q; do sleep 1; done", 180),
    ("while ! (echo > /dev/tcp/localhost/5432) 2>/dev/null; do sleep 1; done", 180),
    # the call's own timeout ends it sooner
    ("while pgrep -f worker; do sleep 1; done", 30),
    # one pass per input line is work, not a poll
    ("while read -r url; do fetch $url; sleep 2; done < urls.txt", 180),
    # `sleep` as data
    ("grep -rn 'sleep 300' scripts/", 180),
    ("echo ok  # then sleep 300; tail run.log", 180),
    ("cat > poll.sh <<'EOF'\nsleep 300\ntail run.log\nEOF", 180),
])
def test_short_waits_and_readiness_checks_run(chat, command, timeout):
    assert foreground_wait_guidance(command, timeout) is None


def test_generated_command_is_scanned_in_linear_time():
    """The scan runs on the tool thread; checking each nested loop's whole text took 26 s here."""
    depth = 8000
    started = time.monotonic()
    foreground_wait_guidance("while a; do " * depth + "sleep 1; " + "done; " * depth, 180)
    assert time.monotonic() - started < 5


def test_short_sleep_runs_in_a_chat(chat):
    result = _terminal(command="sleep 0.1; echo up")
    assert result["exit_code"] == 0 and "up" in result["output"]


def test_over_cap_wait_is_still_promoted(chat):
    """Above the foreground cap the call already becomes a notified background process: it holds no turn."""
    from terminal_backends.process_registry import process_registry

    result = _terminal(command="sleep 300", timeout=9999)
    try:
        assert result["notify_on_complete"] is True and result["promoted_from_foreground"]
    finally:
        process_registry.kill_process(result["session_id"])


def test_classic_cli_is_refused_too(monkeypatch):
    from gateway.session_context import reset_session_vars

    reset_session_vars()
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    assert foreground_wait_guidance(LOG_POLL, 400)


def test_subagent_wait_guidance(chat):
    with delegated_child_context("child"):
        guidance = foreground_wait_guidance(LOG_POLL, 400)
        assert "handoff" in guidance and "process_manage" in guidance and "notify=true" not in guidance


def test_process_started_by_a_subagent(chat, monkeypatch):
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, "1")
    assert "handoff" in foreground_wait_guidance(LOG_POLL, 400)


class TestExemptSessions:
    """Where no later turn is coming, or the script may not start a background process, the wait runs."""

    def test_cron(self, monkeypatch):
        tokens = set_session_vars(platform="slack", session_key="cron", cron_session="1")
        try:
            assert foreground_wait_guidance(LOG_POLL, 400) is None
        finally:
            clear_session_vars(tokens)

    def test_cron_environment_marker(self, monkeypatch):
        """Standalone cron entrypoints carry only the process marker."""
        from gateway.session_context import reset_session_vars

        reset_session_vars()
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        monkeypatch.setenv("HERMES_CRON_SESSION", "1")
        assert foreground_wait_guidance(LOG_POLL, 400) is None

    def test_oneshot_admission(self, chat):
        with finite_turn_scope(True):
            assert foreground_wait_guidance(LOG_POLL, 400) is None

    def test_oneshot_cli(self, monkeypatch):
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
        assert foreground_wait_guidance(LOG_POLL, 400) is None

    def test_kanban_worker(self, chat, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
        assert foreground_wait_guidance(LOG_POLL, 400) is None

    def test_stateless_api_session(self):
        tokens = set_session_vars(platform="api_server", session_key="api", async_delivery=False)
        try:
            assert foreground_wait_guidance(LOG_POLL, 400) is None
        finally:
            clear_session_vars(tokens)

    @pytest.mark.parametrize("mode, refused", [("processes", True), ("none", False)], ids=["waiting_on", "waiting_off"])
    def test_tool_sent_thread_turn(self, chat, mode, refused):
        """A thread that can wait for a process is continued by its exit. One that cannot is "done" for its lead when
        the turn ends, so the turn must hold on."""
        with finite_turn_scope(True), submission_turn_scope("adm", "thread-abc"), \
                continuation_scope(TurnContinuation(mode, "adm", "adm", "wait-guard")):
            assert (foreground_wait_guidance(LOG_POLL, 400) is not None) is refused

    def test_thread_update_in_a_lead_chat(self, chat):
        """Finite, but its chat takes another turn for whatever this one started."""
        with finite_turn_scope(True), continuation_scope(TurnContinuation("all", None, "adm", "wait-guard")):
            assert foreground_wait_guidance(LOG_POLL, 400) is not None

    def test_execute_code_script(self, chat):
        with programmatic_file_read():
            assert foreground_wait_guidance(LOG_POLL, 400) is None

    def test_caller_without_a_surface(self):
        """Library use, batch runs and ACP bind no platform or source: nothing is known to read a completion."""
        tokens = set_session_vars(session_key="acp-1", session_id="acp-1")
        try:
            assert foreground_wait_guidance(LOG_POLL, 400) is None
        finally:
            clear_session_vars(tokens)

    @pytest.mark.parametrize("config", [
        "terminal:\n  process_wait_auto_notify: false\n",
        "display:\n  background_process_notifications: \"off\"\n",
    ])
    def test_operator_opt_out(self, chat, tmp_path, monkeypatch, config):
        managed = tmp_path / "managed"
        managed.mkdir()
        (managed / "config.yaml").write_text(config, encoding="utf-8")
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
        assert foreground_wait_guidance(LOG_POLL, 400) is None

    def test_exempt_session_really_sleeps(self, chat, monkeypatch):
        monkeypatch.setattr("tools.terminal_tool_guards._FOREGROUND_WAIT_LIMIT_S", 0.1)
        assert "Not run" in _terminal(command="sleep 0.2; echo woke")["error"]
        with finite_turn_scope(True):
            assert "woke" in _terminal(command="sleep 0.2; echo woke")["output"]


def test_advice_names_only_arguments_the_schema_offers(chat):
    """Hints once told models to pass notify_on_complete, which the schema no longer shows."""
    texts = [message for _, message in _FOREGROUND_GUIDANCE]
    texts += [_SILENT_BACKGROUND_HINT, annotate_failure("make", 124, ""), foreground_wait_guidance("sleep 300", 400),
              json.dumps(tt.TERMINAL_SCHEMA)]
    for text in texts:
        named = set(re.findall(r"\b([a-z_]+)=true", text))
        assert named <= set(tt.TERMINAL_SCHEMA["parameters"]["properties"]), text
    assert "notify=true" in annotate_failure("make", 124, "")
class TestFreshEyesGuardRegressions:
    """Regressions from independent Fresh-Eyes adversarial audit."""

    @pytest.mark.parametrize("command", [
        "cat > poll.sh <<EOF\nsleep 300\nEOF",
        "cat > poll.sh <<'EOF' && chmod +x poll.sh\nsleep 300\nEOF",
        "tee poll.sh <<'EOF'\nsleep 300\nEOF",
        "gh pr comment 337 --body-file - <<'EOF'\nRepro:\nsleep 120\nEOF",
        "git commit -F - <<'EOF'\nFix guard\n\nsleep 120 broke\nEOF",
        "bash scripts/build.sh && cat > poll.sh <<'EOF'\nsleep 300\nEOF",
        "timeout 5 sleep 120",
        "timeout 10s sleep 300",
        "timeout 5 sleep inf",
        "for ((i=5; i>0; i--)); do sleep 2; done",
        "for ((i=5; i>=1; i--)); do sleep 2; done",
        "MAX=3; for ((i=0; i<MAX; i++)); do sleep 2; done",
        "for ((i=0; i!=5; i++)); do sleep 2; done",
        "for ((i=95; i<100; i++)); do sleep 2; done",
        "for ((i=0; i<100; i+=20)); do sleep 2; done",
        'for msg in "hello world from staging server one" "hello world from staging server two"; do echo "$msg"; sleep 10; done',
        "for x in a b # retry twice after restarting the local worker daemon\ndo\n  sleep 10\ndone",
        "for x in a b # reduced from {1..100}\ndo\n  sleep 5\ndone",
        'case "$x" in\n  while)\n    echo a\n    ;;\n  do)\n    sleep 1\n    ;;\nesac',
    ])
    def test_false_positive_commands_are_allowed(self, chat, command):
        assert foreground_wait_guidance(command, 400) is None

    @pytest.mark.parametrize("command", [
        "cat <<EOF\nfor details see docs\nEOF\nsleep 300",
        "bash <<'EOF'\nsleep 300\nEOF",
        "timeout 120 sleep 300",
        "timeout 0 sleep 300",
        "if true; then for ((i=0; i<30; i++)); do sleep 5; done; fi",
        "for p in a b; do for ((i=0; i<30; i++)); do sleep 5; done; done",
        "for ((;;)); do sleep 2; done",
        'case "$x" in\n  for)\n    echo a\n    ;;\nesac\nsleep 300',
        "while ! grep -q DONE run.log; do # not localhost\n  sleep 5\ndone",
    ])
    def test_real_long_sleeps_still_refused(self, chat, command):
        assert foreground_wait_guidance(command, 400)

    def test_huge_numeric_ranges_never_raise_overflow_or_value_error(self, chat):
        for cmd in (
            f"for i in {{1..{'9' * 350}}}; do sleep 1; done",
            f"for i in $(seq 1 {'9' * 350}); do sleep 1; done",
            f"for i in {{1..{'9' * 4500}}}; do sleep 1; done",
        ):
            assert foreground_wait_guidance(cmd, 400)

    def test_ambient_hermes_interactive_does_not_override_explicit_empty_surface(self, monkeypatch):
        """Standalone ACP binds session_key/session_id with empty platform/source and has no async reader."""
        monkeypatch.setenv("HERMES_INTERACTIVE", "1")
        tokens = set_session_vars(session_key="acp-1", session_id="acp-1", cron_session="")
        try:
            assert foreground_wait_guidance(LOG_POLL, 400) is None
        finally:
            clear_session_vars(tokens)
        # Cleared context must also stay exempt despite ambient HERMES_INTERACTIVE=1.
        assert foreground_wait_guidance(LOG_POLL, 400) is None
