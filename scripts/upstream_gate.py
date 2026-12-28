#!/usr/bin/env python3
"""Test gate for an upstream update of this fork: red only for a failure that is not on the known list.

    scripts/upstream_gate.py --base v1.1.2     # on the pushed merge commit; exit 0 green, 1 new failures, 2 incomplete
    scripts/upstream_gate.py --base v1.1.2 --list      # what would run, and why
    scripts/upstream_gate.py --base v1.1.2 --record    # green or reviewed: write the list again

It runs two groups and nothing else, because upstream already ran its own suite:

* own: test files this fork added or changed against ``--base``;
* covering: upstream test files that name a function, class or constant whose lines this fork changed.

The parts run at the same time on Linux machines from ``compute-run``, never on GitHub's paid minutes.
Each part clones the pushed commit into a throwaway home. Finished parts are kept under ``--out``, so the
same command after a lost machine runs only what is missing. New failures run a second time: one that then passes
is named, but not red.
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
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
KNOWN = "scripts/upstream_gate_known.json"
CLONE_URL = "https://github.com/Dannyxlm/hermes-agent"
EXTRAS = "all slack anthropic mistral fal modal daytona parallel-web keychain".split()
_TEST = re.compile(r"(^|/)test_[^/]*\.py$")
_TREE = re.compile(r"(^|/)(tests|evals)/")
_NEEDS_SERVICES = re.compile(r"(^|/)(integration|e2e|docker)/")
_FILE_FAILED = re.compile(r"\] ✗ (\S+\.py) \(")  # the runner's progress line
UNSTABLE = "unstable"  # a known failure whose reason starts with this may pass and stays on the list
LIMIT = 3400  # seconds one part may run (Boat stops at 3600)
PATIENCE = 6 * 3600  # seconds a part waits for a free machine
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
# A method is matched by name alone, so a name many classes share ("close") says nothing about whose it is.
_COMMON_NAME = 3


def run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = True, timeout: float = 1200) -> str:
    """What the command prints. A file takes it, not a pipe: a process a test left behind would hold a pipe open and us with it."""
    with tempfile.TemporaryFile() as out:
        try:
            subprocess.run(command, cwd=cwd, env=env, check=check, timeout=timeout, stdin=subprocess.DEVNULL, stdout=out,
                           stderr=None if check else subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            if check:
                raise
        out.seek(0)
        return out.read().decode("utf-8", "replace")


def git(*args: str) -> str:
    return run(["git", *args], cwd=REPO)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


def write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


# ── What to run ─────────────────────────────────────────────────────────────


def changed_names(source: str, hunks: list[tuple[int, int]]) -> tuple[set[str], set[str]]:
    """(module-level names, method names) whose lines overlap a changed hunk."""
    top: set[str] = set()
    methods: set[str] = set()

    def touched(node) -> bool:
        return any(first <= node.end_lineno and last >= node.lineno for first, last in hunks)

    def walk(node, into: set[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTIONS):
                if touched(child):
                    into.add(child.name)
            elif isinstance(child, ast.ClassDef):
                walk(child, methods)
            elif isinstance(child, (ast.If, ast.Try, ast.With)):
                walk(child, into)
            elif into is top and isinstance(child, (ast.Assign, ast.AnnAssign)) and touched(child):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                into.update(target.id for target in targets if isinstance(target, ast.Name))

    walk(ast.parse(source), top)
    return top, {name for name in methods if not name.startswith("__")}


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
        if found := covers(used, top, methods):
            covering[name] = found
    return own, covering


# ── One part, on a borrowed machine ─────────────────────────────────────────

# A pytest plugin put in the test environment: one JSON row per test.
_RECORDER = '''
import json, os
_state = {}
def _write(name, outcome, detail=""):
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
def pytest_collectreport(report):
    if report.failed:
        _write(report.nodeid, "failed", "does not load: " + str(report.longrepr)[-250:])
'''


def checkout(home: Path, ref: str) -> tuple[Path, dict[str, str]]:
    """The commit with its test environment in a throwaway home, and the variables to run in it."""
    repo = home / "hermes-agent"
    env = {key: value for key, value in os.environ.items() if not key.startswith(("HERMES_", "VIRTUAL_ENV", "PYTHON"))}
    env |= {"HOME": str(home), "PATH": f"{home}/.local/bin:{Path.home()}/.local/bin:{env['PATH']}", "CI": "1",
            "UV_CACHE_DIR": f"{Path.home()}/.cache/uv", "HERMES_PYTHON": f"{repo}/.venv/bin/python", "HERMES_TEST_FILE_RETRIES": "0"}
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


def unfinished(log: str, rows: dict[str, list[str]]) -> dict[str, list[str]]:
    """Files the runner calls failed although none of their tests did: killed for time, or a crash."""
    broken = {name.split("::")[0] for name, (outcome, _) in rows.items() if outcome == "failed"}
    return {name: ["failed", "the file did not finish"] for name in _FILE_FAILED.findall(log) if name not in broken}


def work(ref: str) -> int:
    """Run files.txt of this folder against REF and print the results as RESULT lines."""
    here = Path(__file__).resolve().parent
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
    log = run(["scripts/run_tests.sh", "--files-from", str(here / "files.txt"), "-j", workers, "-q", "-p", "upstream_gate_recorder"],
              cwd=repo, env=env, check=False, timeout=LIMIT)
    rows = {name: [outcome, detail] for name, outcome, detail in map(json.loads, read(results).splitlines())} if results.exists() else {}
    rows |= unfinished(log, rows)
    report = {"seconds": round(time.time() - started), "workers": workers, "system": os.uname().sysname, "rows": rows, "tail": log[-1500:]}
    packed = base64.b64encode(gzip.compress(json.dumps(report).encode())).decode()
    for at in range(0, len(packed), 3000):
        print("RESULT " + packed[at:at + 3000])
    print("RESULT-END", flush=True)
    run(["pkill", "-f", str(repo)], check=False)  # leftovers would hold the machine
    return 0


# ── All parts, and the verdict ──────────────────────────────────────────────


def run_part(files: list[str], ref: str, saved: Path, hosts: list[str]) -> dict | None:
    """The part's report, or None when no machine finished it (its log stays beside ``saved``)."""
    if saved.exists():
        return json.loads(read(saved))
    with tempfile.TemporaryDirectory(prefix="upstream-gate-") as folder:
        shutil.copy(__file__, folder)
        write(Path(folder, "files.txt"), "\n".join(files) + "\n")
        identity = ["-c", "user.name=gate", "-c", "user.email=gate@example.com", "-c", "core.hooksPath=/dev/null"]
        for command in (["init", "-q"], ["add", "-A"], [*identity, "commit", "-qm", "gate"]):
            run(["git", *command], cwd=Path(folder))
        lost, give_up = 0, time.time() + PATIENCE
        for host in itertools.cycle(hosts):
            log = run(["compute-run", "--host", host, "--wait", "900", "--timeout", str(LIMIT), "--", "python3", Path(__file__).name, "--work", ref],
                      cwd=Path(folder), check=False, timeout=LIMIT + 1800)
            write(saved.with_suffix(f".{host}.log"), log)
            if "RESULT-END" in log:
                break
            lost += "did not start" not in log
            if lost == 2 or time.time() > give_up:
                return None
            if host == hosts[-1]:
                time.sleep(120)  # every machine is busy
    packed = "".join(re.findall(r"^RESULT (\S+)", log, re.MULTILINE))
    report = json.loads(gzip.decompress(base64.b64decode(packed))) | {"host": host}
    write(saved, json.dumps(report))
    return report


def passed_again(name: str, rows: dict[str, list[str]]) -> bool:
    """Whether a second run of its file cleared a new failure (a bare file name: the file did not finish)."""
    if "::" in name:
        return rows.get(name, [""])[0] == "passed"
    return name not in rows and any(test.startswith(name + "::") for test in rows)


def reason(detail: str) -> str:
    """One line of the failure for the list, without this run's temp paths."""
    return re.sub(r"/(?:var/)?tmp/[^\s'\"]*", "TEMP", " ".join(detail.split()))[:120]


def verdict(rows: dict[str, list[str]], known: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(new failures with their message, known failures that passed now)."""
    new = {name: detail for name, (outcome, detail) in rows.items() if outcome == "failed" and name not in known}
    return dict(sorted(new.items())), sorted(name for name, why in known.items() if rows.get(name, [""])[0] == "passed" and not why.startswith(UNSTABLE))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="the upstream tag or commit that was merged (default: the recorded one)")
    parser.add_argument("--list", action="store_true", help="print the selected files and stop")
    parser.add_argument("--record", action="store_true", help=f"write the failures of this run to {KNOWN}")
    parser.add_argument("--own-only", action="store_true", help="leave the covering group out")
    parser.add_argument("--part-size", type=int, default=250, help="test files per machine (default: 250)")
    parser.add_argument("--jobs", type=int, default=10, help="machines at the same time (default: 10; Boat starts at most 12 a minute)")
    parser.add_argument("--hosts", default="boat,colab", help="Linux machines of compute-run, tried in this order (default: boat,colab)")
    parser.add_argument("--out", type=Path, help="where finished parts are kept (default: ~/.cache/hermes-upstream-gate/COMMIT)")
    parser.add_argument("--work", metavar="REF", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.work:
        return work(args.work)
    if sys.version_info < (3, 14):  # the sources it reads use 3.14 syntax
        os.execvp("uv", ["uv", "run", "-q", "--no-project", "--python", "3.14", __file__, *sys.argv[1:]])
    listed = json.loads(read(REPO / KNOWN)) if (REPO / KNOWN).exists() else {"base": "", "known": {}}
    base = git("rev-parse", f"{args.base or listed['base']}^{{commit}}").strip()
    ref = git("rev-parse", "HEAD").strip()
    own, covering = select(base)
    print(f"{len(own)} fork-owned files, {len(covering)} upstream files that cover fork changes, base {base[:12]}, commit {ref[:12]}")
    if args.list:
        print(*own, *(f"{name}  <- {', '.join(sorted(why)[:4])}" for name, why in covering.items()), sep="\n")
        return 0
    if not git("branch", "-r", "--contains", ref).strip():
        parser.error("push this commit first: the test machines clone it from GitHub")
    files = own + ([] if args.own_only else list(covering))
    count = -(-len(files) // args.part_size)
    out = args.out or Path.home() / ".cache/hermes-upstream-gate" / ref[:12]
    out.mkdir(parents=True, exist_ok=True)
    rows: dict[str, list[str]] = {}
    lost, spent, started = [], 0, time.time()
    plan = hashlib.sha256("\n".join(files).encode()).hexdigest()[:8]
    pool = concurrent.futures.ThreadPoolExecutor(args.jobs)
    parts = {pool.submit(run_part, files[at::count], ref, out / f"{plan}-{at + 1}-of-{count}.json", args.hosts.split(",")): at + 1
             for at in range(count)}
    for done in concurrent.futures.as_completed(parts):
        report = done.result()
        if report is None:
            lost.append(parts[done])
            print(f"part {parts[done]}/{count}: no result, see {out}", flush=True)
            continue
        rows |= report["rows"]
        spent += report["seconds"]
        print(f"part {parts[done]}/{count}: {len(report['rows'])} tests, {report['seconds']} s on {report['host']}, {report['workers']} workers", flush=True)
    new, passed = verdict(rows, listed["known"])
    # A new failure must repeat. One that does not is printed, never dropped: a merge can bring a race too.
    shaky: dict[str, str] = {}
    suspects = sorted({name.split("::")[0] for name in new})
    if 0 < len(suspects) <= args.part_size:
        again = run_part(suspects, ref, out / f"{plan}-again-{hashlib.sha256(chr(10).join(suspects).encode()).hexdigest()[:8]}.json", args.hosts.split(","))
        if again is None:
            lost.append(0)
        else:
            shaky = {name: detail for name, detail in new.items() if passed_again(name, again["rows"])}
            new = {name: detail for name, detail in new.items() if name not in shaky}
    print(f"\n{len(rows)} tests, {spent // 60} machine minutes, {round((time.time() - started) / 60)} minutes here")
    if passed:
        print(f"\n{len(passed)} known failures pass now; --record takes them off the list:", *passed, sep="\n  ")
    for title, names in (("FAILED ONCE, then passed alone; look for a race, --record lists them as unstable", shaky), ("NEW failures", new)):
        if names:
            print(f"\n{title} ({len(names)}):", *(f"{name}\n      {' '.join(detail.split())[:200]}" for name, detail in names.items()), sep="\n  ")
    if lost:
        print(f"\nINCOMPLETE: parts {sorted(lost)} gave no result (0 is the second run). Run the same command again.")
        return 2
    if args.record:
        failed = {name: why for name, why in listed["known"].items() if why.startswith(UNSTABLE) and (name in rows or name in files)}
        failed |= {name: listed["known"].get(name) or reason(detail) for name, (outcome, detail) in rows.items() if outcome == "failed"}
        failed = dict(sorted((failed | dict.fromkeys(shaky, f"{UNSTABLE}, failed 1 of 2 runs")).items()))
        write(REPO / KNOWN, json.dumps({"base": base, "commit": ref, "known": failed}, indent=1, ensure_ascii=False) + "\n")
        print(f"\nrecorded {len(failed)} known failures in {KNOWN}")
        return 0
    print("\nRED" if new else "\nGREEN: no new failures")
    return 1 if new else 0


if __name__ == "__main__":
    try:
        code = main()
    except KeyboardInterrupt:
        os._exit(130)  # the other parts must not start
    sys.exit(code)
