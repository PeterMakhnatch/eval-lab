from __future__ import annotations

import ast
import contextlib
import os
import random
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from repo_suites import _supervisor  # noqa: E402

SIMULATIONS: dict[str, tuple[str, ...]] = {
    "worldwatch": ("worldwatch.sim check",),
    "cooperseats": ("cooperseats.sim check",),
    "tidegauge": ("tidegauge.sim check",),
    "muster": ("muster.sim check", "muster.lab.sim check"),
    "campaign": ("campaign.sim check",),
    "coordkit": ("coordkit.sim check",),
    "seatcore": ("seatcore.sim check",),
    "asyncode_harbor": ("asyncode_harbor.cli sim",),
    "midgame": ("midgame.sim check",),
    "mixswarm": ("mixswarm.sim check",),
    "shorthanded": ("shorthanded.sim check",),
}
ALWAYS = "repo_suites"
KNOWN = (ALWAYS, *SIMULATIONS)
NOT_CHECKED = ("muster/tasks",)
EVERYTHING = frozenset({"pyproject.toml", "scripts/gate", "scripts/gates/scope.py"})
SUITE_CORE = frozenset({"repo_suites/sim_regressions.json", *(f"repo_suites/{name}.py" for name in (
    "sim", "controls", "rt_hub", "rt_common", "rt_coord", "rt_verify", "builder", "spec", "docker_smoke", "runner", "_supervisor", "_job"))})
MAX_OUTPUT = 1 << 20
USAGE = """usage: scope.py select [--full] < NUL_ENDED_PATHS   print the repo_suites options, then the packages to check
       scope.py run PACKAGES SUITE_OPTION...      run their simulations in parallel
       scope.py check [RECORD]                    simulate the gate itself, and then write the completion record"""


def suites(paths: set[str], full: bool) -> str:
    if full or paths & (EVERYTHING | SUITE_CORE):
        return "--full"
    stems = sorted(path.removeprefix("repo_suites/").removesuffix(".py") for path in paths
                   if path.startswith("repo_suites/suite_") and path.endswith(".py") and path.count("/") == 1
                   and path != "repo_suites/suite_linter.py")
    if not stems:
        return "--fast"
    try:
        from repo_suites.builder import suite_owners
        owners = suite_owners()
    except (ImportError, AttributeError, AssertionError):
        return "--full"
    matches = [[name for name in owners if stem == name or stem.startswith(name + "_")] for stem in stems]
    if not all(matches):
        return "--full"
    return f"--fast --tasks {','.join(sorted({owners[max(match, key=len)] for match in matches}))}"


def _loaded(path: Path, wanted: Sequence[bytes]) -> set[str]:
    source = path.read_bytes()
    if not any(name in source for name in wanted):
        return set()
    names: set[str] = set()
    for node in ast.walk(ast.parse(source, str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            names.add(node.module)
        elif isinstance(node, ast.List | ast.Tuple):
            values = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
            names.update(name for flag, name in pairwise(values) if flag == "-m" and isinstance(name, str))
    return {name.partition(".")[0] for name in names}


def _uses(root: Path, package: str) -> set[str]:
    used: set[str] = set()
    others = [name.encode() for name in KNOWN if name != package]
    for folder, names, files in (root / package).walk():
        names[:] = [name for name in names if (folder / name).relative_to(root).as_posix() not in NOT_CHECKED]
        used.update(*(_loaded(folder / name, others) for name in files if name.endswith(".py")))
    return used


def packages(root: Path, paths: set[str], full: bool) -> tuple[str, ...]:
    full = full or bool(paths & EVERYTHING)
    touched = {path.partition("/")[0] for path in paths if "/" in path}
    names = {path.parent.name for path in root.glob("*/__init__.py")} if full else touched
    unlisted = sorted(name for name in names.difference(KNOWN) if (root / name / "__init__.py").is_file())
    if unlisted:
        raise SystemExit(f"gate: add {', '.join(unlisted)} to SIMULATIONS in scripts/gates/scope.py")
    if full:
        return tuple(SIMULATIONS)
    reached = touched.intersection(KNOWN)
    uses = {package: _uses(root, package) for package in KNOWN} if reached else {}
    for _ in uses:
        reached |= {package for package, used in uses.items() if used & reached}
    return tuple(name for name in SIMULATIONS if name in reached)


def _report(job: _supervisor.Job, code: int, seconds: float, log: Path) -> None:
    lines = ["gate: the output of this simulation could not be read"]
    with contextlib.suppress(OSError), log.open("rb") as stream:
        stream.seek(max(0, log.stat().st_size - MAX_OUTPUT))
        lines = stream.read().decode("utf-8", errors="replace").splitlines()
    print(f"gate: {job.name} {'passed' if code == 0 else f'FAILED with exit code {code}'} in {seconds:.0f} s", flush=True)
    print("\n".join(lines if code else lines[-1:]), flush=True)


def simulate(names: Sequence[str], options: Sequence[str]) -> int:
    assert set(names) <= set(SIMULATIONS) and options, (names, options)
    jobs = [_supervisor.simulation(ALWAYS, f"{ALWAYS}.sim", "replay", options)]
    for module, *arguments in (command.split() for name in names for command in SIMULATIONS[name]):
        jobs.append(_supervisor.simulation(module, module, "main", arguments))
    if "--full" in options:
        jobs.append(_supervisor.Job("scope.py", ("uv", "run", "--no-sync", "python", "scripts/gates/scope.py", "check"), True))
    workers = max(2, (os.cpu_count() or 4) // 2)
    print(f"gate: simulations (at most {workers} at the same time): {', '.join(job.name for job in jobs)}", flush=True)
    codes, code = _supervisor.run(jobs, "rs-gate-", workers, _report)
    failed = sorted(name for name, each in codes.items() if each)
    if failed:
        print(f"gate: failed or stopped: {', '.join(failed)}", file=sys.stderr)
    elif code:
        print(f"gate: stopped with exit code {code} when all simulations had ended", file=sys.stderr)
    return code


SEEDS = (26122205, 26122206, 26122207)
GRAPHS = 8
GATE_SECONDS = 120.0
CHECK = "scripts/gates/scope.py check"
TICK_SECONDS = 0.05
IMPORTS = (
    "import {0}\n", "import os, {0}.deep as alias\n", "from {0} import thing\n", "from {0}.deep import thing\n",
    "def late():\n    from {0} import thing\n    return thing\n", "import sys\nARGV = [sys.executable, '-B', '-m', '{0}.deep']\n",
    "ARGV = ('python', '-m', '{0}', 'sim')\n",
)
NEWCOMERS = ("caf\u00e9", "\u6a21\u62df", "new comer", "tab\tname", 'quo"te')
MENTIONS = ("TEXT = 'import {0}'\n", "from . import {0}\n", "from .{0} import thing\n", "NAMES = ['-n', '{0}']\n")
STUB = """import os, sys, tempfile, time


def main(argv=None):
    line = " ".join(["NAME", *(sys.argv[1:] if argv is None else argv)])
    with open(os.environ["GATE_LOG"], "a") as log:
        log.write(line + "\\n")
    if argv is not None:
        tempfile.mkdtemp()
    time.sleep(60 if line == os.environ["GATE_HANG"] else 0)
    if line == os.environ["GATE_EARLY"]:
        sys.exit(0)
    if line == os.environ["GATE_ABRUPT"]:
        os._exit(0)
    return 5 if line == os.environ["GATE_FAULT"] else 0


replay = main
if __name__ == "__main__":
    raise SystemExit(main())
"""
UV = """#!/bin/sh
if [ "$1 $2 $3" = "run --no-sync python" ]; then
    if [ "$5" != check ]; then shift 3; exec "$GATE_PYTHON" "$@"; fi
    if [ "$4 $5" != "$GATE_EARLY" ]; then printf 'COMPLETED' > "$6"; fi
    set -- run --no-sync python "$4" check
fi
echo "${0##*/} $*" >> "$GATE_LOG"
"""


@dataclass(frozen=True)
class Play:
    name: str
    change: Callable[[], None]
    names: Sequence[str] = ()
    options: str = "--fast"
    args: Sequence[str] = ()
    fault: str = ""
    hang: str = ""
    early: str = ""
    abrupt: str = ""
    refused: str = ""


def _write(root: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _random_imports(root: Path, rng: random.Random) -> dict[str, tuple[str, ...]]:
    users: dict[str, set[str]] = {name: {name} for name in KNOWN}
    files = {f"{name}/__init__.py": "" for name in KNOWN}
    files["muster/tasks/family/run.py"] = "".join(f"import {name}\n" for name in KNOWN)
    for user in KNOWN:
        others = [name for name in KNOWN if name != user]
        used = rng.sample(others, rng.choice((0, 0, 1, 2)))
        for name in others:
            text = rng.choice(IMPORTS if name in used else MENTIONS).format(name)
            files[f"{user}/{rng.choice(('', 'inner/'))}{name}_user.py"] = text
            users[name] |= {user} if name in used else set()
    for middle in KNOWN:
        for name in KNOWN:
            users[name] |= users[middle] if middle in users[name] else set()
    _write(root, files)
    return {name: tuple(item for item in SIMULATIONS if item in found) for name, found in users.items()}


def _check_imports(root: Path, rng: random.Random) -> None:
    users = _random_imports(root, rng)
    _write(root, {"newcomer/__init__.py": ""})
    for name, found in users.items():
        assert packages(root, {f"{name}/a/b.txt", "README.md", "src/evallab/muster.py"}, False) == found, (name, found)
    assert packages(root, {"README.md", "newcomer.py", "muster"}, False) == ()
    for paths, full in (({"newcomer/a.py"}, False), ({"scripts/gate"}, False), (set[str](), True)):
        try:
            packages(root, paths, full)
        except SystemExit as error:
            assert "add newcomer to SIMULATIONS" in str(error)
            continue
        raise AssertionError((paths, full, "an unlisted package was accepted"))


def _repository(root: Path, rng: random.Random) -> dict[str, tuple[str, ...]]:
    from repo_suites.rt_common import run_git

    repo = root / "repo"
    users = _random_imports(repo, rng)
    stubs = {"repo_suites/__main__.py": ALWAYS, "repo_suites/sim.py": f"{ALWAYS} sim", "tools/check_tigerstyle_multiagent.py": "tigerstyle"}
    for module in (command.split()[0] for commands in SIMULATIONS.values() for command in commands):
        stubs[f"{module.replace('.', '/')}.py"] = module
    files = {path: STUB.replace("NAME", name) for path, name in stubs.items()}
    for name in ("scripts/gate", "scripts/gates/scope.py", "repo_suites/_supervisor.py", "repo_suites/_job.py"):
        files[name] = (ROOT / name).read_text(encoding="utf-8")
    files[".gitignore"] = "__pycache__/\n"
    files["repo_suites/builder.py"] = "def suite_owners():\n    return {'suite_api': 'api-task', 'suite_api_v2': 'second-task'}\n"
    files.update(dict.fromkeys(["pyproject.toml", "muster/lab/__init__.py", *(f"{name}/old.txt" for name in (*KNOWN, "scripts", "."))], ""))
    _write(repo, files)
    fake = UV.replace("COMPLETED", _supervisor.COMPLETED.decode().replace("\n", "\\n"))
    _write(root / "bin", {"uv": fake, "uvx": fake})
    for tool in (root / "bin").iterdir():
        tool.chmod(0o755)
    for command in (["init", "--quiet"], ["add", "--all"], ["commit", "--quiet", "--message", "base"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        run_git(command, cwd=repo)
    return users


def _gate(root: Path, play: Play) -> tuple[int, list[str], list[str], str]:
    from repo_suites.rt_common import git_env

    log, temp, output = root / "log", root / "tmp", root / "output"
    temp.mkdir(exist_ok=True)
    log.write_text("", encoding="utf-8")
    env = {**git_env("gate", "gate@example.invalid"), "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(temp),
           "GATE_LOG": str(log), "GATE_PYTHON": sys.executable, "GATE_FAULT": play.fault, "GATE_HANG": play.hang,
           "GATE_EARLY": play.early, "GATE_ABRUPT": play.abrupt}
    with output.open("wb") as stream:
        gate = subprocess.Popen(["bash", "scripts/gate", *play.args], cwd=root / "repo", env=env, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=stream)
    try:
        for _ in range(int(GATE_SECONDS / TICK_SECONDS)):
            if gate.poll() is not None:
                break
            if play.hang in log.read_text(encoding="utf-8").splitlines():
                gate.terminate()
                break
            time.sleep(TICK_SECONDS)
        code = gate.wait(timeout=GATE_SECONDS)
    finally:
        gate.kill()
        gate.wait(timeout=GATE_SECONDS)
    left = sorted(path.name for path in temp.iterdir())
    return code, log.read_text(encoding="utf-8").splitlines(), left, output.read_text(encoding="utf-8")[-2000:]


def _change(repo: Path, folder: str, kind: str) -> None:
    from repo_suites.rt_common import run_git

    path = repo / folder / ("new.txt" if kind == "untracked" else "old.txt")
    if kind == "deleted":
        path.unlink()
    else:
        path.write_text("changed\n", encoding="utf-8")
    if kind in ("staged", "committed"):
        run_git(["add", "--all"], cwd=repo)
    if kind == "committed":
        run_git(["commit", "--quiet", "--message", "change"], cwd=repo)


def _forget_base(repo: Path, folder: str) -> None:
    from repo_suites.rt_common import run_git

    _change(repo, folder, "committed")
    unrelated = run_git(["commit-tree", "HEAD~1^{tree}", "-m", "unrelated"], cwd=repo).stdout.decode().strip()
    run_git(["update-ref", "refs/remotes/origin/main", unrelated], cwd=repo)


def _restore(repo: Path) -> None:
    from repo_suites.rt_common import run_git

    run_git(["reset", "--quiet", "--hard", "refs/remotes/origin/main"], cwd=repo)
    run_git(["clean", "--quiet", "-d", "--force"], cwd=repo)


def _play(root: Path, play: Play) -> None:
    play.change()
    code, log, left, output = _gate(root, play)
    if play.refused:
        assert code == 1 and play.refused in output and not log and not left, (play.name, code, log, left, output)
        _restore(root / "repo")
        return
    ran = sorted(line for line in log if not line.startswith(("uv", "tigerstyle ")))
    wanted = sorted(["repo_suites audit", f"repo_suites sim {play.options}", *(line for name in play.names for line in SIMULATIONS[name])])
    assert ran == wanted or (play.hang and set(ran) < set(wanted)), (play.name, {"ran": ran, "wanted": wanted}, output)
    static = [line.split() for line in log if line.startswith(("uv run --no-sync ruff check ", "uvx ty@"))]
    assert len(static) == 2 and all([word for word in line if word in SIMULATIONS] == list(play.names) for line in static), (play.name, static)
    assert ("uv run --no-sync python scripts/gates/scope.py check" in log) == (play.options == "--full"), (play.name, log)
    expected = 128 + signal.SIGTERM if play.hang else 5 if play.fault else _supervisor.INCOMPLETE if play.early or play.abrupt else 0
    assert (code, left) == (expected, []), (play.name, {"code": code, "expected": expected, "left": left}, output)
    _restore(root / "repo")


def _check_gate(root: Path, rng: random.Random) -> int:
    users = _repository(root, rng)
    repo, every, fast = root / "repo", tuple(SIMULATIONS), f"{ALWAYS} sim --fast"
    kinds = ["changed", "staged", "untracked", "deleted", "committed"]
    broken, stuck = rng.sample(every, 2)
    newcomer = rng.choice(NEWCOMERS)
    plays = [Play(f"{name} {kind}", partial(_change, repo, name, kind), users[name]) for name in users for kind in rng.sample(kinds, 1)]
    plays.extend([
        Play("a file at the top", partial(_change, repo, ".", "changed")),
        Play("another script", partial(_change, repo, "scripts", "changed")),
        Play("a suite", partial(_write, repo, {"repo_suites/suite_api_v2_checks.py": ""}), users[ALWAYS], "--fast --tasks second-task"),
        Play("an unknown suite", partial(_write, repo, {"repo_suites/suite_other.py": ""}), users[ALWAYS], "--full"),
        Play("a core module", partial(_write, repo, {"repo_suites/controls.py": ""}), users[ALWAYS], "--full"),
        Play("a recorded seed", partial(_write, repo, {"repo_suites/sim_regressions.json": "[]\n"}), users[ALWAYS], "--full"),
        Play("no common commit", partial(_forget_base, repo, broken), every, "--full"),
        Play("an unlisted package", partial(_write, repo, {f"{newcomer}/__init__.py": ""}), refused=f"add {newcomer} to SIMULATIONS"),
        Play("the project file", partial(_write, repo, {"pyproject.toml": "[project]\n"}), every, "--full"),
        Play("the full gate", partial(_change, repo, ".", "untracked"), every, "--full", ("--full",)),
        Play(f"{broken} fails", partial(_change, repo, broken, "changed"), users[broken], fault=rng.choice(SIMULATIONS[broken])),
        Play(f"{stuck} stopped", partial(_change, repo, stuck, "changed"), users[stuck], hang=rng.choice([fast, *SIMULATIONS[stuck]])),
    ])
    early, abrupt = rng.sample(every, 2)
    plays.extend([
        Play(f"{early} ends early", partial(_change, repo, early, "changed"), users[early], early=rng.choice([fast, *SIMULATIONS[early]])),
        Play(f"{abrupt} ends abruptly", partial(_change, repo, abrupt, "changed"), users[abrupt], abrupt=rng.choice([fast, *SIMULATIONS[abrupt]])),
        Play("the simulation of the gate ends early", partial(_change, repo, ".", "untracked"), every, "--full", ("--full",), early=CHECK),
    ])
    for play in rng.sample(plays, len(plays)):
        _play(root, play)
    return len(plays)


def check() -> int:
    gates = 0
    for seed in SEEDS:
        rng = random.Random(seed)
        with TemporaryDirectory(prefix="gate-scope-") as raw:
            root = Path(raw).resolve()
            for trial in range(GRAPHS):
                _check_imports(root / f"graph-{trial}", rng)
            gates += _check_gate(root / "gate", rng)
    print(f"scope.py check: {len(SEEDS) * GRAPHS} import graphs and {gates} gate runs passed on seeds {list(SEEDS)}")
    return 0


def main(argv: Sequence[str]) -> int:
    command, rest = (argv[0], list(argv[1:])) if argv else ("", [])
    if command == "select" and rest in ([], ["--full"]):
        paths = {os.fsdecode(path) for path in sys.stdin.buffer.read().split(b"\0") if path}
        print(suites(paths, bool(rest)), " ".join(packages(ROOT, paths, bool(rest))), sep="\n")
        return 0
    if command == "run" and len(rest) >= 2:
        return simulate(rest[0].split(), rest[1:])
    if command == "check" and len(rest) <= 1:
        records = [_supervisor.take_record(argument, (sys.argv, sys.orig_argv), os.environ) for argument in rest]
        code = check()
        if records and code == 0:
            _supervisor.complete(records[0])
        return code
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
