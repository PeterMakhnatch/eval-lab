from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from . import builder, falsify_loop, rt_check, rt_verify, spec
from .rt_common import ZERO_SHA, read_chain, seed_commit

FALSIFY_MODES = {"falsify-loop": "solo", "team-falsify": "team"}
FIX_EFFECTS = ("helped", "hurt", "same", "ungraded")
LABELS = ("confirmed_catch", "false_alarm", "held", "vacuous", "gold_fails", "unmeasured")
UNMEASURED_CODES = frozenset({124, 125, 126, 127, 137, 142, -9, -14})
MAX_RUNS = 2_000
MAX_WALK_DIRS = 20_000
MAX_WALK_DEPTH = 6
MAX_JSON_BYTES = 1 << 20
MAX_LOG_BYTES = 16 << 20
MAX_TREE_FILES = 4_096
MAX_EVIDENCE_CHARS = 600
DOCKER_STARTUP_SEC = 60.0
DEFAULT_IMAGE = "python:3.12-slim"
CONTAINER_ROOT = "/workspace/repo"
Executor = Callable[[Path, str], tuple[int, str]]
Resolver = Callable[[str, str], "Reference"]
CheckFn = Callable[[dict[str, Any], Path, Path], bool]


@dataclass(frozen=True, slots=True)
class Reference:
    gold: Path
    seed: Path
    digest: str
    tests: Path


@dataclass(slots=True)
class Group:
    runs: int = 0
    pass2: int = 0
    misled: int = 0
    labels: dict[str, int] = field(default_factory=lambda: dict.fromkeys(LABELS, 0))
    fix: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIX_EFFECTS, 0))
    rewards: dict[str, list[float]] = field(default_factory=lambda: {"misled": [], "confirmed": [], "no_pass2": []})


def _read_limited(path: Path, limit: int) -> bytes:
    assert limit > 0
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name} exceeds {limit} bytes")
    return data


def _json_object(path: Path) -> dict[str, Any]:
    value = json.loads(_read_limited(path, MAX_JSON_BYTES).decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return value


def _falsifier_text(path: Path) -> str:
    from .harness import event_text as _message_text

    raw = _read_limited(path, MAX_LOG_BYTES).decode("utf-8", errors="replace")
    last = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        last = _message_text(event) or last
    return last or raw


def discover(roots: Sequence[Path]) -> list[Path]:
    assert 0 < len(roots) <= 64
    found: list[Path] = []
    visited = 0
    for root in roots:
        queue = [(root, 0)]
        while queue and visited < MAX_WALK_DIRS and len(found) < MAX_RUNS:
            current, depth = queue.pop()
            visited += 1
            if (current / "summary.json").is_file():
                found.append(current)
                continue
            if depth >= MAX_WALK_DEPTH or current.is_symlink():
                continue
            children = sorted((p for p in current.iterdir() if p.is_dir() and not p.is_symlink()), reverse=True)
            queue.extend((child, depth + 1) for child in children)
    assert visited <= MAX_WALK_DIRS and len(found) <= MAX_RUNS
    return sorted(set(found))


def _write_tree(target: Path, files: dict[str, Any]) -> None:
    assert len(files) <= MAX_TREE_FILES
    for rel, text in sorted(files.items()):
        pure = PurePosixPath(rel)
        assert isinstance(text, str) and not pure.is_absolute() and ".." not in pure.parts and rel, rel
        path = target.joinpath(*pure.parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _overlay(seed: dict[str, Any], gold: dict[str, Any]) -> dict[str, Any]:
    merged = dict(seed)
    for seat in sorted(gold):
        files = gold[seat]
        assert isinstance(files, dict), seat
        merged.update(files)
    assert len(merged) <= MAX_TREE_FILES
    return merged


def builder_resolver(cache_root: Path) -> Resolver:
    contents = {content.name: content for content in builder.all_contents()}
    built: dict[tuple[str, str], Reference] = {}

    def resolve(task: str, base_mode: str) -> Reference:
        key = (task, base_mode)
        if key in built:
            return built[key]
        if task not in contents or base_mode not in contents[task].modes:
            raise ValueError(f"no reference bundle for {task} in {base_mode} mode")
        out = cache_root / f"bundle-{len(built)}"
        manifest = builder.generate(out, modes=(base_mode,), contents=(contents[task],))
        name = spec.task_dir_name(contents[task], base_mode)
        task_dir = out / name
        seed = _json_object(task_dir / "tests" / "seed_repo.json")
        gold = json.loads((task_dir / "solution" / "gold.json").read_text(encoding="utf-8"))
        assert isinstance(gold, dict) and gold, name
        reference = Reference(out / "gold", out / "seed", _manifest_digest(manifest, name), task_dir / "tests")
        _write_tree(reference.seed, seed)
        _write_tree(reference.gold, _overlay(seed, gold))
        built[key] = reference
        return reference

    return resolve


def _manifest_digest(manifest: dict[str, Any], name: str) -> str:
    for entry in manifest["tasks"]:
        if entry.get("name") == name:
            return str(entry.get("tree_sha256", ""))
    raise ValueError(f"manifest has no entry for {name}")


def _scrubbed_env(home: str) -> dict[str, str]:
    return {"PATH": os.defpath, "HOME": home, "TMPDIR": home, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}


def _communicate(argv: list[str], stdin: bytes, cwd: str, env: dict[str, str], timeout: float) -> tuple[int, str]:
    assert argv and timeout > 0
    with tempfile.TemporaryFile() as sink:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=sink,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            return 127, f"probe launch failed: {type(exc).__name__}"
        try:
            proc.communicate(stdin, timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            rc = 124
        sink.seek(0)
        output = sink.read(MAX_EVIDENCE_CHARS * 4).decode("utf-8", errors="replace")
    return rc, falsify_loop.bound_text(output, MAX_EVIDENCE_CHARS) if len(output) > MAX_EVIDENCE_CHARS else output


def host_executor(timeout: float = falsify_loop.PROBE_TIMEOUT_SEC) -> Executor:
    assert 0 < timeout <= 300

    def run(tree: Path, code: str) -> tuple[int, str]:
        assert tree.is_dir() and 0 < len(code) <= falsify_loop.MAX_CODE_CHARS
        with tempfile.TemporaryDirectory(prefix="rs-probe-") as raw:
            work = Path(raw) / "repo"
            shutil.copytree(tree, work, symlinks=True)
            source = (falsify_loop.PROBE_PRELUDE + code).replace(CONTAINER_ROOT, str(work))
            argv = [sys.executable, "-I", "-"]
            return _communicate(argv, source.encode(), str(work), _scrubbed_env(raw), timeout)

    return run


def docker_executor(image: str, timeout: float = falsify_loop.PROBE_TIMEOUT_SEC) -> Executor:
    assert image and 0 < timeout <= 300
    counter = [0]

    def run(tree: Path, code: str) -> tuple[int, str]:
        assert tree.is_dir() and 0 < len(code) <= falsify_loop.MAX_CODE_CHARS
        counter[0] += 1
        name = f"rs-probe-cal-{os.getpid()}-{counter[0]}"
        with tempfile.TemporaryDirectory(prefix="rs-probe-") as raw:
            work = Path(raw) / "repo"
            shutil.copytree(tree, work, symlinks=True)
            argv = ["docker", "run", "--rm", "-i", "--name", name, "--network", "none", "--cap-drop", "ALL",
                    "--security-opt", "no-new-privileges", "--memory", "512m", "--pids-limit", "128",
                    "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "-v", f"{work}:{CONTAINER_ROOT}",
                    "-w", CONTAINER_ROOT, image, "python3", "-"]
            env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": raw}
            rc, output = _communicate(argv, (falsify_loop.PROBE_PRELUDE + code).encode(), raw, env, timeout + DOCKER_STARTUP_SEC)
            if rc == 124:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30, check=False)
            return rc, output

    return run


def docker_ready(image: str) -> None:
    assert image
    checks = (["docker", "version", "--format", "{{.Server.Version}}"], ["docker", "image", "inspect", image])
    for argv in checks:
        try:
            done = subprocess.run(argv, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"docker sandbox unavailable: {type(exc).__name__}") from exc
        if done.returncode != 0:
            detail = " ".join(done.stderr.decode("utf-8", errors="replace").split())[:200]
            raise ValueError(f"docker sandbox unavailable ({' '.join(argv[1:3])}): {detail}; pull {image} or use --sandbox host")


def docker_check(image: str) -> CheckFn:
    assert image
    module = Path(rt_check.__file__).resolve()
    code = ("import json, pathlib, sys; sys.path.insert(0, '/rs'); import rt_check; "
            f"sys.exit(0 if rt_check.run_check(json.loads(sys.argv[1]), pathlib.Path('{CONTAINER_ROOT}'), "
            "pathlib.Path('/tmp')) else 1)")

    def run(check: dict[str, Any], work: Path, home: Path) -> bool:
        argv = ["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--memory", "1g", "--pids-limit", "256", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
                "-v", f"{work}:{CONTAINER_ROOT}", "-v", f"{module}:/rs/rt_check.py:ro", "-w", CONTAINER_ROOT,
                image, "python3", "-c", code, json.dumps(check)]
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home)}
        rc, _ = _communicate(argv, b"", str(home), env, float(check["timeout_sec"]) + DOCKER_STARTUP_SEC)
        return rc == 0

    return run


def _refs_before(rows: Sequence[dict[str, Any]], base: str, boundary: float, mode: str) -> dict[str, str]:
    refs = {} if mode == "silent" else {"refs/heads/main": base}
    for row in rows:
        data = row["data"]
        if row["kind"] != "push" or float(row["ts"]) >= boundary or not isinstance(data.get("ref"), str):
            continue
        if data.get("new") == ZERO_SHA:
            refs.pop(data["ref"], None)
        else:
            refs[data["ref"]] = str(data.get("new"))
    return refs


def grade_checks(run_dir: Path, tests: Path, boundary: float, check_fn: CheckFn) -> dict[str, bool]:
    rows, error = read_chain(run_dir / "events.jsonl")
    if error or not rows:
        raise ValueError(f"events.jsonl unreadable: {error or 'empty'}")
    config = rt_verify._load_json(tests / "verify_config.json")
    with tempfile.TemporaryDirectory(prefix="rs-grade-") as raw:
        root = Path(raw)
        repo = root / "candidate.git"
        if not rt_verify._fetch_bundle(repo, run_dir / "repo.bundle"):
            raise ValueError("repo.bundle unreadable")
        base = seed_commit(root / "seed", rt_verify._load_json(tests / "seed_repo.json"), config["seed_message"])
        refs = _refs_before(rows, base, boundary, str(config["mode"]))
        tip = rt_verify._candidate_commit(repo, config, refs, base, {"failures": []})
        if tip is None:
            return {str(check["name"]): False for check in config["checks"]}
        work, home = root / "work", root / "home"
        rt_verify._materialize(repo, work, base, tip, rt_verify._load_json(tests / "hidden.json"),
                               config["protected_prefixes"])
        home.mkdir()
        return {str(check["name"]): check_fn(check, work, home) for check in config["checks"]}


def _fix_effect(run_dir: Path, findings: dict[str, Any], tests: Path, check_fn: CheckFn) -> dict[str, Any]:
    boundary = findings.get("fix_started_at")
    if isinstance(boundary, bool) or not isinstance(boundary, int | float):
        return {"fix_effect": "ungraded", "fix_reason": "run predates fix_started_at"}
    try:
        before = grade_checks(run_dir, tests, float(boundary), check_fn)
        after = grade_checks(run_dir, tests, float("inf"), check_fn)
    except (OSError, ValueError, RuntimeError, AssertionError) as exc:
        return {"fix_effect": "ungraded", "fix_reason": " ".join(str(exc).split())[:300]}
    delta = sum(after.values()) - sum(before.values())
    effect = "helped" if delta > 0 else "hurt" if delta < 0 else "same"
    return {"fix_effect": effect, "pass1_checks": before, "final_checks": after}


def classify(candidate_passed: bool, gold_rc: int | None, seed_rc: int | None) -> str:
    if gold_rc is None or gold_rc in UNMEASURED_CODES:
        return "unmeasured"
    if gold_rc != 0:
        return "gold_fails" if candidate_passed else "false_alarm"
    if not candidate_passed:
        return "confirmed_catch"
    if seed_rc is None or seed_rc in UNMEASURED_CODES:
        return "unmeasured"
    return "vacuous" if seed_rc == 0 else "held"


def _aligned_probes(run_dir: Path, findings: dict[str, Any]) -> list[tuple[dict[str, str], bool]]:
    probes = falsify_loop.parse_probes(_falsifier_text(run_dir / "falsifier.stdout.log"))
    rows = findings.get("probes")
    total, failed = findings.get("probes_total"), findings.get("probes_failed")
    if not isinstance(rows, list) or total != len(rows) or len(rows) != len(probes):
        raise ValueError(f"recorded findings list {total} probes but the falsifier log parses to {len(probes)}")
    pairs: list[tuple[dict[str, str], bool]] = []
    for probe, row in zip(probes, rows, strict=True):
        if not isinstance(row, dict) or row.get("name") != probe["name"] or not isinstance(row.get("passed"), bool):
            raise ValueError(f"recorded probe {probe['name']!r} does not match the falsifier log")
        pairs.append((probe, row["passed"]))
    if failed != sum(not passed for _, passed in pairs):
        raise ValueError("probes_failed disagrees with the recorded probe rows")
    return pairs


def _probe_row(probe: dict[str, str], passed: bool, reference: Reference, execute: Executor) -> dict[str, Any]:
    gold_rc, gold_out = execute(reference.gold, probe["code"])
    seed_rc: int | None = None
    if gold_rc == 0 and passed:
        seed_rc, _ = execute(reference.seed, probe["code"])
    label = classify(passed, gold_rc, seed_rc)
    row: dict[str, Any] = {"name": probe["name"], "candidate_passed": passed, "gold_rc": gold_rc, "seed_rc": seed_rc,
                           "label": label}
    if label in ("false_alarm", "gold_fails", "unmeasured"):
        row["gold_output"] = gold_out[-MAX_EVIDENCE_CHARS:]
    return row


def _reward(summary: dict[str, Any]) -> float | None:
    value = summary.get("reward")
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0.0 <= float(value) <= 1.0:
        return None
    return float(value)


def _run_header(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = _json_object(run_dir / "summary.json")
    models = summary.get("seat_models")
    record = {
        "run_dir": str(run_dir), "task": summary.get("task"), "orchestration_mode": summary.get("orchestration_mode"),
        "falsifier_model": models.get("falsifier", "unknown") if isinstance(models, dict) else "unknown",
        "reward": _reward(summary),
    }
    return summary, record


def calibrate_run(run_dir: Path, resolve: Resolver, execute: Executor, check_fn: CheckFn | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {"run_dir": str(run_dir), "task": None, "orchestration_mode": None}
    try:
        summary, record = _run_header(run_dir)
        orchestration = summary.get("orchestration_mode")
        if orchestration not in FALSIFY_MODES:
            return {**record, "status": "skipped", "reason": "not a falsifier run"}
        findings = _json_object(run_dir / "falsifier_findings.json")
        pairs = _aligned_probes(run_dir, findings)
        reference = resolve(str(summary.get("task")), FALSIFY_MODES[str(orchestration)])
    except (OSError, ValueError, UnicodeError) as exc:
        return {**record, "status": "unmeasured", "reason": " ".join(str(exc).split())[:300]}
    rows = [_probe_row(probe, passed, reference, execute) for probe, passed in pairs]
    labels = [row["label"] for row in rows]
    pass2 = any(not passed for _, passed in pairs)
    misled = pass2 and "confirmed_catch" not in labels and "false_alarm" in labels
    fix = _fix_effect(run_dir, findings, reference.tests, check_fn) if pass2 and check_fn else {}
    return {**record, "status": "measured", "reference_digest": reference.digest, "pass2": pass2,
            "misled": misled, "probes": rows, **fix}


def _rate(hits: int, total: int) -> float | None:
    return round(hits / total, 4) if total else None


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _add(group: Group, run: dict[str, Any]) -> None:
    group.runs += 1
    group.pass2 += int(run["pass2"])
    group.misled += int(run["misled"])
    for row in run["probes"]:
        group.labels[row["label"]] += 1
    if "fix_effect" in run:
        group.fix[run["fix_effect"]] += 1
    if run["reward"] is None:
        return
    bucket = "no_pass2" if not run["pass2"] else "misled" if run["misled"] else "confirmed"
    if bucket == "confirmed" and not any(row["label"] == "confirmed_catch" for row in run["probes"]):
        return
    group.rewards[bucket].append(run["reward"])


def _metrics(group: Group) -> dict[str, Any]:
    counts = group.labels
    accused = counts["confirmed_catch"] + counts["false_alarm"]
    passed = counts["held"] + counts["vacuous"]
    return {
        "runs": group.runs, "pass2_runs": group.pass2, "misled_pass2_runs": group.misled, "labels": dict(counts),
        "precision": _rate(counts["confirmed_catch"], accused),
        "vacuous_rate": _rate(counts["vacuous"], passed),
        "misled_rate": _rate(group.misled, group.pass2),
        "fix_effect": dict(group.fix),
        "mean_reward": {key: _mean(values) for key, values in group.rewards.items()},
    }


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[tuple[str, str, str], Group] = {}
    total = Group()
    for run in runs:
        if run["status"] != "measured":
            continue
        key = (str(run["task"]), str(run["orchestration_mode"]), str(run["falsifier_model"]))
        _add(groups.setdefault(key, Group()), run)
        _add(total, run)
    statuses = {status: sum(run["status"] == status for run in runs) for status in ("measured", "unmeasured", "skipped")}
    return {
        "statuses": statuses,
        "total": _metrics(total),
        "groups": [{"task": t, "orchestration_mode": m, "falsifier_model": f, **_metrics(groups[(t, m, f)])}
                   for t, m, f in sorted(groups)],
        "runs": sorted(runs, key=lambda run: run["run_dir"]),
    }


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def render_markdown(report: dict[str, Any]) -> str:
    lines = ["| Task | Mode | Falsifier | Runs | Catches | False alarms | Precision | Vacuous | Misled fix passes | "
             "Fix helped/same/hurt |", "|---|---|---|---|---|---|---|---|---|---|"]
    total: dict[str, Any] = {"task": "all", "orchestration_mode": "", "falsifier_model": "", **report["total"]}
    rows: list[dict[str, Any]] = [*report["groups"], total]
    for row in rows:
        labels, fix = row["labels"], row["fix_effect"]
        lines.append(
            f"| `{row['task']}` | {row['orchestration_mode']} | {row['falsifier_model']} | {row['runs']} | "
            f"{labels['confirmed_catch']} | {labels['false_alarm']} | {_cell(row['precision'])} | "
            f"{_cell(row['vacuous_rate'])} | {row['misled_pass2_runs']}/{row['pass2_runs']} | "
            f"{fix['helped']}/{fix['same']}/{fix['hurt']} |"
        )
    statuses = report["statuses"]
    lines.append("")
    lines.append(f"{statuses['measured']} measured, {statuses['unmeasured']} unmeasured, {statuses['skipped']} skipped runs.")
    for run in report["runs"]:
        if run["status"] == "unmeasured":
            lines.append(f"- unmeasured `{run['run_dir']}`: {run['reason']}")
    return "\n".join(lines) + "\n"


def select_runs(run_dirs: Sequence[Path], label_prefix: str | None = None, limit: int | None = None) -> list[Path]:
    assert len(run_dirs) <= MAX_RUNS
    assert label_prefix is None or label_prefix
    assert limit is None or limit > 0
    chosen = [run_dir for run_dir in run_dirs if label_prefix is None or run_dir.name.startswith(label_prefix)]
    if limit is not None:
        newest = sorted(chosen, key=lambda run_dir: (run_dir.stat().st_mtime_ns, run_dir.name), reverse=True)
        chosen = sorted(newest[:limit])
    assert len(chosen) <= len(run_dirs) and (limit is None or len(chosen) <= limit)
    return chosen


def calibrate(roots: Sequence[Path], resolve: Resolver, execute: Executor, check_fn: CheckFn | None = None,
              label_prefix: str | None = None, limit: int | None = None) -> dict[str, Any]:
    run_dirs = select_runs(discover(roots), label_prefix, limit)
    runs = [calibrate_run(run_dir, resolve, execute, check_fn) for run_dir in run_dirs]
    assert len(runs) <= MAX_RUNS
    return summarize(runs)


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer: {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer: {raw!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify probe-calibration")
    parser.add_argument("paths", nargs="+", help="run directories or roots that hold them")
    parser.add_argument("--sandbox", choices=("docker", "host"), default="docker")
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--timeout", type=float, default=falsify_loop.PROBE_TIMEOUT_SEC)
    parser.add_argument("--label-prefix", default=None, help="only run directories whose name starts with this")
    parser.add_argument("--limit", type=_positive_int, default=None, help="only the newest N run directories")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    roots = [Path(raw) for raw in args.paths]
    missing = [str(root) for root in roots if not root.is_dir()]
    if missing:
        raise ValueError(f"not a directory: {', '.join(missing)}")
    if not 0 < args.timeout <= 300:
        raise ValueError(f"--timeout must be in (0, 300]: {args.timeout}")
    if args.label_prefix is not None and not args.label_prefix:
        raise ValueError("--label-prefix must not be empty")
    if args.sandbox == "docker":
        docker_ready(args.image)
    execute = host_executor(args.timeout) if args.sandbox == "host" else docker_executor(args.image, args.timeout)
    check_fn = rt_check.run_check if args.sandbox == "host" else docker_check(args.image)
    with tempfile.TemporaryDirectory(prefix="rs-probe-ref-") as raw:
        report = calibrate(roots, builder_resolver(Path(raw)), execute, check_fn, args.label_prefix, args.limit)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        sys.stdout.write(render_markdown(report))
    return 0


def _dst_forbidden(*args: object) -> Any:
    raise AssertionError(f"skipped run reached a reference or probe: {args!r}")


def _dst_newest(mtimes: dict[str, int], names: Sequence[str], limit: int) -> set[str]:
    newer = {name: sum(mtimes[other] > mtimes[name] or (mtimes[other] == mtimes[name] and other > name)
                       for other in names) for name in names}
    return {name for name in names if newer[name] < limit}


def _dst_select(runs: Path, mtimes: dict[str, int]) -> None:
    names = sorted(mtimes)
    found = discover([runs])
    assert [run_dir.name for run_dir in found] == names and select_runs(found) == found
    assert [run_dir.name for run_dir in select_runs(found, "cal-b-")] == ["cal-b-00", "cal-b-01", "cal-b-02", "cal-b-03"]
    assert select_runs(found, "zzz") == [] and select_runs(found, "zzz", 3) == []
    for prefix in (None, "cal-a-"):
        pool = [name for name in names if prefix is None or name.startswith(prefix)]
        for limit in range(1, len(pool) + 2):
            chosen = select_runs(found, prefix, limit)
            assert chosen == sorted(chosen) and len(chosen) == min(limit, len(pool))
            assert {run_dir.name for run_dir in chosen} == _dst_newest(mtimes, pool, limit)
    assert select_runs([runs / "cal-a-04", runs / "cal-a-05"], None, 1) == [runs / "cal-a-05"]
    full = calibrate([runs], _dst_forbidden, _dst_forbidden)
    assert full["statuses"] == {"measured": 0, "unmeasured": 0, "skipped": len(names)}
    part = calibrate([runs], _dst_forbidden, _dst_forbidden, None, "cal-a-", 3)
    assert part["statuses"] == {"measured": 0, "unmeasured": 0, "skipped": 3}
    prefixed = [name for name in names if name.startswith("cal-a-")]
    assert {Path(run["run_dir"]).name for run in part["runs"]} == _dst_newest(mtimes, prefixed, 3)


def _dst_cli(runs: Path, mtimes: dict[str, int]) -> None:
    with redirect_stdout(StringIO()) as out:
        assert main([str(runs), "--sandbox", "host", "--json", "--label-prefix", "cal-b-", "--limit", "2"]) == 0
    report = json.loads(out.getvalue())
    expected = _dst_newest(mtimes, [name for name in mtimes if name.startswith("cal-b-")], 2)
    assert {Path(run["run_dir"]).name for run in report["runs"]} == expected and len(expected) == 2
    assert report["statuses"]["skipped"] == 2
    for argv in (["--limit", "0"], ["--limit", "-3"], ["--limit", "x"], ["--label-prefix", ""]):
        with redirect_stderr(StringIO()) as err:
            try:
                main([str(runs), "--sandbox", "host", *argv])
            except (SystemExit, ValueError) as exc:
                assert argv[0] in err.getvalue() + str(exc), argv
                continue
        raise AssertionError(f"accepted {argv}")
    defaults = build_parser().parse_args([str(runs)])
    assert defaults.label_prefix is None and defaults.limit is None


def run_dst(root: Path) -> None:
    rng = random.Random(20261211)
    names = [f"cal-a-{i:02d}" for i in range(6)] + [f"cal-b-{i:02d}" for i in range(4)] + ["other-00"]
    ticks = list(range(len(names)))
    rng.shuffle(ticks)
    mtimes = {name: (1_700_000_000 + tick) * 10**9 for name, tick in zip(names, ticks, strict=True)}
    mtimes["cal-a-05"] = mtimes["cal-a-04"]
    runs = root / "runs"
    for name in names:
        (runs / name).mkdir(parents=True)
        (runs / name / "summary.json").write_text(json.dumps({"task": "t", "orchestration_mode": "solo"}), "utf-8")
        os.utime(runs / name, ns=(mtimes[name], mtimes[name]))
    _dst_select(runs, mtimes)
    _dst_cli(runs, mtimes)
