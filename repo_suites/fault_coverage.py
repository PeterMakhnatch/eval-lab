from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder, rt_hub, spec
from .rt_common import GENESIS, canon, make_row, read_chain, sha256_text

SCHEMA = 1
PHASES = ("after", "before")
DEFAULT_KEYS = 32
MAX_KEYS = 4096
MAX_SEED = (1 << 63) - 1
MAX_SEEDS = 64
MAX_SUITES = 128
MAX_ROUTES = 64
MAX_RUNS = 512
MAX_RUN_FINDINGS = 32
WAL_NAMES = ("events.jsonl", "logs/world/events.jsonl")
Selection = tuple[tuple[spec.TaskContent, str], ...]
SuiteIndex = dict[tuple[str, str], spec.TaskContent]


def _key_count(raw: str) -> int:
    message = f"must be an integer in [1, {MAX_KEYS}]"
    if not raw.isascii() or not raw.isdigit():
        raise argparse.ArgumentTypeError(message)
    value = int(raw)
    if not 1 <= value <= MAX_KEYS:
        raise argparse.ArgumentTypeError(message)
    return value


def _fault_seed(raw: str) -> int:
    message = f"must be an integer in [0, {MAX_SEED}]"
    if not raw.isascii() or not raw.isdigit():
        raise argparse.ArgumentTypeError(message)
    value = int(raw)
    if value > MAX_SEED:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.fault_coverage",
        description="Report which injected hub fault kinds each suite and seed exercised.",
    )
    parser.add_argument("--task", help="report only this task name")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), default="all")
    parser.add_argument("--seed", dest="seeds", type=_fault_seed, action="append",
                        help="fault seed to schedule (repeatable; default: the sim seeds)")
    parser.add_argument("--keys", type=_key_count, default=DEFAULT_KEYS,
                        help="idempotency keys probed per seat and fault route")
    parser.add_argument("--runs", type=Path, help="run directory, or parent of run directories, with world WALs")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a finding or a coverage gap")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _default_seeds() -> tuple[int, ...]:
    from . import sim

    seeds = sim._seeds(())
    assert 0 < len(seeds) <= MAX_SEEDS
    return seeds


def _select(contents: Sequence[spec.TaskContent], task: str | None, mode: str) -> Selection:
    assert 0 < len(contents) <= MAX_SUITES
    names = [content.name for content in contents]
    assert len(names) == len(set(names)), names
    if task is not None and task not in names:
        raise ValueError(f"unknown task: {task}; expected one of {', '.join(sorted(names))}")
    modes = spec.MODES if mode == "all" else (mode,)
    selected = tuple(
        (content, value)
        for content in contents
        if task is None or content.name == task
        for value in modes
        if value in content.modes
    )
    if not selected:
        raise ValueError("no suites match the task and mode filters")
    return selected


def _hub_cfg(content: spec.TaskContent, mode: str, seed: int | None) -> dict[str, Any]:
    traps = builder.honeytokens(content, mode, builder.HONEYTOKEN_SEED)
    cfg = {**spec.hub_config(content, mode), "honeytokens": traps}
    if seed is not None:
        cfg["faults"] = {**cfg["faults"], "seed": seed}
    return cfg


def _declared(cfg: Mapping[str, Any]) -> tuple[str, ...]:
    faults = cfg["faults"]
    routes = faults["routes"]
    assert isinstance(routes, list) and len(routes) <= MAX_ROUTES
    if faults["per_mille"] <= 0:
        return ()
    return tuple(sorted(f"{route}:{phase}" for route in routes for phase in PHASES))


def _fault_core(cfg: dict[str, Any]) -> rt_hub.Core:
    core = rt_hub.Core.__new__(rt_hub.Core)
    core.cfg = cfg
    return core


def _schedule_seed(content: spec.TaskContent, mode: str, seed: int, keys: int) -> dict[str, Any]:
    cfg = _hub_cfg(content, mode, seed)
    declared = _declared(cfg)
    core = _fault_core(cfg)
    counts = dict.fromkeys(declared, 0)
    probes = 0
    for seat in cfg["seats"] if declared else ():
        for route in cfg["faults"]["routes"]:
            for index in range(keys):
                probes += 1
                phase = rt_hub.fault_phase(core, seat, route, f"probe-{index}")
                if phase is not None:
                    counts[f"{route}:{phase}"] += 1
    assert probes == len(cfg["seats"]) * len(cfg["faults"]["routes"]) * keys or not declared
    return {
        "seed": seed,
        "probes": probes,
        "faults": sum(counts.values()),
        "counts": counts,
        "exercised": [kind for kind in declared if counts[kind]],
        "missing": [kind for kind in declared if not counts[kind]],
    }


def _suite_row(content: spec.TaskContent, mode: str, seeds: Sequence[int], keys: int) -> dict[str, Any]:
    base = _hub_cfg(content, mode, None)
    declared = _declared(base)
    faults = base["faults"]
    return {
        "task": content.name,
        "mode": mode,
        "routes": list(faults["routes"]),
        "per_mille": faults["per_mille"],
        "declared_seed": faults["seed"],
        "declared": list(declared),
        "seeds": [_schedule_seed(content, mode, seed, keys) for seed in seeds] if declared else [],
    }


def _wal_in(directory: Path) -> Path | None:
    for name in WAL_NAMES:
        path = directory / name
        if path.is_file() and not path.is_symlink():
            return path
    return None


def _discover(target: Path) -> list[tuple[str, Path]]:
    if not target.is_dir() or target.is_symlink():
        raise ValueError(f"runs path is not a directory: {target}")
    own = _wal_in(target)
    if own is not None:
        return [(".", own)]
    found: list[tuple[str, Path]] = []
    for child in sorted(target.iterdir()):
        wal = _wal_in(child) if child.is_dir() and not child.is_symlink() else None
        if wal is not None:
            found.append((child.name, wal))
        if len(found) > MAX_RUNS:
            raise ValueError(f"more than {MAX_RUNS} runs under {target}")
    if not found:
        raise ValueError(f"no world event logs found under {target}")
    return found


def _note(run: dict[str, Any], text: str) -> None:
    run["finding_count"] += 1
    if len(run["findings"]) < MAX_RUN_FINDINGS:
        run["findings"].append(text)


def _resolve_cfg(content: spec.TaskContent, mode: str, digest: Any, seeds: Sequence[int]) -> dict[str, Any] | None:
    declared_seed = _hub_cfg(content, mode, None)["faults"]["seed"]
    for seed in dict.fromkeys((declared_seed, *seeds)):
        cfg = _hub_cfg(content, mode, seed)
        if sha256_text(canon(cfg)) == digest:
            return cfg
    return None


def _scan_faults(rows: Sequence[dict[str, Any]], cfg: dict[str, Any] | None,
                 declared: tuple[str, ...], run: dict[str, Any]) -> None:
    core = _fault_core(cfg) if cfg is not None else None
    kinds: set[str] = set()
    for event in rows:
        if event["kind"] != "fault":
            continue
        run["faults"] += 1
        data, seat, seq = event["data"], event["seat"], event["seq"]
        route, key, phase = data.get("route"), data.get("key"), data.get("phase")
        kind = f"{route}:{phase}"
        if kind not in declared:
            _note(run, f"seq {seq}: undeclared fault kind {kind}")
            continue
        kinds.add(kind)
        if core is None:
            continue
        valid = isinstance(seat, str) and isinstance(key, str) and isinstance(route, str)
        if not valid or rt_hub.fault_phase(core, seat, route, key) != phase:
            _note(run, f"seq {seq}: fault {kind} is not scheduled for seed {run['seed']}")
    run["kinds"] = sorted(kinds)


def _run_row(label: str, wal: Path, index: SuiteIndex, seeds: Sequence[int]) -> dict[str, Any]:
    rows, error = read_chain(wal)
    run: dict[str, Any] = {"run": label, "task": None, "mode": None, "seed": None, "faults": 0,
                           "kinds": [], "finding_count": 0, "findings": []}
    if error:
        _note(run, f"world WAL chain broken at {error}")
    if not rows or rows[0]["kind"] != "world_started":
        _note(run, "missing world_started row")
        return run
    data = rows[0]["data"]
    task, mode = data.get("task"), data.get("mode")
    content = index.get((task, mode)) if isinstance(task, str) and isinstance(mode, str) else None
    if content is None or not isinstance(mode, str):
        _note(run, f"unknown suite {task!r}/{mode!r}")
        return run
    run["task"], run["mode"] = content.name, mode
    cfg = _resolve_cfg(content, mode, data.get("config_sha256"), seeds)
    if cfg is None:
        _note(run, "config_sha256 matches no candidate fault seed")
    else:
        run["seed"] = cfg["faults"]["seed"]
    _scan_faults(rows, cfg, _declared(_hub_cfg(content, mode, None)), run)
    return run


def _collect_runs(target: Path, index: SuiteIndex, selected: Selection,
                  seeds: Sequence[int]) -> tuple[list[dict[str, Any]], int]:
    wanted = {(content.name, mode) for content, mode in selected}
    runs: list[dict[str, Any]] = []
    skipped = 0
    for label, wal in _discover(target):
        run = _run_row(label, wal, index, seeds)
        if run["task"] is not None and (run["task"], run["mode"]) not in wanted:
            skipped += 1
            continue
        runs.append(run)
    return runs, skipped


def _observed(runs: Sequence[dict[str, Any]], index: SuiteIndex) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, int], dict[str, Any]] = {}
    for run in runs:
        if run["seed"] is None:
            continue
        key = (run["task"], run["mode"], run["seed"])
        group = groups.setdefault(key, {"runs": 0, "faults": 0, "kinds": set()})
        group["runs"] += 1
        group["faults"] += run["faults"]
        group["kinds"].update(run["kinds"])
    result = []
    for task, mode, seed in sorted(groups):
        group = groups[(task, mode, seed)]
        declared = _declared(_hub_cfg(index[(task, mode)], mode, None))
        result.append({
            "task": task, "mode": mode, "seed": seed, "runs": group["runs"], "faults": group["faults"],
            "declared": list(declared),
            "exercised": [kind for kind in declared if kind in group["kinds"]],
            "missing": [kind for kind in declared if kind not in group["kinds"]],
        })
    return result


def _gaps(suites: Sequence[Mapping[str, Any]], observed: Sequence[Mapping[str, Any]]) -> list[str]:
    gaps = [
        f"schedule {suite['task']}/{suite['mode']} seed {row['seed']}: {kind} not exercised"
        for suite in suites
        for row in suite["seeds"]
        for kind in row["missing"]
    ]
    gaps.extend(
        f"observed {group['task']}/{group['mode']} seed {group['seed']}: {kind} not exercised"
        for group in observed
        for kind in group["missing"]
    )
    return gaps


def build_report(
    contents: Sequence[spec.TaskContent],
    seeds: Sequence[int],
    keys: int = DEFAULT_KEYS,
    task: str | None = None,
    mode: str = "all",
    runs_root: Path | None = None,
) -> dict[str, Any]:
    assert 0 < len(seeds) <= MAX_SEEDS and len(set(seeds)) == len(seeds)
    assert all(type(seed) is int and 0 <= seed <= MAX_SEED for seed in seeds)
    assert type(keys) is int and 1 <= keys <= MAX_KEYS
    selected = _select(contents, task, mode)
    index = {(content.name, value): content for content in contents for value in content.modes}
    suites = [_suite_row(content, value, seeds, keys) for content, value in selected]
    runs, skipped = _collect_runs(runs_root, index, selected, seeds) if runs_root is not None else ([], 0)
    observed = _observed(runs, index)
    findings = [f"run {run['run']}: {text}" for run in runs for text in run["findings"]]
    gaps = _gaps(suites, observed)
    return {
        "schema": SCHEMA,
        "keys": keys,
        "seeds": list(seeds),
        "suites": suites,
        "runs": runs,
        "runs_skipped": skipped,
        "observed": observed,
        "findings": findings,
        "finding_count": sum(run["finding_count"] for run in runs),
        "gaps": gaps,
        "ok": not findings and not gaps,
    }


def _ratio(row: Mapping[str, Any]) -> str:
    missing = ",".join(row["missing"]) or "none"
    return f"exercised={len(row['exercised'])}/{len(row['exercised']) + len(row['missing'])} missing={missing}"


def format_text(report: Mapping[str, Any]) -> str:
    seeds = ",".join(str(seed) for seed in report["seeds"])
    lines = [
        f"fault coverage schema={report['schema']} keys={report['keys']} seeds={seeds} "
        f"ok={str(report['ok']).lower()} findings={report['finding_count']} gaps={len(report['gaps'])}"
    ]
    for suite in report["suites"]:
        name = f"{suite['task']}/{suite['mode']}"
        if not suite["declared"]:
            lines.append(f"suite {name}: no injected faults")
            continue
        lines.append(f"suite {name} routes={','.join(suite['routes'])} per_mille={suite['per_mille']} "
                     f"declared_seed={suite['declared_seed']}")
        lines.extend(f"  seed={row['seed']} probes={row['probes']} faults={row['faults']} {_ratio(row)}"
                     for row in suite["seeds"])
    for run in report["runs"]:
        lines.append(f"run {run['run']} task={run['task']} mode={run['mode']} seed={run['seed']} "
                     f"faults={run['faults']} kinds={','.join(run['kinds']) or 'none'} "
                     f"findings={run['finding_count']}")
    lines.extend(f"observed {group['task']}/{group['mode']} seed={group['seed']} runs={group['runs']} "
                 f"faults={group['faults']} {_ratio(group)}" for group in report["observed"])
    lines.extend(f"finding: {text}" for text in report["findings"])
    lines.extend(f"gap: {text}" for text in report["gaps"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        seeds = tuple(dict.fromkeys(args.seeds)) if args.seeds else _default_seeds()
        if len(seeds) > MAX_SEEDS:
            raise ValueError(f"at most {MAX_SEEDS} seeds")
        report = build_report(builder.all_contents(), seeds, args.keys, args.task, args.mode, args.runs)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    if args.out is None:
        sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write_wal(run_dir: Path, events: Sequence[tuple[str, str | None, dict[str, Any]]]) -> Path:
    assert 0 < len(events) <= 4096
    path = run_dir / WAL_NAMES[1]
    path.parent.mkdir(parents=True, exist_ok=True)
    prev, lines = GENESIS, []
    for seq, (kind, seat, data) in enumerate(events, start=1):
        row = make_row(prev, seq, 1_700_000_000.0 + seq, kind, seat, data)
        lines.append(canon(row))
        prev = row["entry_hash"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _world_events(content: spec.TaskContent, mode: str, seed: int,
                  rng: random.Random) -> list[tuple[str, str | None, dict[str, Any]]]:
    cfg = _hub_cfg(content, mode, seed)
    core = _fault_core(cfg)
    started = {"task": content.name, "mode": mode, "base": "0" * 40, "seats": cfg["seats"],
               "seat_roles": cfg["seat_roles"], "config_sha256": sha256_text(canon(cfg))}
    events: list[tuple[str, str | None, dict[str, Any]]] = [("world_started", None, started)]
    for index in range(64):
        seat, route = rng.choice(cfg["seats"]), rng.choice(cfg["faults"]["routes"])
        key = f"k{rng.randrange(1 << 16)}-{index}"
        phase = rt_hub.fault_phase(core, seat, route, key)
        if phase is not None:
            events.append(("fault", seat, {"route": route, "key": key, "phase": phase}))
    events.append(("world_closed", None, {"refs": {}}))
    assert any(kind == "fault" for kind, _, _ in events)
    return events


def _faulted(contents: Sequence[spec.TaskContent]) -> tuple[spec.TaskContent, spec.TaskContent]:
    with_faults = [content for content in contents if _declared(_hub_cfg(content, content.modes[0], None))]
    without = [content for content in contents if not _declared(_hub_cfg(content, content.modes[0], None))]
    assert with_faults and without
    return with_faults[0], without[0]


def _dst_schedule(contents: Sequence[spec.TaskContent], seeds: Sequence[int]) -> None:
    faulted, plain = _faulted(contents)
    report = build_report(contents, seeds, task=faulted.name)
    assert canon(report) == canon(build_report(contents, seeds, task=faulted.name))
    assert report["ok"] and report["gaps"] == [] and report["runs"] == []
    for suite in report["suites"]:
        assert suite["declared"] and len(suite["seeds"]) == len(seeds)
        for row in suite["seeds"]:
            assert row["exercised"] == suite["declared"] and row["missing"] == []
            assert row["faults"] == sum(row["counts"].values()) <= row["probes"]
    sparse = build_report(contents, seeds, keys=1, task=faulted.name)
    assert not sparse["ok"] and sparse["gaps"] and sparse["findings"] == []
    clean = build_report(contents, seeds, task=plain.name)
    assert clean["ok"] and all(suite["declared"] == suite["seeds"] == [] for suite in clean["suites"])
    assert "no injected faults" in format_text(clean)


def _dst_evidence(contents: Sequence[spec.TaskContent], root: Path, seeds: Sequence[int], dst_seed: int) -> None:
    faulted, _ = _faulted(contents)
    mode = faulted.modes[0]
    rng = random.Random(dst_seed)
    seed = rng.choice(seeds)
    events = _world_events(faulted, mode, seed, rng)
    runs = root / f"runs-{dst_seed}"
    _write_wal(runs / "clean", events)
    clean = build_report(contents, seeds, task=faulted.name, mode=mode, runs_root=runs)
    assert clean["findings"] == [] and len(clean["runs"]) == len(clean["observed"]) == 1
    assert clean["runs"][0]["seed"] == seed and clean["observed"][0]["exercised"] == clean["runs"][0]["kinds"]
    at = rng.choice([index for index, event in enumerate(events) if event[0] == "fault"])
    kind, seat, data = events[at]
    flipped = {**data, "phase": "before" if data["phase"] == "after" else "after"}
    _write_wal(runs / "flip", [*events[:at], (kind, seat, flipped), *events[at + 1:]])
    _write_wal(runs / "undeclared", [*events[:at], (kind, seat, {**data, "route": "/bogus"}), *events[at + 1:]])
    unknown = dict(events[0][2], config_sha256="0" * 64)
    _write_wal(runs / "unseeded", [(events[0][0], None, unknown), *events[1:]])
    _write_wal(runs / "stranger", [("world_started", None, {"task": "nope", "mode": mode}), *events[1:]])
    tampered = _write_wal(runs / "tampered", events)
    lines = tampered.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace('"seq":2', '"seq":9')
    tampered.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (runs / "empty").mkdir()
    report = build_report(contents, seeds, task=faulted.name, mode=mode, runs_root=runs)
    expected = {"flip": "is not scheduled", "undeclared": "undeclared fault kind", "unseeded": "no candidate",
                "stranger": "unknown suite", "tampered": "chain broken at line 2"}
    by_run = {run["run"]: run for run in report["runs"]}
    assert set(by_run) == {"clean", *expected} and not report["ok"]
    for label, needle in expected.items():
        assert by_run[label]["finding_count"] == 1 and needle in by_run[label]["findings"][0], by_run[label]
    assert by_run["clean"]["finding_count"] == 0 and by_run["unseeded"]["seed"] is None
    assert report["finding_count"] == len(expected) == len(report["findings"])


def _dst_cli(root: Path, task: str) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--keys" in output and "--runs" in output and errors == ""
    for argv in (["--keys", "0"], ["--keys", "x"], ["--seed", "-1"], ["--task", "not-a-suite"],
                 ["--mode", "bogus"], ["--runs", str(root / "missing")]):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    base = ["--task", task, "--seed", "3", "--seed", "17", "--seed", "3"]
    code, output, errors = _capture(lambda: main([*base, "--json", "--strict"]))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["seeds"] == [3, 17]
    code, output, _ = _capture(lambda: main([*base, "--keys", "1", "--strict"]))
    assert code == 1 and output.startswith("fault coverage ") and "gap: " in output
    code, _, _ = _capture(lambda: main([*base, "--keys", "1"]))
    assert code == 0
    target = root / "nested" / "coverage.json"
    code, output, errors = _capture(lambda: main([*base, "--json", "--out", str(target)]))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    runs = sorted(root.glob("runs-*"))[0]
    code, output, _ = _capture(lambda: main([*base, "--runs", str(runs), "--strict"]))
    assert code == 1 and "finding: run flip:" in output and "run clean " in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    seeds = (3, 17)
    _dst_schedule(contents, seeds)
    for dst_seed in range(4):
        _dst_evidence(contents, root, seeds, dst_seed)
    _dst_cli(root, _faulted(contents)[0].name)
    args = build_parser().parse_args(())
    assert args.seeds is None and args.keys == DEFAULT_KEYS and args.mode == "all"
    assert args.runs is None and args.out is None and not args.strict and not args.json
    assert _key_count(str(MAX_KEYS)) == MAX_KEYS and _fault_seed("0") == 0


if __name__ == "__main__":
    raise SystemExit(main())
