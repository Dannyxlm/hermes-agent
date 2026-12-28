#!/usr/bin/env python3
"""Test gate for an upstream update of this fork: red only for a failure that is not on the known list.

    scripts/upstream_gate.py --base v1.1.2     # on the pushed merge commit; exit 0 green, 1 new failures, 2 no verdict
    scripts/upstream_gate.py --base v1.1.2 --list      # what would run, and why
    scripts/upstream_gate.py --base v1.1.2 --record    # green or reviewed: write the list again

It runs two groups:

* own: every test file this fork added or changed against ``--base``;
* covering: a SAMPLE of upstream's test files. Those that name a function, class or constant whose lines this fork
  changed, plus the prompt snapshot test, and the language tests when a locale file changed.

The sample is not proof that upstream's tests pass on our code. It leaves out upstream tests that reach changed code
only through other code, that use a changed method whose name more than three classes share ("close", "send") or a plain
class attribute, or that need Docker or outside services; tests of code this fork deleted, or of changed data files and
shell scripts; and all JavaScript and TypeScript tests. Changed test support (``tests/conftest.py``) applies to files that
are not run; the output names it. A listed test is excused by name, also when it fails for another reason than before.

The parts run at the same time on Linux machines from ``compute-run``, never on GitHub's paid minutes. Each part clones
the pushed commit into a throwaway home. Finished parts are kept under ``--out``, so the same command after a lost
machine runs only what is missing. A file without a result, or a runner that died, is no verdict, never green. Files
with a new failure run a second time: a failure that does not repeat is named, but not red.
"""
from __future__ import annotations

import argparse
import ast
import base64
import collections
import concurrent.futures
import getpass
import gzip
import hashlib
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
KNOWN = "scripts/upstream_gate_known.json"
CLONE_URL = "https://github.com/Dannyxlm/hermes-agent"
EXTRAS = "all slack anthropic mistral fal modal daytona parallel-web keychain".split()
_TEST = re.compile(r"(^|/)test_[^/]*\.py$")
_TREE = re.compile(r"(^|/)(tests|evals)/")
_NEEDS_SERVICES = re.compile(r"(^|/)(integration|e2e|docker)/")
# What the runner (scripts/run_tests_parallel.py) prints: a progress line per file, then the output of each red one.
_FILE_DONE = re.compile(r"\] [✓✗] (\S+\.py) \((?:[^()]*, )?([\d.]+)s\)")
_FILE_FAILED = re.compile(r"\] ✗ (\S+\.py) \(")
_FILE_OUTPUT = re.compile(r"^--- (\S+\.py) ---$", re.MULTILINE)
_KILLED = re.compile(r"\A\s*\((?:\d+s exceeded|interpreter crashed)|^\(pytest child exit status \d+\)$", re.MULTILINE)
UNFINISHED = "the file did not finish"
STARTED = "GATE-PART-STARTED"  # without it in the output the machine never ran the part
HOSTS = ("boat", "colab")  # Linux, and never the machine that serves Hermes
NOT_LOADED = "does not load"  # how the recorder starts the reason of a file that fails to import
UNSTABLE = "unstable"  # a known failure whose reason starts with this may pass and stays on the list
LIMIT = 3400  # seconds one part may run (Boat stops at 3600)
SLOW = 15  # seconds from which the list keeps a file's time, to give every part as much work
PATIENCE = 6 * 3600  # seconds a part waits for a free machine
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
# A method is matched by name alone, so a name many classes share ("close") says nothing about whose it is.
_COMMON_NAME = 3


def run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = True, timeout: float = 1200) -> str:
    """What the command prints; ``check`` leaves stderr alone and raises on a bad exit or a timeout."""
    code, text = attempt(command, cwd=cwd, env=env, stderr=None if check else subprocess.STDOUT, timeout=timeout)
    if check and code:
        raise subprocess.CalledProcessError(code, command, text)
    return text


_running: set[subprocess.Popen] = set()
_starting = threading.Lock()
_stopping = threading.Event()


def attempt(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, stderr=subprocess.STDOUT,
            timeout: float = 1200) -> tuple[int, str]:
    """(exit status, output); 124 when the time was up. A file takes the output, not a pipe: a process a test left
    behind would hold a pipe open and us with it."""
    with tempfile.TemporaryFile() as out:
        with _starting:  # leave() sees every process, or it never starts
            if _stopping.is_set():
                return 130, ""
            proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=stderr, start_new_session=True)
            _running.add(proc)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop([proc])
            code = 124
        finally:
            _running.discard(proc)
        out.seek(0)
        return code, out.read().decode("utf-8", "replace")


def stop(procs: list[subprocess.Popen], grace: float = 60) -> None:
    """Ask first: compute-run gives its machine back on SIGTERM, and cannot on SIGKILL."""
    for proc in procs:
        proc.terminate()
    end = time.time() + grace
    for proc in procs:
        try:
            proc.wait(timeout=max(0.1, end - time.time()))
        except subprocess.TimeoutExpired:
            proc.kill()


def git(*args: str) -> str:
    return run(["git", *args], cwd=REPO)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


def write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


# ── What to run ─────────────────────────────────────────────────────────────


def changed_names(source: str, hunks: list[tuple[int, int]]) -> tuple[set[str], set[str]]:
    """(module-level names, method names) whose lines overlap a changed hunk. A changed ``__init__``, other
    ``__method__`` or annotated field, which nobody calls by name, counts as its class."""
    top: set[str] = set()
    methods: set[str] = set()

    def touched(node) -> bool:
        return any(first <= node.end_lineno and last >= node.lineno for first, last in hunks)

    def walk(node, into: set[str], owner: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTIONS):
                if touched(child) and owner and child.name.startswith("__"):
                    top.add(owner)
                elif touched(child):
                    into.add(child.name)
            elif isinstance(child, ast.ClassDef):
                walk(child, methods, owner or child.name)
            elif isinstance(child, (ast.If, ast.Try, ast.With)):
                walk(child, into, owner)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)) and touched(child):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                if not owner:
                    top.update(target.id for target in targets if isinstance(target, ast.Name))
                elif isinstance(child, ast.AnnAssign):  # an argument of a dataclass's constructor
                    top.add(owner)

    walk(ast.parse(source), top)
    return top, methods


def names_used(source: str) -> tuple[set[str], set[str]]:
    """(dotted paths a test imports, reads or patches by string, bare attribute names it uses)."""
    tree = ast.parse(source)
    alias: dict[str, str] = {}
    dotted: set[str] = set()
    attributes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                dotted.add(item.name)
                alias[item.asname or item.name.split(".")[0]] = item.name if item.asname else item.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for item in node.names:
                alias[item.asname or item.name] = f"{node.module}.{item.name}"
                dotted.add(f"{node.module}.{item.name}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            attributes.add(node.attr)
            parts, value = [node.attr], node.value
            while isinstance(value, ast.Attribute):
                parts.append(value.attr)
                value = value.value
            if isinstance(value, ast.Name) and value.id in alias:
                dotted.add(".".join([alias[value.id], *reversed(parts)]))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 120:
            attributes.add(node.value.rpartition(".")[2])  # monkeypatch.setattr(obj, "name", ...)
            dotted.add(node.value)
    return dotted, attributes


def covers(used: tuple[set[str], set[str]], top: dict[str, set[str]], methods: dict[str, set[str]]) -> set[str]:
    """The changed names (``module:name``) a test uses."""
    dotted, attributes = used
    found, modules = set(), set()
    for path in dotted:
        parts = path.split(".")
        for cut in range(1, len(parts) + 1):
            module = ".".join(parts[:cut])
            if module in top:
                modules.add(module)
                if cut < len(parts) and parts[cut] in top[module]:
                    found.add(f"{module}:{parts[cut]}")
    return found | {f"{module}:{name}" for module in modules for name in methods[module] & attributes}


def select(base: str) -> tuple[list[str], dict[str, set[str]]]:
    """(fork-owned test files, {upstream test file: the fork-changed names it uses})."""
    changed = git("diff", "--name-only", "--diff-filter=AMR", base, "HEAD").splitlines()
    own = [path for path in changed if _TEST.search(path)]
    sources = [path for path in changed if path.endswith(".py") and not _TREE.search(path)]
    hunks: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
    path = ""
    for line in git("diff", "-U0", "--diff-filter=AMR", base, "HEAD", "--", *sources).splitlines() if sources else ():
        if line.startswith("+++ b/"):
            path = line[6:]
        elif hunk := re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line):
            first, count = int(hunk[1]), int(hunk[2] or 1)
            hunks[path].append((first, first + max(count, 1) - 1))
    tracked = git("ls-files", "*.py").splitlines()
    defined: collections.Counter[str] = collections.Counter()
    for name in tracked:
        if not _TREE.search(name):
            defined.update(set(re.findall(r"^\s+(?:async )?def (\w+)", read(REPO / name), re.MULTILINE)))
    top, methods = {}, {}
    for name in sources:
        module = name[:-3].replace("/", ".").removesuffix(".__init__")
        top[module], found = changed_names(read(REPO / name), hunks[name])
        methods[module] = {method for method in found if defined[method] <= _COMMON_NAME}
    covering = {}
    for name in sorted({name for name in tracked if _TEST.search(name)} - set(own)):
        if _NEEDS_SERVICES.search(name):
            continue
        try:
            used = names_used(read(REPO / name))
        except SyntaxError:
            continue
        if found := covers(used, top, methods) | reads_changed_input(name, read(REPO / name), changed):
            covering[name] = found
    return own, covering


def reads_changed_input(test: str, source: str, changed: list[str]) -> set[str]:
    """Inputs that are not Python: the languages, and the prompt snapshot, which any prompt change can make stale."""
    if test == "tests/ci/test_prompt_surface.py":
        return {"prompt snapshot"}
    languages = any(path.startswith(("locales/", "tests/fixtures/prompt_surface/")) for path in changed)
    return {"locales"} if languages and re.search(r"i18n|\blocales\b", source) else set()


def changed_test_support(base: str) -> list[str]:
    """Helpers and fixtures this fork changed. They act on every test that loads them, run here or not."""
    changed = git("diff", "--name-only", "--diff-filter=AMRD", base, "HEAD").splitlines()
    return [path for path in changed if path.endswith(".py") and re.search(r"(^|/)tests/", path) and not _TEST.search(path)]


# ── One part, on a borrowed machine ─────────────────────────────────────────

# A pytest plugin put in the test environment: one JSON row per test.
_RECORDER = '''
import json, os
_state, _own, _root = {}, [], [""]
def _write(name, outcome, detail=""):
    name = name if outcome == "ended" else _root[0] + name
    with open(RESULTS, "a") as out:
        out.write(json.dumps([name, outcome, detail[:300]]) + "\\n")
def pytest_runtest_logreport(report):
    if report.failed:
        crash = getattr(report.longrepr, "reprcrash", None)
        _state[report.nodeid] = ("failed", str(crash.message if crash else report.longrepr))
    elif report.skipped:
        _state.setdefault(report.nodeid, ("skipped", ""))
    if report.when == "teardown":
        _write(report.nodeid, *_state.pop(report.nodeid, ("passed", "")))
def pytest_configure(config):
    # Named from the repository, where pytest starts; a plugin with its own pytest.ini is another root.
    _own[:] = [os.getpid(), *(os.path.relpath(arg.split("::")[0]) for arg in config.args)]
    _root[0] = "" if (root := os.path.relpath(config.rootpath)) == "." else root + "/"
def pytest_sessionfinish():
    if _own and _own[0] == os.getpid():  # not in a child that a test forked
        for name in _own[1:]:
            _write(name, "ended")
def pytest_collectreport(report):
    if report.failed:
        _write(report.nodeid, "failed", "does not load: " + str(report.longrepr)[-250:])
'''


def checkout(home: Path, ref: str) -> tuple[Path, dict[str, str]]:
    """The commit with its test environment in a throwaway home, and the variables to run in it."""
    repo = home / "hermes-agent"
    env = {key: value for key, value in os.environ.items() if not key.startswith(("HERMES_", "VIRTUAL_ENV", "PYTHON"))}
    env |= {"HOME": str(home), "PATH": f"{home}/.local/bin:{Path.home()}/.local/bin:{env['PATH']}", "CI": "1",
            "UV_CACHE_DIR": f"{Path.home()}/.cache/uv", "HERMES_PYTHON": f"{repo}/.venv/bin/python", "HERMES_TEST_FILE_RETRIES": "0",
            "HERMES_TEST_FILE_TIMEOUT": "600"}  # test_doctor.py needs over 300 s on a busy 4-core machine
    home.mkdir(exist_ok=True)
    if not shutil.which("rg", path=env["PATH"]):
        run(["sudo", "-n", "apt-get", "install", "-y", "-qq", "ripgrep"], env=env, check=False)
    if not shutil.which("uv", path=env["PATH"]):
        run(["sh", "-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"], env=env)
    for key, value in {"user.email": "t@example.com", "user.name": "t", "init.defaultBranch": "main"}.items():
        run(["git", "config", "--global", key, value], env=env)
    run(["git", "clone", "-q", "--filter=blob:none", CLONE_URL, str(repo)], env=env)
    run(["git", "fetch", "-q", "origin", ref], cwd=repo, env=env)
    run(["git", "checkout", "-q", ref], cwd=repo, env=env)
    extras = [word for extra in EXTRAS for word in ("--extra", extra)]
    run(["uv", "sync", "-q", "--locked", "--python", "3.14", "--group", "dev", "--group", "test", *extras], cwd=repo, env=env)
    return repo, env


def unfinished(log: str, rows: dict[str, list[str]], ended: set[str]) -> dict[str, list[str]]:
    """A row for every file that was killed, crashed or left early, whatever its finished tests say: others never ran."""
    pieces = _FILE_OUTPUT.split(log.partition("=== Failure output ===")[2])[1:]
    done = {name for name, _ in _FILE_DONE.findall(log)}
    cut = done - ended | {name for name, output in zip(pieces[::2], pieces[1::2], strict=True) if name in done and _KILLED.search(output)}
    explained = {name.split("::")[0] for name, (outcome, _) in rows.items() if outcome == "failed"}
    cut |= set(_FILE_FAILED.findall(log)) - explained
    return {name: ["failed", UNFINISHED] for name in sorted(cut) if name not in rows}  # a file that does not load has its row


def work(ref: str) -> int:
    """Run files.txt of this folder against REF and print the results as RESULT lines."""
    here = Path(__file__).resolve().parent
    print(STARTED, flush=True)
    if getpass.getuser() == "root":  # root ignores file permissions, which many tests rely on
        run(["sh", "-c", "id tester || useradd -m tester; apt-get install -y -qq ripgrep"], check=False)
        shutil.copytree(here, "/home/tester/gate", dirs_exist_ok=True)
        run(["chown", "-R", "tester", "/home/tester/gate"])
        print(run(["su", "tester", "-c", "cd ~/gate && env -u PYTHONPATH -u PYTHONHOME HOME=/home/tester USER=tester LOGNAME=tester "
                   f"PATH=/usr/local/bin:/usr/bin:/bin python3 {Path(__file__).name} --work {ref}"], check=False, timeout=LIMIT))
        return 0
    repo, env = checkout(here / "home", ref)
    results = here / "results.jsonl"
    site = next((repo / ".venv/lib").glob("python3*/site-packages"))
    write(site / "upstream_gate_recorder.py", f"RESULTS = {str(results)!r}\n{_RECORDER}")
    started, workers = time.time(), str(min(os.cpu_count() or 2, 6))
    code, log = attempt(["scripts/run_tests.sh", "--files-from", str(here / "files.txt"), "-j", workers, "-q", "-p", "upstream_gate_recorder"],
                        cwd=repo, env=env, timeout=LIMIT)
    lines = [json.loads(line) for line in read(results).splitlines()] if results.exists() else []
    rows = {name: [outcome, detail] for name, outcome, detail in lines if outcome != "ended"}
    rows |= unfinished(log, rows, {name for name, outcome, _ in lines if outcome == "ended"})
    report = {"seconds": round(time.time() - started), "workers": workers, "exit": code, "files": {name: float(wall) for name, wall in _FILE_DONE.findall(log)},
              "rows": rows, "tail": log[-1500:]}
    packed = base64.b64encode(gzip.compress(json.dumps(report).encode())).decode()
    for at in range(0, len(packed), 3000):
        print("RESULT " + packed[at:at + 3000])
    print("RESULT-END", flush=True)
    run(["pkill", "-f", str(repo)], check=False)  # leftovers would hold the machine
    return 0


# ── All parts, and the verdict ──────────────────────────────────────────────


def scratch(*candidates: Path) -> Path:
    """The first folder outside ``~/.hermes``, where TMPDIR points in a Hermes shell and compute-run refuses to work."""
    for folder in (Path(tempfile.gettempdir()), *candidates):
        if ".hermes" not in folder.resolve().parts:
            folder.mkdir(parents=True, exist_ok=True)
            return folder
    raise SystemExit("no folder outside ~/.hermes to work in; set TMPDIR")


def unpack(log: str) -> dict | None:
    """The report in a part's output, or None when it was cut off."""
    if "RESULT-END" not in log:
        return None
    try:
        return json.loads(gzip.decompress(base64.b64decode("".join(re.findall(r"^RESULT (\S+)", log, re.MULTILINE)))))
    except (EOFError, OSError, ValueError, zlib.error):
        return None


def incomplete(report: dict, files: list[str]) -> str:
    """Why this report does not answer for every file that was asked for, or an empty string."""
    if report["exit"] not in (0, 1):  # 0 green, 1 red files; anything else is the runner itself
        return f"the test runner ended with status {report['exit']}: {report['tail'][-300:]}"
    missing = sorted(set(files) - set(report["files"]))
    return f"{len(missing)} files have no result, e.g. {missing[0]}: {report['tail'][-300:]}" if missing else ""


def run_part(files: list[str], ref: str, saved: Path, hosts: list[str]) -> dict | None:
    """The part's complete report, or None when no machine gave one (its log stays beside ``saved``)."""
    if saved.exists():
        return json.loads(read(saved))
    tool = shutil.which("compute-run") or str(Path.home() / ".local/bin/compute-run")
    home = Path(os.path.expanduser(f"~{getpass.getuser()}"))  # HOME can be ~/.hermes/home
    with tempfile.TemporaryDirectory(prefix="upstream-gate-", dir=scratch(saved.parent, home / ".cache/hermes-upstream-gate")) as folder:
        shutil.copy(__file__, folder)
        write(Path(folder, "files.txt"), "\n".join(files) + "\n")
        identity = ["-c", "user.name=gate", "-c", "user.email=gate@example.com", "-c", "core.hooksPath=/dev/null"]
        for command in (["init", "-q"], ["add", "-A"], [*identity, "commit", "-qm", "gate"]):
            run(["git", *command], cwd=Path(folder))
        strikes, give_up = 0, time.time() + PATIENCE
        for host in itertools.cycle(hosts):
            code, log = attempt([tool, "--host", host, "--wait", "900", "--timeout", str(LIMIT), "--", "python3", Path(__file__).name, "--work", ref],
                                cwd=Path(folder), timeout=LIMIT + 1800)
            write(saved.with_suffix(f".{host}.log"), log)
            report = unpack(log)
            if _stopping.is_set():
                return None
            if report and not (problem := incomplete(report, files)):
                whole = saved.with_suffix(".tmp")
                write(whole, json.dumps(report | {"host": host}))
                whole.replace(saved)  # an interrupted write must not leave half a part
                return report | {"host": host}
            if report:
                print(f"{saved.stem} on {host}: {problem}", flush=True)
            elif code == 2 and "usage: " in log and STARTED not in log:
                raise SystemExit(f"compute-run refuses this job: {log.strip()[-300:]}")
            # Two lost machines, or six starts that failed without a reason. "Did not start" is only a busy machine.
            strikes += 3 if STARTED in log else 0 if "did not start" in log else 1
            if strikes >= 6 or time.time() > give_up:
                return None
            if host == hosts[-1]:
                time.sleep(120)  # every machine is busy


def settle(new: dict[str, str], again: dict[str, list[str]], known: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(still new, failed only once) after the files of ``new`` ran a second time. Any unlisted failure of the second run
    is new too, whichever test it is, and so is a first failure whose test gave no pass."""
    second, _ = verdict(again, known)
    files = {name.split("::")[0] for name in again}
    cleared = {name for name in new if name not in second
               and (again.get(name, [""])[0] == "passed" if "::" in name else name in files and name not in again)}
    return dict(sorted((second | {name: why for name, why in new.items() if name not in cleared}).items())), {name: new[name] for name in sorted(cleared)}


def reason(detail: str) -> str:
    """One line of the failure for the list, without this run's temp paths."""
    return re.sub(r"/(?:var/)?tmp/[^\s'\"]*", "TEMP", " ".join(detail.split()))[:120]


def verdict(rows: dict[str, list[str]], known: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(new failures with their message, known failures that passed now)."""
    # A listed file that hangs still loads: its entry does not excuse a file that no longer does.
    new = {name: detail for name, (outcome, detail) in rows.items()
           if outcome == "failed" and (name not in known or detail.startswith(NOT_LOADED) and not known[name].startswith(NOT_LOADED))}
    return dict(sorted(new.items())), sorted(name for name, why in known.items() if rows.get(name, [""])[0] == "passed" and not why.startswith(UNSTABLE))


def record(base: str, ref: str, files: list[str], result: argparse.Namespace, known: dict[str, str]) -> None:
    """Write the list again. A file that hung only once is not listed: the entry would excuse every test in it."""
    failed = {name: why for name, why in known.items() if why.startswith(UNSTABLE) and "::" in name and name.split("::")[0] in files}
    failed |= {name: known.get(name) or reason(detail) for name, (outcome, detail) in result.rows.items()
               if outcome == "failed" and name not in result.shaky}
    failed |= {name: f"{UNSTABLE}, failed 1 of 2 runs" for name in result.shaky if "::" in name}
    slow = {name: round(wall) for name, wall in sorted(result.walls.items()) if wall >= SLOW}
    write(REPO / KNOWN, json.dumps({"base": base, "commit": ref, "known": dict(sorted(failed.items())), "slow": slow}, indent=1, ensure_ascii=False) + "\n")
    print(f"\nrecorded {len(failed)} known failures in {KNOWN}")


def share_out(files: list[str], count: int, slow: dict[str, int]) -> list[list[str]]:
    """``count`` parts of about the same time: the longest file first, each to the part with the least work."""
    parts: list[list[str]] = [[] for _ in range(count)]
    load = [0] * count
    for name in sorted(files, key=lambda name: -slow.get(name, 0)):
        at = load.index(min(load))
        parts[at].append(name)
        load[at] += slow.get(name, 5)  # about what the others take
    return parts


def run_all(files: list[str], ref: str, args: argparse.Namespace, known: dict[str, str], slow: dict[str, int]) -> argparse.Namespace:
    """rows, new failures, shaky ones that did not repeat, the walls of the files, and whether every file has a result."""
    count = -(-len(files) // args.part_size)
    shares = share_out(files, count, slow)
    out = args.out or Path.home() / ".cache/hermes-upstream-gate" / ref[:12]
    out.mkdir(parents=True, exist_ok=True)
    plan = hashlib.sha256((ref + json.dumps(shares) + read(Path(__file__))).encode()).hexdigest()[:8]
    rows: dict[str, list[str]] = {}
    walls: dict[str, float] = {}
    lost, spent, started = [], 0, time.time()
    pool = concurrent.futures.ThreadPoolExecutor(args.jobs)
    parts = {pool.submit(run_part, share, ref, out / f"{plan}-{at}-of-{count}.json", args.hosts): at for at, share in enumerate(shares, 1)}
    for done in concurrent.futures.as_completed(parts):
        report = done.result()
        if report is None:
            lost.append(parts[done])
            print(f"part {parts[done]}/{count}: no result, see {out}", flush=True)
            continue
        rows |= report["rows"]
        walls |= report["files"]
        spent += report["seconds"]
        print(f"part {parts[done]}/{count}: {len(report['rows'])} tests, {report['seconds']} s on {report['host']}, {report['workers']} workers", flush=True)
    new, _ = verdict(rows, known)
    shaky: dict[str, str] = {}
    suspects = sorted({name.split("::")[0] for name in new})
    if 0 < len(suspects) <= args.part_size:
        digest = hashlib.sha256("\n".join(suspects).encode()).hexdigest()[:8]
        again = run_part(suspects, ref, out / f"{plan}-again-{digest}.json", args.hosts)
        if again is None:
            lost.append(0)
        else:
            new, shaky = settle(new, again["rows"], known)
            rows |= {name: ["failed", why] for name, why in new.items()}
    print(f"\n{len(rows)} tests, {spent // 60} machine minutes, {round((time.time() - started) / 60)} minutes here")
    if lost:
        print(f"parts without a result: {sorted(lost)} (0 is the second run)")
    return argparse.Namespace(rows=rows, new=new, shaky=shaky, walls=walls, complete=not lost)


def options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="the upstream tag or commit that was merged (default: the recorded one)")
    parser.add_argument("--list", action="store_true", help="print the selected files and stop")
    parser.add_argument("--record", action="store_true", help=f"write the failures of this run to {KNOWN}")
    parser.add_argument("--own-only", action="store_true", help="leave the covering group out")
    parser.add_argument("--part-size", type=int, default=250, help="test files per machine (default: 250)")
    parser.add_argument("--jobs", type=int, default=10, help="machines at the same time (default: 10; Boat starts at most 12 a minute)")
    parser.add_argument("--hosts", default=",".join(HOSTS), help="Linux machines of compute-run, tried in this order (default: %(default)s)")
    parser.add_argument("--out", type=Path, help="where finished parts are kept (default: ~/.cache/hermes-upstream-gate/COMMIT)")
    parser.add_argument("--work", metavar="REF", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.hosts = args.hosts.split(",")
    if set(args.hosts) - set(HOSTS):
        parser.error(f"--hosts takes {' and '.join(HOSTS)}")
    return args


def main() -> int:
    args = options()
    if args.work:
        return work(args.work)
    if sys.version_info < (3, 14):  # the sources it reads use 3.14 syntax
        os.execvp("uv", ["uv", "run", "-q", "--no-project", "--python", "3.14", __file__, *sys.argv[1:]])
    listed = json.loads(read(REPO / KNOWN)) if (REPO / KNOWN).exists() else {"base": "", "known": {}}
    known = listed["known"]
    base = git("rev-parse", f"{args.base or listed['base']}^{{commit}}").strip()
    ref = git("rev-parse", "HEAD").strip()
    own, covering = select(base)
    files = own + ([] if args.own_only else list(covering))
    if args.list:
        print(*own, *(f"{name}  <- {', '.join(sorted(why)[:4])}" for name, why in covering.items()), sep="\n")
    print(f"{len(own)} fork-owned files, a sample of {len(covering)} upstream files that use what the fork changed, "
          f"base {base[:12]}, commit {ref[:12]}", flush=True)
    if support := changed_test_support(base):
        print(f"{len(support)} changed test support files also act on upstream tests that do NOT run here: {', '.join(support[:4])}", flush=True)
    if args.list:
        return 0
    if not files:
        print("\nNO VERDICT: no test file selected. Is --base the merged upstream tag?")
        return 2
    if not git("branch", "-r", "--contains", ref).strip():
        print("\nNO VERDICT: push this commit first, the test machines clone it from GitHub")
        return 2
    if git("status", "--porcelain", "--untracked-files=no").strip():
        print("uncommitted changes here are NOT tested: the machines run the pushed commit", flush=True)
    result = run_all(files, ref, args, known, listed.get("slow", {}))
    if passed := verdict(result.rows, known)[1]:
        print(f"\n{len(passed)} known failures pass now; --record takes them off the list:", *passed, sep="\n  ")
    for title, names in (("FAILED ONCE, then passed alone; look for a race, --record lists them as unstable", result.shaky), ("NEW failures", result.new)):
        if names:
            print(f"\n{title} ({len(names)}):", *(f"{name}\n      {' '.join(detail.split())[:200]}" for name, detail in names.items()), sep="\n  ")
    if cut := sorted(name for name in known if name in files and result.rows.get(name, [""])[0] == "failed"):
        print(f"\n{len(cut)} listed files never finish, so NOT every test in them ran:", *cut, sep="\n  ")
    if not result.complete:
        print("\nINCOMPLETE: run the same command again, finished parts are kept.")
        return 2
    if args.record:
        record(base, ref, files, result, known)
        return 0
    print("\nRED" if result.new else "\nGREEN: no new failures")
    return 1 if result.new else 0


def interrupted(signum, _frame) -> None:
    """Ctrl-C or a kill: let every compute-run give its machine back, and start nothing more."""
    _stopping.set()
    threading.Thread(target=leave, args=[128 + signum]).start()  # the main thread can be in the middle of a start


def leave(status: int) -> None:
    print("stopping the machines", flush=True)
    with _starting:
        procs = list(_running)
    stop(procs)
    os._exit(status)


if __name__ == "__main__":
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    sys.exit(main())
